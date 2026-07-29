"""
Phase-2 deterministic crawler, adapted for the Sep Plus WebView PWA.

Deviation from the brief's element-index frontier, forced by the app:
post-login screens expose ZERO clickable a11y nodes (div-soup), so
State.actionable() is empty. We build the frontier from text/content-desc
bearing nodes and tap by COORDINATE. Everything else the brief mandates is
kept: deterministic Python owns the frontier, dedup, replay, budget and the
blocklist; the blocklist gates every tap; graph.json is always written on exit.

No LLM (that is phase 3). Choice policy: DFS, first unexplored non-blocked
candidate in document order.

Backtracking: press BACK, verify by fingerprint. On mismatch, hard reset
(restart the app -> lands logged-in on root) and replay the shortest stored
label-path from root, resolving each label to its live coordinate. Blind BACK
chains are the main source of silent corruption, so every BACK is verified.

Usage:
  python crawl.py [--budget N] [--max-depth N] [--time-limit MIN]
                  [--serial S] [--package P]
"""
import argparse
import json
import re
import signal
import sys
import time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime
from pathlib import Path

import os

from bridge import Bridge, BridgeError, BLOCKED_PATTERN, devices
from stepwalk import candidates  # reuse coordinate-frontier extraction

# Target: set POS_SERIAL / POS_PKG (or pass --serial/--package). Serial
# auto-detects when exactly one device is attached; package is required.
SERIAL = os.environ.get("POS_SERIAL") or (devices()[0] if len(devices()) == 1 else "")
PKG = os.environ.get("POS_PKG", "")
INPUT_CLASSES = ("EditText", "AutoCompleteTextView", "SearchView", "TextInputEditText")


def coord_key(c):
    return (c["label"], c["x"] // 20, c["y"] // 20)


# Navigation-ish labels/ids get tapped first so the crawler discovers the app's
# structure (the 4 bottom-nav sections + drill-in links) before spending budget on
# non-interactive text nodes that just no-op. Deterministic: stable sort by tier.
_NAV_HINT = re.compile(
    r"chevron|arrow|^home_|^contact_|^marketing_|^profile_|^store_|^finance_"
    r"|منو|بازگشت|مشاهده|جزئیات|مدیریت|ابزار|حساب|داشبورد|کیف پول|تعرفه|گزارش",
    re.IGNORECASE,
)


def tier(c):
    if _NAV_HINT.search(c["label"]):
        return 0
    if re.fullmatch(r"[\d,،.\s]*(تومان)?", c["label"].strip()):
        return 2   # pure numbers / currency: least likely to navigate
    return 1


def ordered(cands):
    return sorted(range(len(cands)), key=lambda i: (tier(cands[i]), i))


class Crawler:
    def __init__(self, b, pkg, budget, max_depth, time_limit_min, run_dir):
        self.b = b
        self.pkg = pkg
        self.budget = budget
        self.max_depth = max_depth
        self.deadline = time.time() + time_limit_min * 60 if time_limit_min else None
        self.run_dir = run_dir
        self.step = 0
        self.consecutive_replay_fail = 0
        self.root_fp = None
        self.graph = {
            "meta": {"device": b.serial, "package": pkg,
                     "started": datetime.now().isoformat(timespec="seconds"),
                     "actions_used": 0, "budget": budget, "mode": "deterministic-coord"},
            "screens": {}, "edges": [], "flags": [],
        }
        # explored[fp] = set(coord_key) already tapped from that screen
        self.explored = {}
        self.rid_sets = {}    # fp -> frozenset(resource-ids) for near-dup detection
        self.label_sets = {}  # fp -> frozenset(candidate labels), dedup fallback
        self.frontier = deque()   # FIFO of {fp,label,xy,depth} — BFS frontier
        self.depth_of = {}

    # ---------- persistence ----------
    def save(self):
        self.graph["meta"]["actions_used"] = self.step
        (self.run_dir / "graph.json").write_text(
            json.dumps(self.graph, ensure_ascii=False, indent=2))

    def log(self, **rec):
        rec = {"step": self.step, **rec}
        with (self.run_dir / "session.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ---------- observation ----------
    def register(self, state):
        fp = state.fingerprint
        cands = candidates(state)
        scr = self.graph["screens"].get(fp)
        if scr is None:
            png = f"screen-{fp[:10]}.png"
            try:
                (self.run_dir / png).write_bytes(self.b.screenshot())
            except BridgeError:
                png = None
            self.graph["screens"][fp] = {
                "n": len(self.graph["screens"]) + 1, "activity": state.activity,
                "first_seen_step": self.step, "visits": 1, "screenshot": png,
                "labels": [c["label"] for c in cands],
                "elements": cands, "explored": [], "name": None, "purpose": None,
            }
            self.rid_sets[fp] = state.rid_set
            self.label_sets[fp] = frozenset(c["label"] for c in cands)
            self.explored.setdefault(fp, set())
            new = True
        else:
            scr["visits"] += 1
            new = False
        return fp, cands, new

    def resolve_dup(self, state):
        """If state is a near-duplicate (rid Jaccard > 0.9) of a known screen,
        return that screen's fp; else None. Guards against one list rendering
        different rows entering the graph as many nodes.

        NOTE: this WebView PWA is a single Activity and its nodes mostly lack
        resource-ids, so rid_set is often empty. State.similarity() returns 1.0
        for two empty sets on the same activity -- which would collapse every
        screen into one. So near-dup only fires when BOTH screens carry a
        meaningful rid_set; otherwise we trust the exact skeleton fingerprint.
        """
        # primary: resource-id Jaccard, when rids are meaningful
        cur = state.rid_set
        if len(cur) >= 3:
            for ofp, rs in self.rid_sets.items():
                if ofp == state.fingerprint or len(rs) < 3:
                    continue
                union = cur | rs
                if union and len(cur & rs) / len(union) > 0.9:
                    return ofp
        # fallback: label-set Jaccard. This app is a single-Activity WebView whose
        # nodes lack resource-ids, and the dashboard re-fingerprints across visits
        # (the bottom-nav *_selected node shifts the skeleton). Label sets are the
        # only stable semantic signal. High threshold + a label floor keep the
        # common nav-chrome from merging genuinely different screens.
        cur_lbl = frozenset(c["label"] for c in candidates(state))
        if len(cur_lbl) >= 8:
            for ofp, ls in self.label_sets.items():
                if ofp == state.fingerprint or len(ls) < 8:
                    continue
                union = cur_lbl | ls
                if union and len(cur_lbl & ls) / len(union) > 0.85:
                    return ofp
        return None

    def flag(self, fp, kind, note):
        self.graph["flags"].append({"step": self.step, "screen": fp, "kind": kind, "note": note})

    # ---------- settle / identity (robust to progressive WebView rendering) ----------
    def settle(self):
        """Patient poll. This PWA paints its a11y tree progressively after every
        navigation, so the default ~2s window can catch a half-rendered frame."""
        return self.b.stable_state(tries=5, gap=0.9)

    def same_screen(self, state, target_fp):
        """fp equality OR label-set match. Fingerprints can flap on a transient
        render even after settle; the label set is the stable identity, so we
        accept a label match to avoid needless restarts and false 'unreachable'."""
        if state.fingerprint == target_fp:
            return True
        ls = self.label_sets.get(target_fp)
        if not ls or len(ls) < 8:
            return False
        cur = frozenset(c["label"] for c in candidates(state))
        union = cur | ls
        return bool(union) and len(cur & ls) / len(union) > 0.85

    # ---------- navigation / replay ----------
    def path_to(self, fp):
        """Shortest label-path (list of {label,x,y}) root->fp via BFS over edges."""
        if fp == self.root_fp:
            return []
        adj = {}
        for e in self.graph["edges"]:
            if e["status"] == "ok" and e["to"]:
                adj.setdefault(e["from"], []).append((e["to"], e["action"]))
        from collections import deque
        q = deque([(self.root_fp, [])])
        seen = {self.root_fp}
        while q:
            cur, path = q.popleft()
            for nxt, act in adj.get(cur, []):
                if nxt in seen:
                    continue
                if nxt == fp:
                    return path + [act]
                seen.add(nxt)
                q.append((nxt, path + [act]))
        return None

    def goto_root(self):
        self.b.restart(self.pkg)
        time.sleep(4.0)  # PWA splash + progressive render
        st = self.settle()
        return self.same_screen(st, self.root_fp), st

    def replay(self, fp):
        """Return to screen fp. Hard reset + replay the stored label-path.

        Hardware BACK is deliberately NOT used: on this unit it exits the app from
        the dashboard and intermittently hangs the adb input service for 30 s
        (see notes/back-behaviour.md). Restart lands logged-in on the dashboard;
        we then re-tap the shortest path from root, resolving each label to its
        live coordinate."""
        st = self.settle()
        if self.same_screen(st, fp):
            return True
        for attempt in range(2):
            ok, st = self.goto_root()
            if not ok:
                continue
            path = self.path_to(fp)
            if path is None:
                break
            good = True
            for act in path:
                cands = candidates(st)
                match = next((c for c in cands
                              if c["label"] == act["label"]
                              and abs(c["x"] - act["xy"][0]) < 30
                              and abs(c["y"] - act["xy"][1]) < 30), None)
                if not match:
                    good = False; break
                self.b.tap_xy(match["x"], match["y"]); time.sleep(1.4)
                st = self.settle()
            if good and self.same_screen(st, fp):
                return True
        return False

    # ---------- main DFS ----------
    def budget_left(self):
        if self.step >= self.budget:
            return False
        if self.deadline and time.time() > self.deadline:
            return False
        return True

    def seed(self, fp, depth):
        """Enqueue every candidate of screen fp onto the FIFO frontier, in
        navigation-priority order. Seeded once, on first visit."""
        for _i in ordered(self.graph["screens"][fp]["elements"]):
            c = self.graph["screens"][fp]["elements"][_i]
            self.frontier.append({"fp": fp, "label": c["label"],
                                  "xy": [c["x"], c["y"]], "depth": depth})

    def resolve_on_screen(self, cands, item):
        for c in cands:
            if (c["label"] == item["label"]
                    and abs(c["x"] - item["xy"][0]) < 30
                    and abs(c["y"] - item["xy"][1]) < 30):
                return c
        return None

    def run(self):
        """Breadth-first over the frontier (brief phase-2 policy). Deterministic
        Python owns the FIFO frontier, dedup, replay and budget; a screen is fully
        seeded on first visit, so every top-level section is discovered before any
        subtree is descended."""
        st = self.settle()
        self.root_fp = st.fingerprint
        self.register(st)
        self.seed(self.root_fp, 0)
        self.depth_of = {self.root_fp: 0}

        while self.frontier and self.budget_left():
            if self.consecutive_replay_fail >= 3:
                self.flag(self.root_fp, "abort", "3 consecutive replay/transport failures")
                break
            # Strict FIFO = true breadth-first across screens. Seeds are tier-sorted
            # so a screen's navigation controls (the 4 section tabs, drill-in links)
            # sit at the front and every section is found before any subtree.
            item = self.frontier.popleft()
            key = (item["label"], item["xy"][0] // 20, item["xy"][1] // 20)
            if key in self.explored.setdefault(item["fp"], set()):
                continue
            try:
                self._visit(item, key)
            except BridgeError as exc:
                # transport hiccup (adb stall / broken pipe): skip this action,
                # try to get back to a known screen, keep the crawl alive.
                self.consecutive_replay_fail += 1
                self.flag(item["fp"], "transport_error", str(exc))
                self.save()
                try:
                    self.goto_root()
                except BridgeError:
                    pass

    def _visit(self, item, key):
        fp = item["fp"]
        # make sure we are on screen fp (replay only when we drifted off it)
        cur = self.settle()
        if not self.same_screen(cur, fp):
            if not self.replay(fp):
                self.consecutive_replay_fail += 1
                self.flag(fp, "unreachable", f"replay failed for {item['label']!r}")
                return
            self.consecutive_replay_fail = 0
            cur = self.settle()

        cands = candidates(cur)
        c = self.resolve_on_screen(cands, item)
        self.explored[fp].add(key)
        if c is None:
            self.flag(fp, "stale_target", f"{item['label']!r} not on live screen")
            return
        self.graph["screens"][fp]["explored"].append(c["label"])
        action = {"type": "tap", "label": c["label"], "xy": [c["x"], c["y"]]}

        if c["blocked"]:
            self.graph["edges"].append({"from": fp, "action": action, "to": None,
                                        "step": self.step, "status": "blocked"})
            self.log(action=action, status="blocked"); self.save()
            return
        if c["cls"] in INPUT_CLASSES:
            self.flag(fp, "input_skipped", f"text field {c['label']!r} (Persian entry blocked)")
            return

        # tap
        self.step += 1
        self.b.tap_xy(c["x"], c["y"]); time.sleep(1.0)
        quick = self.b.state()  # fast path: most taps no-op on dead text
        if quick.package == self.pkg and self.same_screen(quick, fp):
            self.graph["edges"].append({"from": fp, "action": action, "to": fp,
                                        "step": self.step, "status": "no_change"})
            self.log(action=action, status="no_change"); self.save()
            self.consecutive_replay_fail = 0
            return
        new_st = self.settle()

        if new_st.package and new_st.package != self.pkg:
            self.graph["edges"].append({"from": fp, "action": action, "to": None,
                                        "step": self.step, "status": "left_app"})
            self.log(action=action, status="left_app", pkg=new_st.package); self.save()
            self.replay(fp)
            return
        if self.same_screen(new_st, fp):
            self.graph["edges"].append({"from": fp, "action": action, "to": fp,
                                        "step": self.step, "status": "no_change"})
            self.log(action=action, status="no_change"); self.save()
            self.consecutive_replay_fail = 0
            return

        new_fp = new_st.fingerprint
        dup = self.resolve_dup(new_st) if new_fp not in self.graph["screens"] else None
        if dup:
            self.flag(dup, "near_duplicate", f"{new_fp[:10]} ~ {dup[:10]} after {c['label']!r}")
            self.graph["edges"].append({"from": fp, "action": action, "to": dup,
                                        "step": self.step, "status": "ok"})
            self.log(action=action, status="ok", to=dup[:10], near_dup=True); self.save()
            return

        nfp, ncands, is_new = self.register(new_st)
        self.graph["edges"].append({"from": fp, "action": action, "to": nfp,
                                    "step": self.step, "status": "ok"})
        self.log(action=action, status="ok", to=nfp[:10], new=is_new); self.save()
        self.consecutive_replay_fail = 0
        if is_new:
            d = item["depth"] + 1
            self.depth_of[nfp] = d
            if d <= self.max_depth:
                self.seed(nfp, d)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=int, default=300)
    ap.add_argument("--max-depth", type=int, default=8)
    ap.add_argument("--time-limit", type=float, default=None, help="minutes")
    ap.add_argument("--serial", default=SERIAL)
    ap.add_argument("--package", default=PKG)
    args = ap.parse_args()

    run_dir = Path("run") / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    b = Bridge(args.serial, grab_screens=False, timeout=15)  # fail stalls fast; shots on new screens only
    c = Crawler(b, args.package, args.budget, args.max_depth, args.time_limit, run_dir)

    def _dump(*_):
        c.save()
        print(f"\n[graph written to {run_dir}/graph.json — "
              f"{len(c.graph['screens'])} screens, {len(c.graph['edges'])} edges, "
              f"{c.step} actions]")
        sys.exit(0)
    signal.signal(signal.SIGINT, _dump)
    signal.signal(signal.SIGTERM, _dump)

    print(f"crawl -> {run_dir}/  budget={args.budget} max-depth={args.max_depth}")
    try:
        c.run()
    except BridgeError as exc:
        print(f"bridge error, saving partial graph: {exc}")
        c.flag(c.root_fp or "?", "error", str(exc))
    finally:
        c.save()
        print(f"done: {len(c.graph['screens'])} screens, {len(c.graph['edges'])} edges, "
              f"{c.step} actions -> {run_dir}/graph.json")


if __name__ == "__main__":
    main()

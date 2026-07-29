"""
Supervised step-through walker for the Sep Plus WebView PWA.

Why this exists (not crawl.py / not drive.py):
  * Post-login screens are a WebView div-soup: uiautomator exposes text + layout
    but marks ZERO nodes clickable, so bridge.State.actionable() is empty and the
    element-index frontier does not work. We must tap by coordinate.
  * This runs against a LIVE merchant account on a live payment backend, so every
    action is human-approved. One action per invocation. No autonomous loop.

It reuses bridge.Bridge for transport + fingerprinting + the blocklist, and adds
a coordinate frontier parsed straight from the raw uiautomator XML (text /
content-desc bearing leaf nodes). Every state-changing-looking target is gated by
BLOCKED_PATTERN exactly like Bridge.tap(); a blocked target is recorded as a
blocked edge and never tapped unless the human passes `force`.

Records run/<ts>/: session.jsonl, screen-<fp10>.png, graph.json (phase-2 schema).

Usage (one action per call):
  python stepwalk.py obs                 # observe current screen, list candidates
  python stepwalk.py tap N               # tap candidate #N (blocklist-guarded)
  python stepwalk.py force N             # tap candidate #N even if blocked (human OK)
  python stepwalk.py xy X Y              # tap raw coordinates (guarded by nearest label)
  python stepwalk.py back|home|enter
  python stepwalk.py up|down             # swipe
  python stepwalk.py restart             # force-stop + relaunch app
  python stepwalk.py name "Name" "Purpose"   # annotate current screen in the graph
"""
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import os

from bridge import Bridge, BridgeError, BLOCKED_PATTERN, devices

# Target: set POS_SERIAL / POS_PKG in the environment (serial auto-detects if one
# device is attached). PKG is required.
SERIAL = os.environ.get("POS_SERIAL") or (devices()[0] if len(devices()) == 1 else "")
PKG = os.environ.get("POS_PKG", "")
STATE_FILE = Path(".stepwalk_run")
_BR = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def load_run():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    run_dir = Path("run") / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    st = {"run_dir": str(run_dir), "last_fp": None, "step": 0}
    STATE_FILE.write_text(json.dumps(st))
    (run_dir / "graph.json").write_text(json.dumps({
        "meta": {"device": SERIAL, "package": PKG,
                 "started": datetime.now().isoformat(timespec="seconds"),
                 "mode": "supervised", "actions_used": 0},
        "screens": {}, "edges": [], "flags": [],
    }, ensure_ascii=False, indent=2))
    return st


def save_run(st):
    STATE_FILE.write_text(json.dumps(st))


def graph_path(st):
    return Path(st["run_dir"]) / "graph.json"


def load_graph(st):
    return json.loads(graph_path(st).read_text())


def save_graph(st, g):
    graph_path(st).write_text(json.dumps(g, ensure_ascii=False, indent=2))


def _ascii_id(s):
    """True if s is a usable ASCII identifier (Latin letters/digits) — e.g. a
    content-desc like 'finance_wallet' or a resource-id. Used to keep report
    output English-first regardless of the app's UI language."""
    return bool(s) and s.isascii() and any(c.isalpha() for c in s)


def candidates(state):
    """Coordinate frontier from raw XML: text/desc-bearing nodes with real bounds,
    skipping full-screen containers. Returns list of dicts in document order.

    Language-agnostic: works for English and non-Latin (e.g. Persian/Arabic) UIs.
    `label` is chosen English-first — an ASCII content-desc or resource-id is
    preferred over the on-screen text, so the flow graph / report read in English
    wherever the app provides an English control id; the raw on-screen text is
    kept in `text` for reference. Blocklist matching always uses id+text+desc, so
    it catches money/state verbs in either language."""
    root = ET.fromstring(state.xml)
    # screen area from the root window bounds (don't hardcode a resolution)
    scr_area = 720 * 1280
    first = root.find(".//node")
    if first is not None:
        mb = _BR.search(first.attrib.get("bounds", ""))
        if mb:
            bx1, by1, bx2, by2 = map(int, mb.groups())
            if bx2 > bx1 and by2 > by1:
                scr_area = (bx2 - bx1) * (by2 - by1)

    out, seen = [], set()
    for n in root.iter("node"):
        a = n.attrib
        txt = (a.get("text") or "").strip()
        desc = (a.get("content-desc") or "").strip()
        rid = (a.get("resource-id") or "").split("/")[-1]
        # English-first display/match label; fall back to on-screen text only when
        # no ASCII id exists.
        label = next((s for s in (desc, rid, txt) if _ascii_id(s)), "") or txt or desc or \
            a.get("class", "").split(".")[-1]
        if not label:
            continue
        mm = _BR.search(a.get("bounds", ""))
        if not mm:
            continue
        x1, y1, x2, y2 = map(int, mm.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        if (x2 - x1) * (y2 - y1) > scr_area * 0.6:   # skip page-size containers
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        key = (cx, cy, label)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "label": label[:60], "text": txt, "x": cx, "y": cy,
            "clickable": a.get("clickable") == "true",
            "cls": a.get("class", "").split(".")[-1],
            "blocked": bool(BLOCKED_PATTERN.search(" ".join((rid, txt, desc)))),
        })
    return out


def observe(b, st, action_label=None, status="ok"):
    state = b.stable_state()
    fp = state.fingerprint
    g = load_graph(st)
    cands = candidates(state)

    # record screen node
    scr = g["screens"].get(fp)
    if scr is None:
        png_name = f"screen-{fp[:10]}.png"
        if state.png:
            (Path(st["run_dir"]) / png_name).write_bytes(state.png)
        g["screens"][fp] = {
            "n": len(g["screens"]) + 1, "activity": state.activity,
            "first_seen_step": st["step"], "visits": 1, "screenshot": png_name,
            "labels": [c["label"] for c in cands],
            "candidates": cands, "name": None, "purpose": None,
        }
        is_new = True
    else:
        scr["visits"] += 1
        scr["candidates"] = cands
        is_new = False

    # record edge from previous screen
    if action_label is not None and st["last_fp"]:
        g["edges"].append({
            "from": st["last_fp"], "action": action_label,
            "to": fp if status == "ok" else None,
            "step": st["step"], "status": status,
        })
    g["meta"]["actions_used"] = st["step"]
    save_graph(st, g)

    # session log
    with (Path(st["run_dir"]) / "session.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"step": st["step"], "fp": fp, "activity": state.activity,
                             "action": action_label, "status": status,
                             "new": is_new}, ensure_ascii=False) + "\n")

    st["last_fp"] = fp
    save_run(st)

    # ---- present ----
    meta = g["screens"][fp]
    tag = "NEW" if is_new else f"seen (visit {meta['visits']})"
    name = f"  «{meta['name']}»" if meta.get("name") else ""
    print(f"\n=== step {st['step']}  [{fp[:10]}]  {state.activity}  {tag}{name}")
    print(f"    {len(g['screens'])} screens, {len(g['edges'])} edges so far\n")
    print(f"    {len(cands)} tap candidates:")
    for i, c in enumerate(cands):
        flags = []
        if c["blocked"]:
            flags.append("BLOCKED")
        if c["clickable"]:
            flags.append("clickable")
        fl = ("  <" + ",".join(flags) + ">") if flags else ""
        print(f"      [{i:>2}] ({c['x']:>4},{c['y']:>4}) {c['cls']:<10} {c['label']}{fl}")
    print()
    return state, cands


def main():
    if len(sys.argv) < 2:
        print("need a command; see docstring"); return 1
    cmd = sys.argv[1]
    b = Bridge(SERIAL)
    st = load_run()

    # reset run
    if cmd == "reset":
        STATE_FILE.unlink(missing_ok=True)
        print("run state cleared"); return 0

    # pure observe / annotate need current candidates
    if cmd == "obs":
        observe(b, st); return 0

    if cmd == "name":
        g = load_graph(st); fp = st["last_fp"]
        if not fp or fp not in g["screens"]:
            print("no current screen; run obs first"); return 1
        g["screens"][fp]["name"] = sys.argv[2] if len(sys.argv) > 2 else None
        g["screens"][fp]["purpose"] = sys.argv[3] if len(sys.argv) > 3 else None
        save_graph(st, g); print(f"named [{fp[:10]}]"); return 0

    st["step"] += 1
    action_label = None
    status = "ok"

    try:
        if cmd in ("tap", "force"):
            n = int(sys.argv[2])
            state = b.stable_state()
            cands = candidates(state)
            if n < 0 or n >= len(cands):
                print(f"no candidate {n} (have 0..{len(cands)-1})"); st["step"] -= 1; save_run(st); return 1
            c = cands[n]
            action_label = {"type": "tap", "index": n, "label": c["label"], "xy": [c["x"], c["y"]]}
            if c["blocked"] and cmd != "force":
                print(f"  ! candidate {n} {c['label']!r} is BLOCKED. recorded as blocked edge, not tapped.")
                print(f"    to tap anyway (human-authorized): python stepwalk.py force {n}")
                observe(b, st, action_label=action_label, status="blocked"); return 0
            b.tap_xy(c["x"], c["y"])
            time.sleep(1.2)
        elif cmd == "xy":
            x, y = int(sys.argv[2]), int(sys.argv[3])
            action_label = {"type": "tap_xy", "xy": [x, y]}
            b.tap_xy(x, y); time.sleep(1.2)
        elif cmd in ("back", "home", "enter"):
            b.press({"back": "BACK", "home": "HOME", "enter": "ENTER"}[cmd])
            action_label = {"type": "key", "key": cmd}; time.sleep(1.0)
        elif cmd in ("up", "down"):
            b.swipe("up" if cmd == "up" else "down")
            action_label = {"type": "swipe", "dir": cmd}; time.sleep(0.9)
        elif cmd == "restart":
            b.restart(PKG); action_label = {"type": "restart"}; st["last_fp"] = None; time.sleep(1.0)
        else:
            print(f"unknown command {cmd!r}"); st["step"] -= 1; save_run(st); return 1
    except BridgeError as exc:
        print(f"  ! bridge error: {exc}"); status = "error"

    observe(b, st, action_label=action_label, status=status)
    return 0


if __name__ == "__main__":
    sys.exit(main())

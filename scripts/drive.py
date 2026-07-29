"""
Manual driver. No AI anywhere in here on purpose.

This is the phase-1 tool: you type `t 4`, the device taps, you see the next
screen. Until this feels reliable, do not add a model -- otherwise you cannot
tell whether a bad crawl is the agent's judgement or a dropped tap.

It doubles as record mode for the flows the crawler must never drive itself
(a real purchase with a test card, settlement, activation). Every action and
screen is logged to run/<timestamp>/, so a supervised manual walkthrough still
produces graph-shaped data.

Usage:  python drive.py [-s SERIAL] [--app com.example.app]

Commands
  s            re-read current screen
  ss           wait for the screen to settle, then read
  t N          tap element N
  T N          tap element N even though it is blocklisted (asks first)
  x X Y        tap raw coordinates
  w N text     tap field N and type text (ASCII only)
  b / h / e    back / home / enter
  u / d        swipe up / down
  shot         save a screenshot only
  open [pkg]   launch package (defaults to --app)
  stop [pkg]   force-stop package
  restart      force-stop then relaunch --app
  pkgs [str]   list third-party packages, optionally filtered
  xml          dump raw hierarchy to the run dir
  log note     append a free-text note to the session log
  q            quit
"""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from bridge import Bridge, BridgeError, devices


class Session:
    def __init__(self, bridge: Bridge, app: str = ""):
        self.b = bridge
        self.app = app
        self.dir = Path("run") / datetime.now().strftime("%Y%m%d-%H%M%S")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.dir / "session.jsonl"
        self.state = None
        self.seen = {}
        self.step = 0
        print(f"logging to {self.dir}/")

    def log(self, kind: str, **payload):
        rec = {"step": self.step, "t": round(time.time(), 3), "kind": kind}
        rec.update(payload)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def refresh(self, settle: bool = False):
        self.step += 1
        self.state = self.b.stable_state() if settle else self.b.state()
        st = self.state
        first_time = st.fingerprint not in self.seen
        if first_time:
            self.seen[st.fingerprint] = {
                "activity": st.activity,
                "n": len(self.seen) + 1,
                "elements": [e.as_dict() for e in st.elements],
            }
            if st.png:
                (self.dir / f"screen-{st.fingerprint[:10]}.png").write_bytes(st.png)
        self.log("state", fingerprint=st.fingerprint, activity=st.activity,
                 package=st.package, new=first_time,
                 elements=[e.as_dict() for e in st.elements])
        self.show(new=first_time)

    def show(self, new: bool = False):
        st = self.state
        tag = "NEW" if new else f"seen ({len(self.seen)} total)"
        print(f"\n--- {st.activity or '?'} [{st.fingerprint[:10]}] {tag}")
        if not st.elements:
            print("  (no interactable elements -- may be mid-animation; try `ss`)")
        for e in st.elements:
            marks = []
            if e.blocked:
                marks.append("BLOCKED")
            if not e.enabled:
                marks.append("disabled")
            suffix = ("  <" + ",".join(marks) + ">") if marks else ""
            rid = f" #{e.short_rid}" if e.short_rid else ""
            print(f"  [{e.index:>2}] {e.kind():<6} {e.label()}{rid}{suffix}")
        print()

    def similar_warning(self):
        """Flag screens that are near-duplicates of something already seen --
        usually one list rendering different rows."""
        st = self.state
        for fp, meta in self.seen.items():
            if fp == st.fingerprint:
                continue
            if meta["activity"] == st.activity:
                print(f"  note: same activity as screen {meta['n']} "
                      f"[{fp[:10]}] -- check if these are really two screens")
                return


def resolve_serial(arg):
    if arg:
        return arg
    found = devices()
    if len(found) != 1:
        print(f"expected one device, found {found}. Use -s SERIAL.")
        sys.exit(1)
    return found[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-s", "--serial")
    ap.add_argument("--app", default="", help="target package")
    args = ap.parse_args()

    b = Bridge(resolve_serial(args.serial))
    s = Session(b, args.app)

    if args.app:
        try:
            b.restart(args.app)
        except BridgeError as exc:
            print(f"could not launch {args.app}: {exc}")
    try:
        s.refresh(settle=True)
    except BridgeError as exc:
        print(f"initial read failed: {exc}")

    while True:
        try:
            raw = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not raw:
            continue
        cmd, _, rest = raw.partition(" ")
        rest = rest.strip()

        try:
            if cmd == "q":
                break
            elif cmd == "s":
                s.refresh()
            elif cmd == "ss":
                s.refresh(settle=True)
            elif cmd in ("t", "T"):
                el = b.tap(s.state, int(rest), force=False) if cmd == "t" else None
                if cmd == "T":
                    target = s.state.find(int(rest))
                    ans = input(f"  force-tap {target.label()!r}? this may move "
                                f"money or change terminal state. type YES: ")
                    if ans.strip() != "YES":
                        print("  skipped")
                        continue
                    el = b.tap(s.state, int(rest), force=True)
                s.log("tap", index=int(rest), label=el.label(),
                      forced=(cmd == "T"), from_screen=s.state.fingerprint)
                time.sleep(1.0)
                s.refresh(settle=True)
                s.similar_warning()
            elif cmd == "x":
                x, y = (int(v) for v in rest.split())
                b.tap_xy(x, y)
                s.log("tap_xy", x=x, y=y, from_screen=s.state.fingerprint)
                time.sleep(1.0)
                s.refresh(settle=True)
            elif cmd == "w":
                idx, _, text = rest.partition(" ")
                el = b.input_text(s.state, int(idx), text)
                s.log("input", index=int(idx), label=el.label(), text=text,
                      from_screen=s.state.fingerprint)
                time.sleep(0.8)
                s.refresh()
            elif cmd in ("b", "h", "e"):
                key = {"b": "BACK", "h": "HOME", "e": "ENTER"}[cmd]
                b.press(key)
                s.log("key", key=key, from_screen=s.state.fingerprint)
                time.sleep(1.0)
                s.refresh(settle=True)
            elif cmd in ("u", "d"):
                b.swipe("up" if cmd == "u" else "down")
                s.log("swipe", direction=cmd, from_screen=s.state.fingerprint)
                time.sleep(0.8)
                s.refresh(settle=True)
            elif cmd == "shot":
                png = b.screenshot()
                path = s.dir / f"shot-{int(time.time())}.png"
                path.write_bytes(png)
                print(f"  saved {path}")
            elif cmd == "open":
                pkg = rest or s.app
                b.launch(pkg)
                s.log("launch", package=pkg)
                s.refresh(settle=True)
            elif cmd == "stop":
                pkg = rest or s.app
                b.force_stop(pkg)
                s.log("force_stop", package=pkg)
            elif cmd == "restart":
                if not s.app:
                    print("  no --app set")
                    continue
                b.restart(s.app)
                s.log("restart", package=s.app)
                s.refresh(settle=True)
            elif cmd == "pkgs":
                for name in b.packages(rest) or ["(none)"]:
                    print(f"  {name}")
            elif cmd == "xml":
                path = s.dir / f"hierarchy-{s.state.fingerprint[:10]}.xml"
                path.write_text(s.state.xml, encoding="utf-8")
                print(f"  saved {path} ({len(s.state.xml) / 1024:.1f} KB)")
            elif cmd == "log":
                s.log("note", text=rest)
                print("  noted")
            else:
                print("  unknown command; see the docstring at the top of drive.py")
        except BridgeError as exc:
            print(f"  ! {exc}")
        except ValueError:
            print("  ! bad arguments for that command")

    summary = {
        "device": b.serial,
        "app": s.app,
        "steps": s.step,
        "screens": [{"n": m["n"], "fingerprint": fp, "activity": m["activity"],
                     "elements": len(m["elements"])}
                    for fp, m in s.seen.items()],
    }
    (s.dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(s.seen)} distinct screens over {s.step} reads -> {s.dir}/summary.json")


if __name__ == "__main__":
    main()

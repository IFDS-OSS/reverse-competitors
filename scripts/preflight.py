"""
Device probe. Run this first, before touching the app.

Answers three questions:
  1. What is this terminal, and does it look like a stock Android or a locked ROM?
  2. Do dump + screencap actually work, and how slow are they?
  3. Which package is the target?

Usage:  python preflight.py [-s SERIAL] [--find sep]
"""

import argparse
import statistics
import sys
import time

from bridge import Bridge, BridgeError, devices

PROPS = [
    ("Manufacturer", "ro.product.manufacturer"),
    ("Brand", "ro.product.brand"),
    ("Model", "ro.product.model"),
    ("Device", "ro.product.device"),
    ("Android", "ro.build.version.release"),
    ("SDK", "ro.build.version.sdk"),
    ("ABIs", "ro.product.cpu.abilist"),
    ("Build type", "ro.build.type"),
    ("Build tags", "ro.build.tags"),
    ("Security patch", "ro.build.version.security_patch"),
    ("Fingerprint", "ro.build.fingerprint"),
]


def line(label, value):
    print(f"  {label:<16} {value}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-s", "--serial")
    ap.add_argument("--find", default="", help="substring to search installed packages")
    ap.add_argument("--samples", type=int, default=5)
    args = ap.parse_args()

    serial = args.serial
    if not serial:
        found = devices()
        if len(found) != 1:
            print(f"expected exactly one device, found {found}. Use -s SERIAL.")
            return 1
        serial = found[0]

    b = Bridge(serial)
    print(f"\n== device {serial} ==")
    for label, prop in PROPS:
        try:
            line(label, b.prop(prop) or "-")
        except BridgeError as exc:
            line(label, f"<error: {exc}>")

    try:
        w, h = b.screen_size()
        line("Screen", f"{w}x{h}")
    except BridgeError as exc:
        line("Screen", f"<error: {exc}>")

    print("\n== permissions / posture ==")
    for label, cmd in (
        ("root shell", "id -u"),
        ("selinux", "getenforce"),
        ("verified boot", "getprop ro.boot.verifiedbootstate"),
        ("device owner", "dumpsys device_policy | grep -m1 -i 'Device Owner' || echo none"),
    ):
        try:
            line(label, b.shell(cmd).strip() or "-")
        except BridgeError as exc:
            line(label, f"<error: {exc}>")

    print("\n== transport timing ==")
    dump_times, shot_times, sizes = [], [], []
    for i in range(args.samples):
        try:
            t0 = time.time()
            xml = b.dump_xml()
            dump_times.append(time.time() - t0)
            sizes.append(len(xml))
            t0 = time.time()
            png = b.screenshot()
            shot_times.append(time.time() - t0)
        except BridgeError as exc:
            print(f"  sample {i + 1} failed: {exc}")
        time.sleep(0.3)

    if not dump_times:
        print("  UI dump never succeeded. That is the blocker -- stop here and")
        print("  check whether the ROM strips uiautomator or blocks the dump.")
        return 1

    line("dump median", f"{statistics.median(dump_times):.2f}s "
                        f"(min {min(dump_times):.2f}, max {max(dump_times):.2f})")
    line("dump failures", f"{args.samples - len(dump_times)} of {args.samples}")
    line("raw xml size", f"{statistics.median(sizes) / 1024:.1f} KB")
    if shot_times:
        line("screencap", f"{statistics.median(shot_times):.2f}s")

    try:
        st = b.state()
        print("\n== current foreground screen ==")
        line("package", st.package or "?")
        line("activity", st.activity or "?")
        line("fingerprint", st.fingerprint[:16])
        line("actionable", len(st.actionable()))
        line("blocklisted", len(st.blocked()))
        line("pruning", f"{len(st.xml) / 1024:.1f} KB xml -> "
                        f"{len(st.elements)} elements")
    except BridgeError as exc:
        print(f"\nstate() failed: {exc}")

    if args.find:
        print(f"\n== third-party packages matching {args.find!r} ==")
        try:
            hits = b.packages(args.find)
            for name in hits or ["(none)"]:
                print(f"  {name}")
        except BridgeError as exc:
            print(f"  <error: {exc}>")

    median = statistics.median(dump_times)
    print("\n== verdict ==")
    if median < 1.2:
        print("  adb-only transport is fine. Keep the zero-footprint setup.")
    elif median < 3.0:
        print("  Slow but workable. A 500-action crawl will take roughly "
              f"{median * 500 / 60:.0f} min of pure dump time.")
    else:
        print("  Too slow for wide crawling. Either narrow the scope or accept a")
        print("  uiautomator2 helper APK on the device -- a decision worth making")
        print("  explicitly, since it is a device-side install on a payment terminal.")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())

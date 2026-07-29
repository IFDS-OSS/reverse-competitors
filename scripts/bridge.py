"""
adb-only control bridge for Android POS terminals.

Deliberately has zero device-side footprint: no instrumentation APK, no agent
installed on the terminal. Everything goes through `adb shell`. On a payment
device that matters -- installing uiautomator2's helper APK is exactly the kind
of thing that can trip attestation or show up in a vendor audit log.

Cost: a UI dump is ~0.6-2.0s instead of ~50ms. Run preflight.py to measure it
on your unit. If it's unbearable, swap Transport for a uiautomator2-backed one;
the rest of the stack only talks to the State/Element interface below.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

# Controls the crawler must never autonomously touch on a live payment terminal.
# Matched elements are recorded in the graph as blocked edges, never tapped.
# Tune this before your first unattended run -- err toward over-blocking.
BLOCKED_PATTERN = re.compile(
    r"pay|purchase|checkout|confirm|submit|settle|settlement|refund|reversal"
    r"|void|cancel_txn|logout|sign.?out|delete|remove|erase|reset|factory"
    r"|transfer|withdraw|deposit|activate|provision"
    # commit/send/OTP verbs added 2026-07-28 for the live-merchant supervised walk
    r"|save|apply|send|share|enable|disable|verify|otp|redeem|toggle|update"
    r"|پرداخت|خرید|تسویه|تایید|تأیید|ثبت|انتقال|حذف|برداشت|واریز"
    r"|بازگشت.{0,3}وجه|خروج|فعال.{0,3}سازی|پاک.{0,3}کردن"
    r"|ذخیره|ارسال|اعمال|دریافت.{0,3}کد|رمز.{0,3}عبور|کد.{0,3}تایید",
    re.IGNORECASE,
)

KEYS = {"BACK": 4, "HOME": 3, "ENTER": 66, "TAB": 61, "MENU": 82, "APP_SWITCH": 187}

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_EDITABLE = ("EditText", "AutoCompleteTextView", "SearchView", "TextInputEditText")


class BridgeError(RuntimeError):
    pass


@dataclass
class Element:
    index: int
    rid: str
    klass: str
    text: str
    desc: str
    bounds: tuple
    clickable: bool
    editable: bool
    scrollable: bool
    enabled: bool
    blocked: bool = False

    @property
    def center(self) -> tuple:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def short_rid(self) -> str:
        return self.rid.split("/")[-1] if self.rid else ""

    def label(self) -> str:
        for candidate in (self.text, self.desc, self.short_rid):
            if candidate:
                return candidate.strip()[:44]
        return self.klass.split(".")[-1]

    def kind(self) -> str:
        if self.editable:
            return "input"
        if self.clickable:
            return "tap"
        if self.scrollable:
            return "scroll"
        return "label"  # carries meaning for naming the screen, but do not tap it

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "label": self.label(),
            "kind": self.kind(),
            "resource_id": self.short_rid,
            "class": self.klass.split(".")[-1],
            "text": self.text,
            "content_desc": self.desc,
            "enabled": self.enabled,
            "blocked": self.blocked,
        }


@dataclass
class State:
    fingerprint: str
    activity: str = ""
    package: str = ""
    elements: list = field(default_factory=list)
    rid_set: frozenset = frozenset()
    xml: str = ""
    png: Optional[bytes] = None
    captured_at: float = 0.0

    def actionable(self) -> list:
        return [e for e in self.elements
                if e.enabled and not e.blocked and e.kind() != "label"]

    def labels(self) -> list:
        return [e for e in self.elements if e.kind() == "label"]

    def blocked(self) -> list:
        return [e for e in self.elements if e.blocked]

    def find(self, index: int) -> Element:
        for e in self.elements:
            if e.index == index:
                return e
        raise BridgeError(f"no element with index {index} on this screen")

    def similarity(self, other: "State") -> float:
        """Jaccard overlap on resource-ids. Use for near-duplicate screens."""
        if not self.rid_set and not other.rid_set:
            return 1.0 if self.activity == other.activity else 0.0
        union = self.rid_set | other.rid_set
        return len(self.rid_set & other.rid_set) / len(union) if union else 0.0

    def summary(self) -> str:
        return (
            f"{self.fingerprint[:10]}  {self.activity or '?'}  "
            f"{len(self.actionable())} actionable, {len(self.blocked())} blocked"
        )


class Bridge:
    def __init__(self, serial: str, adb: str = "adb", timeout: int = 30,
                 grab_screens: bool = True):
        self.serial = serial
        self.adb = adb
        self.timeout = timeout
        self.grab_screens = grab_screens
        self._remote_dump = "/data/local/tmp/_uidump.xml"

    # ---------- transport ----------

    def _run(self, args: list, binary: bool = False):
        cmd = [self.adb, "-s", self.serial] + args
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            # POS/USB transport intermittently stalls; surface as a recoverable
            # BridgeError so callers can retry/skip instead of the process dying.
            raise BridgeError(f"adb {' '.join(args[:2])} timed out after {self.timeout}s")
        if p.returncode != 0:
            err = p.stderr.decode("utf-8", "replace").strip()
            raise BridgeError(f"adb {' '.join(args[:2])} failed: {err}")
        return p.stdout if binary else p.stdout.decode("utf-8", "replace")

    def shell(self, cmd: str) -> str:
        return self._run(["shell", cmd])

    def prop(self, name: str) -> str:
        return self.shell(f"getprop {name}").strip()

    def wait_ready(self):
        self._run(["wait-for-device"])
        for _ in range(20):
            if self.shell("getprop sys.boot_completed").strip() == "1":
                return
            time.sleep(1)
        raise BridgeError("device never reported boot_completed")

    # ---------- observation ----------

    def focus(self) -> tuple:
        """(package, activity) of the foreground window, across Android versions."""
        for cmd, pat in (
            ("dumpsys activity activities | grep -m1 mResumedActivity",
             r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)"),
            ("dumpsys window | grep -m1 mCurrentFocus",
             r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)"),
            ("dumpsys window windows | grep -m1 mFocusedApp",
             r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)"),
        ):
            try:
                m = re.search(pat, self.shell(cmd))
            except BridgeError:
                continue
            if m:
                pkg, act = m.group(1), m.group(2)
                return pkg, (pkg + act if act.startswith(".") else act)
        return "", ""

    def dump_xml(self, retries: int = 4) -> str:
        """uiautomator dump, with retries -- 'could not get idle state' is common
        on POS launchers that animate forever."""
        last = ""
        for attempt in range(retries):
            try:
                out = self.shell(f"uiautomator dump --compressed {self._remote_dump}")
                if "dumped to" in out or "UI hierchary" in out:
                    xml = self._run(["exec-out", "cat", self._remote_dump],
                                    binary=True).decode("utf-8", "replace")
                    if "<hierarchy" in xml:
                        return xml
                last = out.strip()
            except BridgeError as exc:
                last = str(exc)
            time.sleep(0.6 * (attempt + 1))
        raise BridgeError(f"UI dump failed after {retries} tries: {last}")

    def screenshot(self) -> bytes:
        return self._run(["exec-out", "screencap", "-p"], binary=True)

    def state(self) -> State:
        xml = self.dump_xml()
        pkg, activity = self.focus()
        elements, skeleton, rids = self._parse(xml)
        fp = hashlib.sha1(
            (activity + "|" + skeleton).encode("utf-8")
        ).hexdigest()
        png = None
        if self.grab_screens:
            try:
                png = self.screenshot()
            except BridgeError:
                pass
        return State(fingerprint=fp, activity=activity, package=pkg,
                     elements=elements, rid_set=frozenset(rids), xml=xml,
                     png=png, captured_at=time.time())

    def _parse(self, xml: str):
        """Prune the hierarchy to interactables. Returns (elements, skeleton, rids).

        The skeleton deliberately excludes all text values -- balances, clocks and
        transaction rows change on every poll and would fingerprint one screen as
        hundreds.

        `skeleton` is a recursive (resource-id-or-class) signature of the whole
        tree with runs of identical sibling subtrees collapsed to one entry. The
        collapse makes the fingerprint invariant to list/carousel row COUNT -- a
        transaction list with 3 rows and the same list with 30 rows fingerprint
        identically -- which the flat depth-prefixed skeleton did not (it made one
        screen re-fingerprint per visit as row counts / carousel state changed).
        """
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise BridgeError(f"unparseable UI dump: {exc}")

        elements, rids = [], set()
        idx = 0

        def skel(node):
            parts, prev = [], None
            for child in node:
                cs = skel(child)
                if cs == prev:      # collapse a run of identical sibling subtrees
                    continue
                parts.append(cs)
                prev = cs
            a = node.attrib
            key = a.get("resource-id") or a.get("class") or ""
            return key + "[" + ",".join(parts) + "]"

        def walk(node, depth):
            nonlocal idx
            for child in node:
                a = child.attrib
                rid = a.get("resource-id", "")
                klass = a.get("class", "")
                if rid:
                    rids.add(rid)

                text = (a.get("text") or "").strip()
                desc = (a.get("content-desc") or "").strip()
                clickable = a.get("clickable") == "true" or a.get("long-clickable") == "true"
                focusable = a.get("focusable") == "true"
                scrollable = a.get("scrollable") == "true"
                editable = any(k in klass for k in _EDITABLE)
                checkable = a.get("checkable") == "true"

                interesting = clickable or scrollable or editable or checkable or (
                    focusable and (text or desc)
                )
                if interesting:
                    m = _BOUNDS_RE.search(a.get("bounds", ""))
                    if m:
                        b = tuple(int(g) for g in m.groups())
                        if b[2] > b[0] and b[3] > b[1]:  # skip zero-area nodes
                            haystack = " ".join((rid, text, desc))
                            elements.append(Element(
                                index=idx, rid=rid, klass=klass, text=text, desc=desc,
                                bounds=b, clickable=clickable, editable=editable,
                                scrollable=scrollable,
                                enabled=a.get("enabled", "true") == "true",
                                blocked=bool(BLOCKED_PATTERN.search(haystack)),
                            ))
                            idx += 1
                walk(child, depth + 1)

        walk(root, 0)
        return elements, skel(root), rids

    # ---------- actions ----------

    def tap(self, state: State, index: int, force: bool = False) -> Element:
        el = state.find(index)
        if el.blocked and not force:
            raise BridgeError(
                f"element {index} ({el.label()!r}) is blocklisted. "
                "Pass force=True only under human supervision."
            )
        if not el.enabled:
            raise BridgeError(f"element {index} ({el.label()!r}) is disabled")
        x, y = el.center
        self.shell(f"input tap {x} {y}")
        return el

    def tap_xy(self, x: int, y: int):
        self.shell(f"input tap {int(x)} {int(y)}")

    def input_text(self, state: State, index: int, text: str):
        el = state.find(index)
        if not el.editable:
            raise BridgeError(f"element {index} ({el.label()!r}) is not a text field")
        self.tap(state, index, force=True)
        time.sleep(0.4)
        self.type_text(text)
        return el

    def type_text(self, text: str):
        """`input text` is ASCII-only. Persian and Arabic script silently drop or
        mangle. For those you need ADBKeyboard installed on the device and
        `am broadcast -a ADB_INPUT_TEXT --es msg <b64>` instead -- but that is a
        device-side install, so decide deliberately."""
        if not text.isascii():
            raise BridgeError(
                "non-ASCII input needs ADBKeyboard; `input text` cannot type it"
            )
        escaped = text.replace("\\", "\\\\").replace(" ", "%s")
        for ch in "()<>|;&*~\"'`$":
            escaped = escaped.replace(ch, "\\" + ch)
        self.shell(f"input text {escaped}")

    def press(self, key: str):
        code = KEYS.get(key.upper())
        if code is None:
            raise BridgeError(f"unknown key {key}; known: {', '.join(KEYS)}")
        self.shell(f"input keyevent {code}")

    def swipe(self, direction: str, duration_ms: int = 300):
        w, h = self.screen_size()
        cx, cy = w // 2, h // 2
        span = int(h * 0.35) if direction in ("up", "down") else int(w * 0.35)
        moves = {
            "up": (cx, cy + span, cx, cy - span),
            "down": (cx, cy - span, cx, cy + span),
            "left": (cx + span, cy, cx - span, cy),
            "right": (cx - span, cy, cx + span, cy),
        }
        if direction not in moves:
            raise BridgeError("direction must be up, down, left or right")
        x1, y1, x2, y2 = moves[direction]
        self.shell(f"input swipe {x1} {y1} {x2} {y2} {duration_ms}")

    def screen_size(self) -> tuple:
        m = re.search(r"(\d+)x(\d+)", self.shell("wm size"))
        if not m:
            raise BridgeError("could not read screen size")
        return int(m.group(1)), int(m.group(2))

    # ---------- app lifecycle ----------

    def force_stop(self, package: str):
        self.shell(f"am force-stop {package}")

    def launch(self, package: str, activity: str = "", settle: float = 2.5):
        if activity:
            self.shell(f"am start -W -n {package}/{activity}")
        else:
            self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1")
        time.sleep(settle)

    def restart(self, package: str, activity: str = ""):
        self.force_stop(package)
        time.sleep(0.8)
        self.launch(package, activity)

    def packages(self, needle: str = "") -> list:
        out = self.shell("pm list packages -3")
        names = sorted(l.split(":", 1)[1].strip() for l in out.splitlines() if ":" in l)
        return [n for n in names if needle.lower() in n.lower()] if needle else names

    def stable_state(self, tries: int = 4, gap: float = 0.7) -> State:
        """Poll until two consecutive dumps fingerprint identically. Stops the
        crawler from recording half-rendered screens as distinct nodes."""
        prev = self.state()
        for _ in range(tries - 1):
            time.sleep(gap)
            cur = self.state()
            if cur.fingerprint == prev.fingerprint:
                return cur
            prev = cur
        return prev


def devices(adb: str = "adb") -> list:
    p = subprocess.run([adb, "devices"], capture_output=True, timeout=20)
    out = p.stdout.decode("utf-8", "replace")
    return [l.split("\t")[0] for l in out.splitlines()[1:]
            if "\tdevice" in l]

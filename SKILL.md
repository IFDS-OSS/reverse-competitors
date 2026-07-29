---
name: reverse-competitors
description: Reverse-map a competitor Android app's screens and navigation into a flow graph plus a clean English UX report, by driving a physical device over adb only (zero device-side footprint). Use for competitive UX research on an Android app when you have a physical terminal/phone reachable via `adb devices`. Covers POS/payment terminals, WebView PWAs, and normal native apps; handles English and non-Latin (e.g. Persian/Arabic) UIs and always emits English output. Not for iOS, not for static APK analysis alone, not for anything that moves money or changes account/merchant state.
---

# reverse-competitors

Drive a physical Android device to map a target app's screens + flows, then emit a
self-contained UX report. adb-only: no instrumentation APK, no agent on the device
(matters on payment terminals — an instrumentation APK can trip attestation).

## When to use

- Competitive UX teardown of an Android app you can install on a device you control.
- You have `adb` on PATH and exactly one target device via `adb devices`.
- You want a flow graph (`graph.json` + Mermaid) and a readable report, not a one-off screen recording.

Do **not** use for: iOS; static-only APK analysis (different tool); any flow that
moves money or changes account/merchant/terminal settings (those are human-gated).

## Hard safety rules (do not override)

1. **Never autonomously tap money-moving or state-changing controls.** `BLOCKED_PATTERN`
   in `bridge.py` gates this; `Bridge.tap()` raises on a blocked element. Never pass
   `force=True` from automated code — only the interactive `drive.py` `T` command may,
   after a human types `YES`. Err toward over-blocking; **adding** blocklist terms is
   fine and encouraged, **removing** one is a human decision recorded with a reason.
2. **No device-side installs without asking the human first** (helper APKs, ADBKeyboard,
   a newer WebView). Zero footprint is the default. If a step seems to need an install,
   stop and ask.
3. **Screenshots and the APK stay local. Never upload them to any third-party service** —
   no online APK analyzers, no cloud device farms, **and no LLM API** (screenshots carry
   merchant identifiers / transaction data). This means **Phase 3 (model-driven crawl)
   sends screenshots to the API and must not run without explicit legal sign-off.**
4. **No LLM in the loop before Phase 3.** Phases 0–2 must be fully deterministic so a bad
   crawl is provably the bridge's fault, not a model's judgement.
5. **Deterministic Python always owns the graph, frontier, dedup, replay, budget and
   blocklist.** A model (Phase 3) only ever *chooses which element to touch*. It never
   holds the graph.
6. **Escalate, don't decide** for: any device install, removing a blocklist term, any
   `force=True`, uploading anything, walking a real transaction, or changing device/
   account/merchant settings.

## Prerequisites

- `adb` on PATH; one device: `adb devices` → exactly one `... device`.
- Python 3, standard library only (Pillow only if you ever do Phase 3 downscaling).
- Target app installed and at the screen you want the crawl to start from (log in by hand
  first — OTP/login is a manual gate).
- Set the target: `export POS_SERIAL=<serial>` (auto-detects if one device) and
  `export POS_PKG=<package>` (required). Or pass `crawl.py --serial/--package`.

## Pipeline (phases are gated — don't start N+1 until N passes)

Run everything from a working folder; `run/` and `report/` are created relative to CWD.

### Phase 0 — probe
```
python preflight.py --find <app-substring>
```
Reports device/OS/ABI, dump+screencap latency, security posture, and the package. **Gates:**
if UI dump fails all samples → the ROM restricts `uiautomator`, stop. If dump median > 3s →
report projected crawl time, wait for a scope decision. Report to the human; don't self-proceed.

### Phase 1 — manual verification (`drive.py`, interactive)
```
python drive.py --app <package>
```
Walk by hand; you're checking the bridge, not the app. Confirm: 20+ actions no dropped taps;
a screen revisits to the **same** fingerprint; changing content (balance/clock/list) does **not**
make a new fingerprint; two different screens don't collide. Write `notes/back-behaviour.md`
(which screens BACK exits the app from / no-ops / hangs) and `notes/blocklist-hits.md`.

### Phase 2 — deterministic crawler (`crawl.py`, no LLM)
```
python crawl.py --budget 300 --max-depth 6 --time-limit 45
```
BFS over the frontier; blocklist-gated; writes `run/<ts>/graph.json` continuously and on any
exit (SIGINT/exception too). **Acceptance:** graph loads/validates; every `ok` edge's `to`
exists in `screens`; screen count plausible vs the manual walk; **zero blocked taps (assert
from the log, don't eyeball)**; re-run with same budget → same screen set.

### Phase 4 — reporting (`report.py`)
```
python report.py            # reads newest run/<ts>/, writes report/
```
Emits a **self-contained `report/`** (see structure below).

### Phase 3 — model-driven policy (GATED — see rule 3)
Swap only the choice function for a `claude-sonnet-5` call (tools: `choose`, `label_screen`,
`flag`, `go_back`); validate every tool call against the live frontier, fall back to Phase 2's
pick after 3 rejects. Synthesis pass uses `claude-opus-5`. **Requires legal sign-off** because
it sends live-app screenshots + traffic to the API. Not built in these scripts by default.

## Report structure (the deliverable)

`report.py` produces a portable folder — hand this over as-is:
```
report/
├── screens.md        inventory: #, name, purpose, entry path (taps from home), element count, screenshot link
├── flows.md          per-section ordered tap paths, home → screen, with screenshot links
├── walls.md          blocked taps, gated screens, needs-human flags, Persian/non-ASCII input blocks — the manual-pass worklist
├── comparison.md     competitor taps-to-reach filled; your app's column left for a human
├── graph.mmd         Mermaid `flowchart LR` — paste into any Mermaid viewer
└── screenshots/      every screen copied + renamed NN-<slug>.png (01-dashboard.png, …)
```
**Language & English output.** The tool is language-agnostic (English or non-Latin UIs
like Persian/Arabic). All report output stays English: screen names/purposes are English
(human/Phase-3 labeled), screenshot filenames are English slugs (`NN-<name>.png`; a
non-Latin or unlabeled screen falls back to `NN-screen.png` / `Screen N`), and action
labels are English-first — `candidates()` prefers an ASCII `content-desc`/`resource-id`
over the on-screen text, so most edges/paths read in English; only controls with no
English identifier keep their on-screen text. `BLOCKED_PATTERN` matches both scripts, so
money/state gating works regardless of UI language.

Rules that make the report *clean*:
- **Human-label the screens** before the final report: fill `screens[fp].name`/`.purpose` in
  `graph.json` (English, for the comparison), then re-run `report.py`. `report.py` copies each
  screenshot to `screenshots/NN-<name>.png` and links it — so files read as the screen names,
  not fingerprints. Verify ambiguous screens against the actual screenshot (modals over a
  parent screen, list-filter dialogs, edit dialogs with the keyboard up all look alike by labels).
- Blocked/gated/input-blocked items go to `walls.md` as the supervised-pass worklist.
- Keep merchant-identifying screenshots local (rule 3).

## Techniques baked into the scripts (hard-won — keep them)

- **WebView PWA apps.** If the app is a WebView shell and the SPA won't render (blank/splash),
  check `logcat` for JS `SyntaxError` — an old device WebView can't parse a modern bundle.
  Updating the device WebView is a **device-side install → ask first** (rule 2). A modern
  WebView's accessibility bridge *does* expose the web DOM to `uiautomator`, so the crawl
  becomes viable once it renders.
- **Coordinate frontier.** Div-soup SPAs expose text but mark **nothing clickable**, so
  `State.actionable()` is empty. `stepwalk.candidates()` builds the frontier from text/
  `content-desc` leaf nodes and taps by **coordinate**. `tier()`/`_NAV_HINT` push navigation
  controls to the front so BFS finds all top-level sections before descending. Tune `_NAV_HINT`
  and `BLOCKED_PATTERN` to the app's language.
- **Fingerprint = skeleton with repeated sibling subtrees collapsed** (`bridge._parse`), so a
  list with 3 vs 30 rows fingerprints identically. Dedup: exact fp, else resource-id Jaccard,
  else **label-set Jaccard** (WebViews often lack resource-ids and re-fingerprint across visits).
- **Backtracking: characterize BACK first, then usually avoid it.** On the POS unit tested,
  hardware BACK exited the app from home *and* hung `adb input` for 30s. `crawl.replay()` uses
  **restart + replay the shortest label-path from root**, never a blind BACK chain; every
  navigation is verified by fingerprint (label-tolerant).
- **Fast `no_change` path + transport resilience.** Most coordinate taps no-op on dead text —
  one quick dump handles those cheaply; only settle patiently when something changed. adb
  timeouts are wrapped as recoverable `BridgeError` and one flaky action is skipped (recover via
  restart) instead of crashing the crawl. `graph.json` is always written on exit.

## Files

`scripts/`: `bridge.py` (device layer + blocklist + fingerprint), `preflight.py` (Phase 0),
`drive.py` (Phase 1 interactive + record mode), `stepwalk.py` (supervised one-action stepper +
`candidates()`), `crawl.py` (Phase 2 BFS crawler), `report.py` (Phase 4). Copy them into your
working folder for a run; edit `POS_SERIAL`/`POS_PKG` and the blocklist for the target.

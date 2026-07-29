"""
Phase-4 reporting. Reads a run/<ts>/graph.json (+ screenshots) and writes into
report/: graph.mmd, screens.md, flows.md, walls.md, comparison.md.

No LLM here. Screen names/purposes come from graph.json if a phase-3 pass filled
them; otherwise we fall back to the screen's most descriptive Persian label so the
inventory is still readable. That fallback is marked so nobody mistakes it for a
human/model annotation.

Usage:  python report.py [--run run/<ts>]  [--out report]
"""
import argparse
import json
import re
import shutil
from collections import defaultdict, deque
from pathlib import Path

_ASCII_ICON = re.compile(r"^[a-z0-9_]+$")  # content-desc icon names like finance_wallet


def latest_run():
    runs = sorted(Path("run").glob("*/graph.json"))
    if not runs:
        raise SystemExit("no run/*/graph.json found")
    return runs[-1].parent


def best_label(screen):
    """An English name for a screen: its human/model name if set, else a best-effort
    English fallback. Output stays English regardless of the app's UI language: a
    non-Latin (e.g. Persian) label is never used as a name — we fall back to
    'Screen N' so markdown and screenshot filenames are always English."""
    if screen.get("name"):
        return screen["name"], False
    for lbl in screen.get("labels", []):
        if _ASCII_ICON.match(lbl):          # raw icon id like finance_wallet — skip
            continue
        if not lbl.isascii():               # non-Latin text — skip (keep output English)
            continue
        if re.fullmatch(r"[\d,.\s]+", lbl):
            continue
        if len(lbl) < 2:
            continue
        return lbl, True                    # provisional English label
    return f"Screen {screen.get('n', '?')}", True


def short(fp):
    return fp[:8]


def slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s or "screen"


def copy_shots(g, run, out):
    """Copy each screen's PNG into report/screenshots/ named NN-<slug>.png so the
    report folder is self-contained and the files read as the screen names.
    Returns {fp: 'screenshots/NN-slug.png'}."""
    sd = out / "screenshots"
    if sd.exists():
        shutil.rmtree(sd)
    sd.mkdir(parents=True)
    m = {}
    for fp, s in sorted(g["screens"].items(), key=lambda kv: kv[1]["n"]):
        src = run / (s.get("screenshot") or "")
        if s.get("screenshot") and src.exists():
            fname = f"{s['n']:02d}-{slug(s.get('name'))}.png"
            shutil.copyfile(src, sd / fname)
            m[fp] = f"screenshots/{fname}"
        else:
            m[fp] = None
    return m


def build_mmd(g):
    lines = ["flowchart LR"]
    names = {}
    for fp, s in g["screens"].items():
        name, prov = best_label(s)
        names[fp] = name
        tag = f"{s['n']}. {name}"
        lines.append(f'  n{short(fp)}["{tag}"]')
    seen_edge = set()
    for e in g["edges"]:
        if e["status"] == "blocked":
            continue  # walls shown separately; keep the flow map legible
        if e["status"] == "no_change" or not e.get("to"):
            continue
        key = (e["from"], e["to"], e["action"]["label"])
        if key in seen_edge:
            continue
        seen_edge.add(key)
        lbl = e["action"]["label"].replace('"', "'")[:24]
        lines.append(f'  n{short(e["from"])} -->|{lbl}| n{short(e["to"])}')
    # blocked edges as red wall stubs
    walln = 0
    for e in g["edges"]:
        if e["status"] == "blocked":
            walln += 1
            wid = f"wall{walln}"
            lbl = e["action"]["label"].replace('"', "'")[:24]
            lines.append(f'  {wid}["🚫 {lbl}"]')
            lines.append(f'  n{short(e["from"])} -.->|blocked| {wid}')
    return "\n".join(lines) + "\n", names


def entry_paths(g):
    """shortest path root->each screen, as list of action labels."""
    root = None
    for fp, s in g["screens"].items():
        if s["n"] == 1:
            root = fp
    adj = defaultdict(list)
    for e in g["edges"]:
        if e["status"] == "ok" and e.get("to"):
            adj[e["from"]].append((e["to"], e["action"]["label"]))
    paths = {root: []}
    q = deque([root])
    while q:
        cur = q.popleft()
        for nxt, lbl in adj[cur]:
            if nxt not in paths:
                paths[nxt] = paths[cur] + [lbl]
                q.append(nxt)
    return root, paths


def write_screens(g, names, out, shots):
    root, paths = entry_paths(g)
    rows = ["| # | Screen | Purpose | Entry path (taps from home) | Elements | Screenshot |",
            "|---|---|---|---|---|---|"]
    for fp, s in sorted(g["screens"].items(), key=lambda kv: kv[1]["n"]):
        name, prov = best_label(s)
        nm = name + (" *(auto)*" if prov else "")
        purpose = s.get("purpose") or "—"
        p = paths.get(fp)
        pth = "home" if p == [] else (" → ".join(p) if p else "*(unreached)*")
        rel = shots.get(fp)
        shot = f"[`{rel.split('/')[-1]}`]({rel})" if rel else "—"
        rows.append(f"| {s['n']} | {nm} | {purpose} | {pth} | {len(s.get('elements', []))} | {shot} |")
    (out / "screens.md").write_text(
        "# Screen inventory\n\n"
        f"Device: `{g['meta'].get('device')}`  ·  Package: `{g['meta'].get('package')}`  ·  "
        f"{len(g['screens'])} screens, {g['meta'].get('actions_used')} actions.\n\n"
        "Names/purposes are human-labeled from the saved screenshots (no phase-3 "
        "LLM pass — that is gated on legal sign-off). Any `*(auto)*` suffix marks a "
        "screen left unlabeled, named by its first descriptive label as a fallback.\n\n"
        + "\n".join(rows) + "\n",
        encoding="utf-8")


def write_flows(g, names, out, shots):
    root, paths = entry_paths(g)
    # group screens by their first hop from root = top-level section
    sections = defaultdict(list)
    for fp, p in paths.items():
        if not p:
            continue
        sections[p[0]].append((len(p), fp))
    body = ["# Task flows\n",
            "Ordered tap paths from the home dashboard to each reachable screen, "
            "grouped by the first navigation choice. Screenshots in the run dir.\n"]
    for first in sorted(sections, key=lambda k: min(d for d, _ in sections[k])):
        body.append(f"\n## Section: {first}\n")
        for depth, fp in sorted(sections[first]):
            s = g["screens"][fp]
            name, _ = best_label(s)
            steps = " → ".join(["home"] + paths[fp])
            rel = shots.get(fp)
            shot = f"[`{rel.split('/')[-1]}`]({rel})" if rel else "—"
            body.append(f"- **{name}** (screen {s['n']}, {depth} taps): {steps}  {shot}")
    (out / "flows.md").write_text("\n".join(body) + "\n", encoding="utf-8")


def write_walls(g, names, out):
    lines = ["# Walls — blocked / gated / needs-human\n",
             "Everything the crawler would not or could not walk. This is the "
             "worklist for a supervised manual pass.\n",
             "## Blocked taps (blocklist-gated, never tapped)\n",
             "| From screen | Control | Reason |", "|---|---|---|"]
    for e in g["edges"]:
        if e["status"] == "blocked":
            frm = g["screens"].get(e["from"], {})
            fn = best_label(frm)[0] if frm else short(e["from"])
            lines.append(f"| {fn} | {e['action']['label']} | matched BLOCKED_PATTERN |")
    lines += ["\n## Flags\n", "| Step | Screen | Kind | Note |", "|---|---|---|---|"]
    for f in g["flags"]:
        frm = g["screens"].get(f["screen"], {})
        fn = best_label(frm)[0] if frm else short(f["screen"])
        lines.append(f"| {f['step']} | {fn} | {f['kind']} | {f['note']} |")
    lines += ["\n## Known transport limits\n",
              "- Persian text entry is blocked (`input text` is ASCII-only); any "
              "screen needing Persian input is a supervised-pass item.",
              "- Login/OTP is a manual gate (SMS OTP); the crawl runs from an "
              "already-authenticated session.",
              "- Coordinate frontier: screens with no descriptive labels may under-report tappables."]
    (out / "walls.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_comparison(g, names, out):
    root, paths = entry_paths(g)
    # candidate "tasks" = named/leaf screens with their tap-depth as taps-to-reach
    rows = ["| Task | Sep Plus taps-to-reach | Our app taps | Notes |",
            "|---|---|---|---|"]
    for fp, s in sorted(g["screens"].items(), key=lambda kv: kv[1]["n"]):
        if s["n"] == 1:
            continue
        name, _ = best_label(s)
        p = paths.get(fp)
        taps = len(p) if p else "?"
        rows.append(f"| Reach «{name}» | {taps} | _(tbd)_ | |")
    (out / "comparison.md").write_text(
        "# UX comparison scaffold\n\n"
        "Competitor (Sep Plus) taps-to-reach are derived from the crawl's shortest "
        "path from home. Our own app's numbers are filled in by a human.\n\n"
        + "\n".join(rows) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run")
    ap.add_argument("--out", default="report")
    args = ap.parse_args()
    run = Path(args.run) if args.run else latest_run()
    g = json.loads((run / "graph.json").read_text())
    out = Path(args.out)
    out.mkdir(exist_ok=True)

    shots = copy_shots(g, run, out)
    mmd, names = build_mmd(g)
    (out / "graph.mmd").write_text(mmd, encoding="utf-8")
    write_screens(g, names, out, shots)
    write_flows(g, names, out, shots)
    write_walls(g, names, out)
    write_comparison(g, names, out)
    print(f"report/ written from {run}/  "
          f"({len(g['screens'])} screens, {len(g['edges'])} edges, "
          f"{sum(1 for v in shots.values() if v)} screenshots copied)")


if __name__ == "__main__":
    main()

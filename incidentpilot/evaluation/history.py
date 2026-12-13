"""Which code produced a batch, and the one-row-per-version benchmark history.

Every `make eval` writes <batch>/meta.json with the git commit and, if the benchmarked
code is exactly a tagged version, that tag. "Benchmarked code" is CODE_PATHS: everything
that changes what the systems see, do or are scored on (agents, tools, backends, harness
loop, scoring, fault catalog and splits, cluster config). The report and this file only
format results, and README/docs edits change no number, so none of them stop a batch
from counting as benchmark-v1. Run options (repeats, split, systems) go into meta.json.

`make history` turns one or more batches of the same version into a row of
docs/benchmark-history.md. It refuses to mix versions or models, so a v1-vs-v2
comparison can't quietly compare different things.
"""

from __future__ import annotations

import json
import statistics
import subprocess
from collections import defaultdict
from pathlib import Path

CODE_PATHS = ["incidentpilot", "infra", "faults",
              ":(exclude)incidentpilot/evaluation/report.py", ":(exclude)incidentpilot/evaluation/history.py"]
HISTORY_START = "<!-- history:start -->"
HISTORY_END = "<!-- history:end -->"
SYSTEM_ORDER = ["p0", "b0", "b1", "b2", "b2-nocritic", "b2-noprefilter"]
HEADER = ("| Version | Date | Model | Split | Faults × repeats | Top-1 | Fault type | Action ok "
          "| False alarms | Gemini calls | Batches | What changed |")


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return p.returncode, p.stdout.strip()


def git_info(root: Path) -> dict:
    """Commit, nearest tag, and whether the benchmarked code is exactly that tag."""
    code, commit = _git(root, "rev-parse", "HEAD")
    if code:
        return {"commit": None, "tag": None, "code_matches_tag": False}
    _, describe = _git(root, "describe", "--tags", "--always", "--dirty")
    code, tag = _git(root, "describe", "--tags", "--abbrev=0")
    tag = tag if code == 0 and tag else None
    matches = False
    if tag:
        # Working tree (committed or not) vs the tag, for the benchmarked paths only.
        same, _ = _git(root, "diff", "--quiet", tag, "--", *CODE_PATHS)
        _, untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--", *CODE_PATHS)
        matches = same == 0 and not untracked
    return {"commit": commit, "describe": describe, "tag": tag, "code_matches_tag": matches}


def write_meta(out_dir: Path, root: Path, **extra) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {**git_info(root), **extra}
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def read_meta(batch: Path) -> dict | None:
    path = batch / "meta.json"
    return json.loads(path.read_text()) if path.exists() else None


def version_of(metas: dict[str, dict | None], tag_override: str | None = None) -> tuple[str | None, list[str]]:
    """The one tagged version these batches ran, or the reasons there isn't one."""
    problems: list[str] = []
    tags = set()
    for name, meta in metas.items():
        if meta is None:
            if not tag_override:
                problems.append(f"{name}: no meta.json (made before version tracking); pass TAG=<tag> "
                                "if you know which tagged code produced it")
            continue
        if not meta.get("code_matches_tag"):
            problems.append(f"{name}: code was not exactly a tagged version ({meta.get('describe')}); "
                            "tag the code before benchmarking it")
            continue
        tags.add(meta["tag"])
    if tag_override:
        tags.add(tag_override)
    if len(tags) > 1:
        problems.append(f"batches come from different versions: {sorted(tags)}; one row is one version")
    return (tags.pop() if len(tags) == 1 and not problems else None), problems


def gemini_calls(rows: list[dict]) -> int:
    """Model requests the batch spent: agent calls plus one per proposer call."""
    return sum((r.get("llm_calls") or 0) + (1 if r.get("proposal_raw") or r.get("proposer_error") else 0)
               for r in rows if r.get("system"))


def _per_system(rows: list[dict], key: str, mean_sd: bool = False) -> str:
    present = [s for s in SYSTEM_ORDER if any(r["system"] == s for r in rows)]
    cells = []
    for system in present:
        g = [r for r in rows if r["system"] == system and r.get(key) is not None]
        if not g:
            cells.append("-")
            continue
        if mean_sd:
            per = defaultdict(list)
            for r in g:
                per[(r.get("batch"), r["repeat"])].append(r[key])
            vals = [sum(v) / len(v) * 100 for v in per.values()]
            cell = f"{statistics.mean(vals):.0f}"
            cells.append(cell + (f"±{statistics.stdev(vals):.0f}" if len(vals) > 1 else ""))
        else:
            cells.append(f"{sum(r[key] for r in g) / len(g) * 100:.0f}")
    return " / ".join(cells) + f" ({' / '.join(s.upper() for s in present)})" if present else "-"


def history_row(rows: list[dict], version: str, batches: list[str], note: str) -> str:
    scored = [r for r in rows if r.get("system") and r.get("split") != "control"]
    controls = [r for r in rows if r.get("system") and r.get("split") == "control"]
    if not scored:
        raise ValueError("no scored fault runs in these batches")
    models = sorted({r["model"] for r in scored if r["system"] != "p0"}) or ["none"]
    splits = sorted({r["split"] for r in scored})
    repeats = len({(r.get("batch"), r["repeat"]) for r in scored})
    faults = len({r["fault_id"] for r in scored})
    llm = [r for r in scored if r["system"] != "p0"]
    alarms = (f"{sum(bool(r.get('false_alarm')) for r in controls)}/{len(controls)}" if controls else "-")
    date = max(b[:8] for b in batches)
    return (f"| {version} | {date[:4]}-{date[4:6]}-{date[6:]} | {', '.join(models)} | {'+'.join(splits)} | "
            f"{faults} × {repeats} | {_per_system(scored, 'top1', mean_sd=True)} | "
            f"{_per_system(llm, 'fault_type')} | {_per_system(llm, 'action_correct')} | {alarms} | "
            f"{gemini_calls(rows):,} | {', '.join(batches)} | {note.strip() or '-'} |")


def append_history(path: Path, row: str) -> str:
    """Add the row; a row for the same version and split is replaced, so re-running is safe."""
    key = row.split("|")[1].strip(), row.split("|")[4].strip()
    if path.exists() and HISTORY_START in path.read_text():
        text = path.read_text()
        before, rest = text.split(HISTORY_START, 1)
        table, after = rest.split(HISTORY_END, 1)
        lines = [ln for ln in table.strip().splitlines()[2:]
                 if (ln.split("|")[1].strip(), ln.split("|")[4].strip()) != key]
    else:
        before, after, lines = (path.read_text() if path.exists() else "# Benchmark history\n\n"), "\n", []
    lines.append(row)
    block = "\n".join([HISTORY_START, HEADER, "|" + "---|" * 12, *lines, HISTORY_END])
    path.write_text(before.rstrip("\n") + "\n\n" + block + after)
    return block

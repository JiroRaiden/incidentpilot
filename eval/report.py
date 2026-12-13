"""Print the results table for one or more evaluation batches.

  python eval/report.py [--batch <batch> [<batch> ...]] [--readme]
  python eval/report.py --batch <batch> [<batch> ...] --history "what changed" [--tag benchmark-v1]

A batch is eval/results/<timestamp> or just <timestamp>; default: the latest.
Several batches are merged into one table, e.g. repeats of the same version run on
different days (quota). --readme writes the table into README.md. --history adds one
row for this version to docs/benchmark-history.md; it refuses batches that mix
versions or ran untagged code (incidentpilot/evaluation/history.py).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from incidentpilot.evaluation.history import append_history, history_row, read_meta, version_of  # noqa: E402
from incidentpilot.evaluation.report import load_batches, load_prices, summarize, update_readme  # noqa: E402

RESULTS = ROOT / "eval" / "results"
HISTORY = ROOT / "docs" / "benchmark-history.md"


def resolve(name: str) -> Path:
    path = Path(name)
    if not (path / "runs.jsonl").exists():
        path = RESULTS / name
    if not (path / "runs.jsonl").exists():
        sys.exit(f"{name}: no runs.jsonl there or in {RESULTS}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", nargs="+", default=[], help="one or more batches (default: the latest)")
    parser.add_argument("--readme", action="store_true", help="write the table into README.md")
    parser.add_argument("--history", metavar="NOTE", help="add this version's row to docs/benchmark-history.md")
    parser.add_argument("--tag", help="version tag for old batches that have no meta.json")
    args = parser.parse_args()

    if args.batch:
        batches = [resolve(b) for b in args.batch]
    else:
        latest = max((p for p in RESULTS.glob("*/") if (p / "runs.jsonl").exists()), default=None)
        if latest is None:
            sys.exit("no results yet; run `make eval` first")
        batches = [latest]
    names = sorted(b.name for b in batches)
    rows = load_batches(batches)

    metas = {b.name: read_meta(b) for b in batches}
    version, problems = version_of(metas, args.tag)
    if version:
        label = f"version `{version}`"
    elif any(m is None for m in metas.values()):
        label = "version not recorded"
    else:
        label = "untagged code"
    table = summarize(rows, load_prices(ROOT / "eval" / "prices.yaml"))
    print(f"batch: {', '.join(names)} ({label})\n\n{table}")

    if args.readme:
        update_readme(ROOT / "README.md", f"{label.capitalize()}, batch `{'`, `'.join(names)}`. "
                                          f"Regenerate with `make report`.\n\n{table}")
        print("\nREADME.md updated")
    if args.history is not None:
        if problems:
            sys.exit("not added to the history:\n  " + "\n  ".join(problems))
        append_history(HISTORY, history_row(rows, version, names, args.history))
        print(f"\n{HISTORY.relative_to(ROOT)}: row for {version} written")
    return 0


if __name__ == "__main__":
    sys.exit(main())

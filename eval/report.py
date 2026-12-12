"""Print the results table for an evaluation batch; --readme also writes it into README.md.

  python eval/report.py [--batch eval/results/<timestamp>] [--readme]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from incidentpilot.evaluation.report import load_prices, load_rows, summarize, update_readme  # noqa: E402

RESULTS = ROOT / "eval" / "results"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=Path, help="results directory (default: the latest)")
    parser.add_argument("--readme", action="store_true", help="write the table into README.md")
    args = parser.parse_args()

    batch = args.batch or max((p for p in RESULTS.glob("*/") if (p / "runs.jsonl").exists()), default=None)
    if batch is None:
        sys.exit("no results yet; run `make eval` first")
    table = summarize(load_rows(batch / "runs.jsonl"), load_prices(ROOT / "eval" / "prices.yaml"))
    print(f"batch: {batch.name}\n\n{table}")
    if args.readme:
        update_readme(ROOT / "README.md", f"Batch `{batch.name}`. Regenerate with `make eval`.\n\n{table}")
        print("\nREADME.md updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Write a failure-analysis draft for an evaluation batch.

  python eval/analyze.py [--batch eval/results/<timestamp>]

Output: <batch>/failure-analysis.md (never overwrites docs/; copy the finished
version to docs/failure-analysis.md yourself).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from incidentpilot.evaluation.analysis import draft  # noqa: E402
from incidentpilot.evaluation.report import load_rows  # noqa: E402

RESULTS = ROOT / "eval" / "results"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=Path)
    args = parser.parse_args()
    batch = args.batch or max((p for p in RESULTS.glob("*/") if (p / "runs.jsonl").exists()), default=None)
    if batch is None:
        sys.exit("no results yet; run `make eval` first")
    text = draft(load_rows(batch / "runs.jsonl"), batch.name)
    out = batch / "failure-analysis.md"
    out.write_text(text)
    print(text[:3000] + ("\n..." if len(text) > 3000 else ""))
    print(f"\nwritten to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

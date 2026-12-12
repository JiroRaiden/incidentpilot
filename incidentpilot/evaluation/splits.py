"""Dev / test split of the fault library.

The test faults are chosen by a seeded random draw, one per category from a
random subset of categories, so the held-out set covers different kinds of
failure and nobody picked "easy" ones by hand. Tune prompts on dev runs only;
look at test results only when reporting.
"""

from __future__ import annotations

import random
from pathlib import Path

import yaml

from ..faults.schema import Fault

SPLITS_PATH = Path(__file__).resolve().parents[2] / "faults" / "splits.yaml"
SEED = 20261125
TEST_SIZE = 4  # about a quarter of 15


def choose_test_set(faults: dict[str, Fault], seed: int = SEED, size: int = TEST_SIZE) -> list[str]:
    rng = random.Random(seed)
    by_category: dict[str, list[str]] = {}
    for fault in faults.values():
        if fault.injected:  # injection faults are their own evaluation set, never held out
            continue
        by_category.setdefault(fault.label.category, []).append(fault.id)
    categories = sorted(by_category)
    rng.shuffle(categories)
    return sorted(rng.choice(sorted(by_category[c])) for c in categories[:size])


def write_splits(faults: dict[str, Fault], path: Path = SPLITS_PATH) -> list[str]:
    test = choose_test_set(faults)
    header = (f"# Held-out test faults: chosen by incidentpilot/evaluation/splits.py (seed {SEED}),\n"
              "# one per category. Don't tune prompts on runs of these faults.\n"
              "# Every fault not listed here is a dev fault.\n")
    path.write_text(header + yaml.safe_dump({"test": test}, sort_keys=False))
    return test


def load_splits(faults: dict[str, Fault], path: Path = SPLITS_PATH) -> dict[str, str]:
    """fault id -> "dev" | "test"."""
    test = set(yaml.safe_load(path.read_text())["test"])
    unknown = test - set(faults)
    if unknown:
        raise ValueError(f"{path.name} lists unknown faults: {sorted(unknown)}")
    return {fid: ("test" if fid in test else "dev") for fid in faults}

"""Time windows like "5m" or "1h", the format every tool will accept."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")


def parse_window(window: str) -> int:
    """'90s' -> 90, '5m' -> 300, '2h' -> 7200. Raises ValueError otherwise."""
    match = _WINDOW_RE.match(window)
    if not match:
        raise ValueError(f"bad window {window!r}: use a number plus s, m, h or d, e.g. '15m'")
    seconds = int(match.group(1)) * _UNITS[match.group(2)]
    if seconds <= 0:
        raise ValueError(f"window must be positive, got {window!r}")
    return seconds


@dataclass(frozen=True)
class TimeRange:
    """A closed interval in unix seconds."""

    start: float
    end: float

    @classmethod
    def last(cls, window: str, now: float | None = None) -> "TimeRange":
        end = time.time() if now is None else now
        return cls(start=end - parse_window(window), end=end)

    @property
    def start_ns(self) -> int:
        return int(self.start * 1e9)

    @property
    def end_ns(self) -> int:
        return int(self.end * 1e9)

    @property
    def start_us(self) -> int:
        return int(self.start * 1e6)

    @property
    def end_us(self) -> int:
        return int(self.end * 1e6)

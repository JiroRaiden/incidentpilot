"""Log anomalies: log templates (Drain3) that are new or surging.

Drain groups lines into templates by walking a fixed-depth tree keyed on line
length and leading tokens, then merging lines whose tokens are similar enough:
"could not retrieve cart: ... addr 10.0.0.1:7070" and "... addr 10.0.0.9:7070"
become one template "could not retrieve cart: ... addr <*>".

Per service, the miner sees baseline lines (about 25 min before the alert)
and recent lines (the last 3 min). A template is anomalous when its recent
rate is far above its baseline rate, including templates never seen before.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass

from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

from ..backends import LokiClient
from ..faults.schema import APP_SERVICES
from ..timeutil import TimeRange
from ..tools.base import redact
from ..tools.telemetry import _normalize, _parse_line

logging.getLogger("drain3").setLevel(logging.WARNING)
ERRORISH = re.compile(r"error|warn|fail|exception|timeout|refused|unavailable|deadline|panic|fatal|oom|killed", re.I)


@dataclass(frozen=True)
class LogAnomaly:
    service: str
    template: str
    recent_count: int
    baseline_per_window: float   # baseline rate scaled to the recent window's length
    ratio: float                 # (recent rate + eps) / (baseline rate + eps)
    errorish: bool


def _miner() -> TemplateMiner:
    config = TemplateMinerConfig()
    config.drain_sim_th = 0.5
    config.profiling_enabled = False
    return TemplateMiner(config=config)


def _rate(n_lines: int, limit: int, oldest_ns: int | None, newest_ns: int | None, window_s: float) -> float:
    """Lines per second. If the query hit its limit, the lines only cover part of the window."""
    if n_lines >= limit and oldest_ns and newest_ns and newest_ns > oldest_ns:
        return n_lines / ((newest_ns - oldest_ns) / 1e9)
    return n_lines / window_s


def template_anomalies(lines_base: list[str], lines_recent: list[str], base_rate_scale: float,
                       recent_rate_scale: float, recent_window_s: float, min_count: int = 3,
                       min_ratio: float = 4.0) -> list[tuple[str, int, float, float]]:
    """Pure core, testable without Loki. Returns (template, recent_count, baseline_per_window, ratio)."""
    miner = _miner()
    base_counts: dict[int, int] = {}
    recent_counts: dict[int, int] = {}
    for line in lines_base:
        cid = miner.add_log_message(line)["cluster_id"]
        base_counts[cid] = base_counts.get(cid, 0) + 1
    for line in lines_recent:
        cid = miner.add_log_message(line)["cluster_id"]
        recent_counts[cid] = recent_counts.get(cid, 0) + 1
    templates = {c.cluster_id: c.get_template() for c in miner.drain.clusters}
    eps = 1.0 / max(recent_window_s, 1.0)  # "one line per window" smoothing
    out = []
    for cid, n_recent in recent_counts.items():
        if n_recent < min_count:
            continue
        recent_rate = n_recent * recent_rate_scale
        base_rate = base_counts.get(cid, 0) * base_rate_scale
        ratio = (recent_rate + eps) / (base_rate + eps)
        if ratio >= min_ratio:
            out.append((templates[cid], n_recent, base_rate * recent_window_s, ratio))
    return out


def log_anomalies(loki: LokiClient, ns: str, started_at: float, now: float, baseline_s: float = 1500,
                  gap_s: float = 300, recent_s: float = 180, limit: int = 1000) -> list[LogAnomaly]:
    out: list[LogAnomaly] = []
    base_range = TimeRange(started_at - gap_s - baseline_s, started_at - gap_s)
    recent_range = TimeRange(now - recent_s, now)
    for svc in sorted(APP_SERVICES):
        selector = f'{{namespace="{ns}", app="{svc}"}}'
        base = loki.query_range(selector, base_range, limit=limit)
        recent = loki.query_range(selector, recent_range, limit=limit)
        if not recent:
            continue

        def messages(entries):
            return [_normalize(_parse_line(e.line)[1]) for e in entries if redact(e.line)]

        def per_line_rate(entries, window_s):
            if not entries:
                return 0.0
            ts = [e.timestamp_ns for e in entries]
            return _rate(len(entries), limit, min(ts), max(ts), window_s) / len(entries)

        found = template_anomalies(
            messages(base), messages(recent),
            base_rate_scale=per_line_rate(base, baseline_s) if base else 1.0 / baseline_s,
            recent_rate_scale=per_line_rate(recent, recent_s),
            recent_window_s=recent_s)
        for template, n, base_per_window, ratio in found:
            out.append(LogAnomaly(svc, template[:200], n, round(base_per_window, 1), round(ratio, 1),
                                  bool(ERRORISH.search(template))))
    return sorted(out, key=lambda a: (-a.errorish, -math.log2(a.ratio) * a.recent_count))

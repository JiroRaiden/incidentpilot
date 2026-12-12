"""Telemetry pre-filter: cheap statistics that rank what's unusual before any LLM reads anything.

run_prefilter() -> Prefilter(metric anomalies, log anomalies, service ranking)
render()        -> the ~600-token text the orchestrator (and get_anomalies) sees
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..tools.base import Backends
from .logs import LogAnomaly, log_anomalies
from .metrics import MetricAnomaly, metric_anomalies

# How a service's anomalies add up to one score. Heuristic weights; tune them
# on dev faults only and record the change in docs/design.md.
METRIC_CAP = 20.0
LOG_WEIGHT = 4.0         # one doubling of a log template's rate ~ z of 4
NON_ERROR_LOG_FACTOR = 0.5


@dataclass
class Prefilter:
    metrics: list[MetricAnomaly] = field(default_factory=list)
    logs: list[LogAnomaly] = field(default_factory=list)
    ranking: list[tuple[str, float]] = field(default_factory=list)  # (service, score), best first
    errors: list[str] = field(default_factory=list)                  # backends that failed


def anomaly_score(a: MetricAnomaly | LogAnomaly) -> float:
    if isinstance(a, MetricAnomaly):
        return min(a.z, METRIC_CAP)
    s = min(LOG_WEIGHT * math.log2(max(a.ratio, 1.0)), METRIC_CAP)
    return s if a.errorish else s * NON_ERROR_LOG_FACTOR


def rank_services(metrics: list[MetricAnomaly], logs: list[LogAnomaly]) -> list[tuple[str, float]]:
    """Service score = its strongest anomaly + half of its second strongest (several signals agree)."""
    per: dict[str, list[float]] = {}
    for a in [*metrics, *logs]:
        per.setdefault(a.service, []).append(anomaly_score(a))
    scored = []
    for svc, scores in per.items():
        scores.sort(reverse=True)
        scored.append((svc, round(scores[0] + 0.5 * (scores[1] if len(scores) > 1 else 0.0), 1)))
    return sorted(scored, key=lambda x: -x[1])


def run_prefilter(b: Backends, started_at: float, now: float) -> Prefilter:
    result = Prefilter()
    try:
        result.metrics = metric_anomalies(b.prometheus, b.namespace, started_at, now)
    except Exception as exc:  # report, don't fail the investigation
        result.errors.append(f"metrics: {exc}")
    try:
        result.logs = log_anomalies(b.loki, b.namespace, started_at, now)
    except Exception as exc:
        result.errors.append(f"logs: {exc}")
    result.ranking = rank_services(result.metrics, result.logs)
    return result


def _fmt(v: float) -> str:
    return f"{v:.3g}"


def render(p: Prefilter, max_metrics: int = 14, max_logs: int = 8) -> str:
    lines = ["Pre-filter: what changed vs the baseline (robust median of ~2 h before the alert; "
             "'now' = last minute). Statistics only; confirm before concluding."]
    if p.errors:
        lines.append("Partial result, failed: " + "; ".join(p.errors))
    if p.ranking:
        lines.append("Services by anomaly score: " + ", ".join(
            f"{i}. {svc} ({score})" for i, (svc, score) in enumerate(p.ranking[:6], 1)))
        lines.append("Symptoms spread to callers: a high score means 'unusual', not 'root cause'.")
    else:
        lines.append("No anomalies above threshold.")
    if p.metrics:
        lines.append("Metric anomalies (robust z-score):")
        lines += [f"  {a.service} {a.signal}: {_fmt(a.current)} now vs {_fmt(a.baseline)} baseline (z {a.z})"
                  for a in p.metrics[:max_metrics]]
        if len(p.metrics) > max_metrics:
            lines.append(f"  ... {len(p.metrics) - max_metrics} weaker metric anomalies")
    if p.logs:
        lines.append("New or surging log templates (last 3 min vs baseline):")
        for a in p.logs[:max_logs]:
            kind = "error-like" if a.errorish else "info"
            lines.append(f"  {a.service} [{kind}] {a.recent_count}x now vs {a.baseline_per_window} before "
                         f"(x{a.ratio:.0f}): {a.template}")
    return "\n".join(lines)


__all__ = ["Prefilter", "rank_services", "render", "run_prefilter"]

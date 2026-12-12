"""Metric anomalies: robust z-scores of "now" against a long baseline.

For each signal, one range query returns a series per service. Baseline =
median and MAD over ~2 h before the alert; current = median of the last minute
(short on purpose: a fault only ~30 s old must already dominate it).

    z = (current - median) / (1.4826 * MAD + floor)

Median/MAD instead of mean/std because the baseline is dirty: evaluation runs
put a fault on the cluster every few minutes, so the "normal" history contains
other incidents. A median ignores them as long as they cover less than half of
the window; a mean would not. The floor stops a perfectly flat baseline (MAD
0, common for restarts) from turning a tiny change into an infinite z.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from ..backends import PrometheusClient
from ..faults.schema import APP_SERVICES

POD_RE = "(.+)-[a-z0-9]{6,10}-[a-z0-9]{5}"   # pod name -> deployment name


def _by_pod(expr: str) -> str:
    return f'label_replace({expr}, "svc", "$1", "pod", "{POD_RE}")'


def _by_deployment(expr: str) -> str:
    return f'label_replace({expr}, "svc", "$1", "deployment", "(.*)")'


def _by_service_name(expr: str) -> str:
    return f'label_replace({expr}, "svc", "$1", "service_name", "(.*)")'


@dataclass(frozen=True)
class Signal:
    name: str
    promql: str
    direction: str          # "up", "down" or "both"
    floor_abs: float
    floor_rel: float = 0.0  # fraction of |median| added to the floor
    count_like: bool = False  # missing now = 0 (e.g. no restarts), not "no data"


def signals(ns: str) -> list[Signal]:
    n = f'namespace="{ns}"'
    c = f'{n}, container!=""'
    restarts = f"increase(kube_pod_container_status_restarts_total{{{n}}}[2m])"
    not_ready = f'kube_pod_status_ready{{{n}, condition="false"}}'
    waiting = f"kube_pod_container_status_waiting_reason{{{n}}}"
    oom = f'kube_pod_container_status_last_terminated_reason{{{n}, reason="OOMKilled"}}'
    throttled = f"rate(container_cpu_cfs_throttled_periods_total{{{c}}}[1m])"
    periods = f"rate(container_cpu_cfs_periods_total{{{c}}}[1m])"
    memory = (f"sum by (pod) (container_memory_working_set_bytes{{{c}}})"
              f' / sum by (pod) (kube_pod_container_resource_limits{{{n}, resource="memory"}})')
    return [
        Signal("error_ratio", _by_service_name("incidentpilot:service_error_ratio:rate1m"), "up", 0.01),
        Signal("latency_p95_ms", _by_service_name("incidentpilot:service_latency_p95_ms:rate1m"), "up", 5.0, 0.15),
        Signal("request_rate", _by_service_name("incidentpilot:service_requests:rate1m"), "both", 0.05, 0.15),
        Signal("restarts", f"sum by (svc) ({_by_pod(restarts)})", "up", 0.5, count_like=True),
        Signal("not_ready_pods", f"sum by (svc) ({_by_pod(not_ready)})", "up", 0.5, count_like=True),
        Signal("waiting_containers", f"sum by (svc) ({_by_pod(waiting)})", "up", 0.5, count_like=True),
        Signal("oom_killed", f"sum by (svc) ({_by_pod(oom)})", "up", 0.5, count_like=True),
        Signal("cpu_throttle_ratio", f"sum by (svc) ({_by_pod(throttled)}) / sum by (svc) ({_by_pod(periods)})",
               "up", 0.05),
        Signal("memory_vs_limit", f"max by (svc) ({_by_pod(memory)})", "up", 0.05),
        # A deployment losing its pods (scaled to zero, pods down) makes its pod-level series vanish,
        # which none of the signals above can see. Its available-replica count drops instead.
        Signal("available_replicas", _by_deployment(f"kube_deployment_status_replicas_available{{{n}}}"),
               "down", 0.1),
    ]


@dataclass(frozen=True)
class MetricAnomaly:
    service: str
    signal: str
    current: float
    baseline: float
    z: float


def robust_z(current: float, history: list[float], direction: str, floor_abs: float, floor_rel: float) -> tuple[float, float]:
    """(z, baseline median). History may be empty (series is new): baseline 0."""
    med = statistics.median(history) if history else 0.0
    mad = statistics.median(abs(v - med) for v in history) if history else 0.0
    z = (current - med) / (1.4826 * mad + floor_abs + floor_rel * abs(med))
    if direction == "up":
        z = max(z, 0.0)
    elif direction == "down":
        z = max(-z, 0.0)
    else:
        z = abs(z)
    return z, med


def metric_anomalies(prom: PrometheusClient, ns: str, started_at: float, now: float,
                     baseline_s: float = 7200, gap_s: float = 300, recent_s: float = 60,
                     min_z: float = 3.0) -> list[MetricAnomaly]:
    out: list[MetricAnomaly] = []
    for sig in signals(ns):
        base_end = started_at - gap_s
        history = {s.labels.get("svc", ""): [v for _, v in s.points if v == v]
                   for s in prom.range(sig.promql, base_end - baseline_s, base_end, 60)}
        recent = {s.labels.get("svc", ""): [v for _, v in s.points if v == v]
                  for s in prom.range(sig.promql, now - recent_s, now, 15)}
        for svc in APP_SERVICES:
            values = recent.get(svc) or []
            if not values:
                if not sig.count_like:
                    continue
                values = [0.0]
            current = statistics.median(values)
            z, med = robust_z(current, history.get(svc, []), sig.direction, sig.floor_abs, sig.floor_rel)
            if z >= min_z:
                out.append(MetricAnomaly(svc, sig.name, current, med, round(min(z, 99.0), 1)))
    return sorted(out, key=lambda a: -a.z)

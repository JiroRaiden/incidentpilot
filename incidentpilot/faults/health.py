"""Is the app healthy enough to start the next run?

Healthy = every query below returns nothing, there is traffic, and no chaos
object exists. "Stably healthy" = that holds for several polls in a row,
because right after cleanup the 1-minute rate windows still contain the
fault's errors and a single good poll can be luck.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from ..backends import PrometheusClient
from .kube import Kubectl, KubectlError

CHAOS_KINDS = "podchaos,networkchaos,stresschaos"


@dataclass(frozen=True)
class Thresholds:
    namespace: str = "boutique"
    max_error_ratio: float = 0.01
    max_p95_ms: float = 1000.0


def _violation_queries(t: Thresholds) -> list[tuple[str, str, tuple[str, ...]]]:
    """(what's wrong, PromQL that returns the offenders, labels to name them by)."""
    ns = f'namespace="{t.namespace}"'
    spec = f"kube_deployment_spec_replicas{{{ns}}}"
    return [
        ("pod not ready", f'kube_pod_status_ready{{{ns}, condition="true"}} == 0', ("pod",)),
        ("container waiting", f"kube_pod_container_status_waiting_reason{{{ns}}} > 0", ("pod", "reason")),
        ("scaled to zero", f"{spec} == 0", ("deployment",)),
        ("replicas unavailable",
         f"kube_deployment_status_replicas_available{{{ns}}} < on (namespace, deployment) {spec}", ("deployment",)),
        ("rollout not finished",
         f"kube_deployment_status_replicas_updated{{{ns}}} < on (namespace, deployment) {spec}", ("deployment",)),
        ("old pods still running",
         f"kube_deployment_status_replicas{{{ns}}} > on (namespace, deployment) {spec}", ("deployment",)),
        ("error ratio above threshold",
         f"incidentpilot:service_error_ratio:rate1m > {t.max_error_ratio}", ("service_name",)),
        ("p95 latency above threshold",
         f"incidentpilot:service_latency_p95_ms:rate1m > {t.max_p95_ms}", ("service_name",)),
    ]


TRAFFIC_QUERY = 'incidentpilot:service_requests:rate1m{service_name="frontend"} > 0'


def violations(prom: PrometheusClient, kube: Kubectl | None, t: Thresholds = Thresholds()) -> list[str]:
    """Human-readable problems. Empty list = healthy right now."""
    problems: list[str] = []
    for what, promql, label_names in _violation_queries(t):
        for sample in prom.instant(promql):
            who = " ".join(sample.labels.get(name, "?") for name in label_names)
            problems.append(f"{what}: {who} ({sample.value:.3g})")
    if not prom.instant(TRAFFIC_QUERY):
        problems.append("no frontend traffic (is the loadgenerator running?)")
    if kube is not None:
        try:
            leftover = kube.names(CHAOS_KINDS)
        except KubectlError as exc:
            problems.append(f"cannot list chaos objects: {exc}")
        else:
            problems += [f"chaos object still present: {name}" for name in leftover]
    return problems


class HealthTimeout(RuntimeError):
    def __init__(self, waited_s: float, last: list[str]):
        super().__init__(f"not stably healthy after {waited_s:.0f}s; last problems: " + "; ".join(last))
        self.last = last


def wait_healthy(
    prom: PrometheusClient,
    kube: Kubectl | None,
    t: Thresholds = Thresholds(),
    consecutive: int = 3,
    interval_s: float = 10,
    timeout_s: float = 360,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    on_poll: Callable[[list[str]], None] | None = None,
) -> float:
    """Block until `consecutive` polls in a row are clean. Returns seconds waited."""
    start = now()
    streak = 0
    while True:
        problems = violations(prom, kube, t)
        if on_poll:
            on_poll(problems)
        streak = 0 if problems else streak + 1
        if streak >= consecutive:
            return now() - start
        if now() - start >= timeout_s:
            raise HealthTimeout(now() - start, problems)
        sleep(interval_s)

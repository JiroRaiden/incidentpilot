"""Phase 1 exit check: can we see the app's error rate, its logs and one trace?

Run after `make cluster` and `make forward` (give metrics ~2 minutes to build
up). Every check prints PASS / WARN / FAIL with a hint; exit code 1 if any FAIL.

This is also the first draft of the evaluation harness's "is the cluster
healthy?" step (plan, evaluation run step 1).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from incidentpilot.backends import BackendError, JaegerClient, LokiClient, PrometheusClient, Trace  # noqa: E402
from incidentpilot.config import Settings, load_settings  # noqa: E402
from incidentpilot.timeutil import TimeRange  # noqa: E402

HEALTHY_ERROR_RATIO = 0.01


@dataclass
class Check:
    name: str
    status: str  # PASS | WARN | FAIL
    detail: str


@dataclass
class Report:
    checks: list[Check]
    red_rows: list[tuple[str, float, float, float | None]]  # service, req/s, error ratio, p95 ms
    trace: Trace | None

    @property
    def ok(self) -> bool:
        return all(c.status != "FAIL" for c in self.checks)


def check_prometheus(prom: PrometheusClient, ns: str, checks: list[Check]) -> list[tuple]:
    if not prom.ready():
        checks.append(Check("prometheus reachable", "FAIL", f"{prom.base_url} not ready; run `make forward`"))
        return []
    checks.append(Check("prometheus reachable", "PASS", prom.base_url))

    # kube-state-metrics: are all app pods ready?
    pods = prom.instant(f'kube_pod_info{{namespace="{ns}"}}')
    not_ready = prom.instant(f'kube_pod_status_ready{{namespace="{ns}", condition="true"}} == 0')
    if not pods:
        checks.append(Check("app pods (kube-state-metrics)", "FAIL", f"no pods in namespace {ns!r}"))
    elif not_ready:
        names = ", ".join(sorted(s.labels.get("pod", "?") for s in not_ready))
        checks.append(Check("app pods (kube-state-metrics)", "FAIL", f"not ready: {names}"))
    else:
        checks.append(Check("app pods (kube-state-metrics)", "PASS", f"{len(pods)} pods, all ready"))

    # cAdvisor: container CPU and memory, needed for OOM and stress faults.
    mem = prom.instant(f'sum by (pod) (container_memory_working_set_bytes{{namespace="{ns}", container!=""}})')
    checks.append(
        Check("container memory (cAdvisor)", "PASS" if mem else "FAIL",
              f"{len(mem)} pods reporting" if mem else "no container_memory_working_set_bytes series")
    )

    # Our recording rules and alerts are loaded.
    groups = prom.rule_groups()
    missing = {"incidentpilot.red", "incidentpilot.alerts"} - groups.keys()
    checks.append(
        Check("incidentpilot rules loaded", "FAIL" if missing else "PASS",
              f"missing groups: {sorted(missing)}; re-apply infra/observability/incidentpilot-monitoring.yaml"
              if missing else f"recording rules + {len(groups['incidentpilot.alerts'])} alerts")
    )

    # spanmetrics -> Prometheus: per-service request rate exists.
    requests = {s.labels["service_name"]: s.value
                for s in prom.instant("incidentpilot:service_requests:rate1m") if "service_name" in s.labels}
    if not requests:
        checks.append(Check(
            "error rate per service (spanmetrics)", "FAIL",
            "no data yet. Wait 2 minutes; if still empty: "
            "kubectl -n observability logs deploy/otel-collector",
        ))
        return []
    errors = {s.labels["service_name"]: s.value for s in prom.instant("incidentpilot:service_error_ratio:rate1m")}
    p95 = {s.labels["service_name"]: s.value for s in prom.instant("incidentpilot:service_latency_p95_ms:rate1m")}
    rows = [(svc, requests[svc], errors.get(svc, 0.0), p95.get(svc)) for svc in sorted(requests)]

    if "frontend" not in requests:
        checks.append(Check("error rate per service (spanmetrics)", "WARN",
                            f"frontend missing; services seen: {sorted(requests)}"))
    else:
        checks.append(Check("error rate per service (spanmetrics)", "PASS", f"{len(requests)} services"))

    noisy = [svc for svc, _, ratio, _ in rows if ratio > HEALTHY_ERROR_RATIO]
    checks.append(
        Check("healthy baseline (error ratio < 1%)", "WARN" if noisy else "PASS",
              f"errors on a supposedly healthy app: {noisy}" if noisy else "all services")
    )

    firing = prom.instant('ALERTS{alertstate="firing", source="incidentpilot"}')
    checks.append(
        Check("no incidentpilot alerts firing", "WARN" if firing else "PASS",
              ", ".join(sorted({f"{a.labels.get('alertname')}({a.labels.get('service_name') or a.labels.get('pod', '')})"
                                for a in firing})) if firing else "quiet")
    )
    return rows


def check_loki(loki: LokiClient, ns: str, checks: list[Check]) -> None:
    if not loki.ready():
        checks.append(Check("loki reachable", "FAIL", f"{loki.base_url} not ready; run `make forward`"))
        return
    checks.append(Check("loki reachable", "PASS", loki.base_url))

    lines = loki.query_range(f'{{namespace="{ns}"}}', TimeRange.last("5m"), limit=500)
    apps = sorted({line.labels.get("app", "?") for line in lines})
    if not lines:
        checks.append(Check("app logs in loki", "FAIL",
                            "no lines in 5m; check: kubectl -n observability logs deploy/alloy"))
    else:
        checks.append(Check("app logs in loki", "PASS", f"{len(lines)} recent lines from {len(apps)} apps"))

    events = loki.query_range('{job="kubernetes-events"}', TimeRange.last("1h"), limit=5)
    checks.append(
        Check("kubernetes events in loki", "PASS" if events else "WARN",
              f"latest: {events[0].line[:90]}" if events else
              "none in the last hour (normal on a quiet cluster; delete a pod to create some)")
    )


def check_jaeger(jaeger: JaegerClient, checks: list[Check]) -> Trace | None:
    if not jaeger.ready():
        checks.append(Check("jaeger reachable", "FAIL", f"{jaeger.base_url} not ready; run `make forward`"))
        return None
    checks.append(Check("jaeger reachable", "PASS", jaeger.base_url))

    services = jaeger.services()
    if "frontend" not in services:
        checks.append(Check("services sending traces", "FAIL",
                            f"frontend missing; seen: {services or 'none'}. Is ENABLE_TRACING set? (infra/app)"))
        return None
    checks.append(Check("services sending traces", "PASS", ", ".join(s for s in services if s != "jaeger")))

    traces = jaeger.find_traces("frontend", TimeRange.last("5m"), limit=30)
    if not traces:
        checks.append(Check("one end-to-end trace", "FAIL", "no frontend traces in the last 5 minutes"))
        return None
    # The trace touching the most services is the most informative to print.
    best = max(traces, key=lambda t: (len(t.services), len(t.spans)))
    checks.append(Check("one end-to-end trace", "PASS",
                        f"{best.trace_id[:16]}: {len(best.spans)} spans across {len(best.services)} services"))
    return best


def run(settings: Settings) -> Report:
    checks: list[Check] = []
    prom = PrometheusClient(settings.prometheus_url, settings.http_timeout_s)
    loki = LokiClient(settings.loki_url, settings.http_timeout_s)
    jaeger = JaegerClient(settings.jaeger_url, settings.http_timeout_s)
    rows: list[tuple] = []
    trace = None
    for name, fn in (
        ("prometheus", lambda: check_prometheus(prom, settings.app_namespace, checks)),
        ("loki", lambda: check_loki(loki, settings.app_namespace, checks)),
        ("jaeger", lambda: check_jaeger(jaeger, checks)),
    ):
        try:
            result = fn()
        except BackendError as exc:
            checks.append(Check(f"{name} query", "FAIL", str(exc)))
            continue
        if name == "prometheus":
            rows = result
        elif name == "jaeger":
            trace = result
    return Report(checks=checks, red_rows=rows, trace=trace)


def render(report: Report) -> str:
    colors = {"PASS": "\033[32m", "WARN": "\033[33m", "FAIL": "\033[31m"}
    out = ["", "Checks"]
    for c in report.checks:
        out.append(f"  {colors[c.status]}{c.status}\033[0m  {c.name:<40} {c.detail}")
    if report.red_rows:
        out += ["", "Per-service RED metrics (last 1m)",
                f"  {'service':<24}{'req/s':>8}{'errors':>9}{'p95 ms':>9}"]
        for svc, rps, ratio, p95 in report.red_rows:
            p95_text = f"{p95:.0f}" if p95 is not None and p95 == p95 else "-"
            out.append(f"  {svc:<24}{rps:>8.2f}{ratio:>9.1%}{p95_text:>9}")
    if report.trace:
        out += ["", f"Trace {report.trace.trace_id}"] + [f"  {line}" for line in report.trace.tree()]
    verdict = "Phase 1 exit criterion met." if report.ok else "Not there yet: fix the FAIL lines above."
    out += ["", verdict, ""]
    return "\n".join(out)


def main() -> int:
    report = run(load_settings())
    print(render(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())

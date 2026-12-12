"""Metrics, logs and traces tools. Each returns compact text for an LLM."""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict

from ..faults.schema import APP_SERVICES
from ..timeutil import TimeRange, parse_window
from .base import Backends, ago, num, service_of_pod

NO_SPANS = {"cartservice", "shippingservice", "adservice", "redis-cart"}
_DROP_LABELS = {"instance", "job", "endpoint", "prometheus", "service", "uid", "id", "metrics_path"}


def _check_service(service: str, allow_all: bool = False) -> None:
    if allow_all and service == "all":
        return
    if service not in APP_SERVICES:
        raise ValueError(f"unknown service {service!r}; one of {sorted(APP_SERVICES)}"
                         + (" or 'all'" if allow_all else ""))


# --- overview ---------------------------------------------------------------------

def service_overview(b: Backends, window: str = "5m") -> str:
    parse_window(window)
    ns = f'namespace="{b.namespace}"'
    prom = b.prometheus

    def by(query: str, label: str) -> dict[str, float]:
        return {s.labels.get(label, ""): s.value for s in prom.instant(query)}

    def by_service(query: str, how: str = "sum") -> dict[str, float]:
        out: dict[str, list[float]] = defaultdict(list)
        for s in prom.instant(query):
            out[service_of_pod(s.labels.get("pod", ""))].append(s.value)
        return {k: (sum(v) if how == "sum" else max(v)) for k, v in out.items()}

    req = by("incidentpilot:service_requests:rate1m", "service_name")
    err = by("incidentpilot:service_error_ratio:rate1m", "service_name")
    p95 = by("incidentpilot:service_latency_p95_ms:rate1m", "service_name")
    ready = by_service(f'kube_pod_status_ready{{{ns}, condition="true"}}')
    pods = by_service(f'kube_pod_info{{{ns}}}')
    desired = by(f"kube_deployment_spec_replicas{{{ns}}}", "deployment")
    restarts = by_service(f"increase(kube_pod_container_status_restarts_total{{{ns}}}[{window}])")
    throttle = by_service(
        f'sum by (pod) (rate(container_cpu_cfs_throttled_periods_total{{{ns}, container!=""}}[1m]))'
        f' / sum by (pod) (rate(container_cpu_cfs_periods_total{{{ns}, container!=""}}[1m]))', "max")
    mem = by_service(
        f'sum by (pod) (container_memory_working_set_bytes{{{ns}, container!=""}})'
        f' / sum by (pod) (kube_pod_container_resource_limits{{{ns}, resource="memory"}})', "max")

    lines = [
        f"Service overview (rates over last 1m, restarts over last {window}). '-' = no data.",
        f"{'service':<23}{'req/s':>7}{'err%':>7}{'p95ms':>8}{'ready/pods/want':>17}{'restarts':>9}"
        f"{'cpu-thr%':>9}{'mem/lim%':>9}",
    ]
    for svc in sorted(APP_SERVICES):
        has_spans = svc not in NO_SPANS
        err_pct = err.get(svc)
        lines.append(
            f"{svc:<23}"
            f"{num(req.get(svc)) if has_spans else 'nospan':>7}"
            f"{num(err_pct * 100 if err_pct is not None else None, '.1f') if has_spans else '':>7}"
            f"{num(p95.get(svc), '.0f') if has_spans else '':>8}"
            f"{num(ready.get(svc), '.0f') + '/' + num(pods.get(svc), '.0f') + '/' + num(desired.get(svc), '.0f'):>17}"
            f"{num(restarts.get(svc), '.0f'):>9}"
            f"{num((throttle.get(svc) or 0) * 100 if svc in throttle else None, '.0f'):>9}"
            f"{num((mem.get(svc) or 0) * 100 if svc in mem else None, '.0f'):>9}"
        )
    lines.append("nospan = service emits no traces (cart, shipping, ad, redis): judge it by its callers, "
                 "logs and pod state.")

    alerts = prom.instant('ALERTS{alertstate="firing", source="incidentpilot"}')
    if alerts:
        lines.append("Firing alerts:")
        for a in alerts:
            who = a.labels.get("service_name") or a.labels.get("pod") or ""
            lines.append(f"  {a.labels.get('alertname')} {who}")
    return "\n".join(lines)


# --- metrics ------------------------------------------------------------------------

def _label_text(labels: dict[str, str]) -> str:
    name = labels.get("__name__", "")
    rest = ", ".join(f'{k}="{v}"' for k, v in sorted(labels.items())
                     if k != "__name__" and k not in _DROP_LABELS)
    return f"{name}{{{rest}}}"


def query_metrics(b: Backends, promql: str, window: str = "", now: float | None = None, max_series: int = 25) -> str:
    if not promql.strip():
        raise ValueError("promql is empty")
    if not window:
        samples = sorted(b.prometheus.instant(promql), key=lambda s: -s.value if s.value == s.value else 0)
        if not samples:
            return "no series (the query matched nothing right now)"
        lines = [f"{len(samples)} series (instant value):"]
        lines += [f"{_label_text(s.labels)} = {num(s.value, '.4g')}" for s in samples[:max_series]]
        if len(samples) > max_series:
            lines.append(f"... {len(samples) - max_series} more series; aggregate with sum/topk")
        return "\n".join(lines)

    tr = TimeRange.last(window, now)
    step = max(15.0, (tr.end - tr.start) / 30)
    series = b.prometheus.range(promql, tr.start, tr.end, step)
    if not series:
        return f"no series over the last {window}"
    rows = []
    for s in series:
        values = [v for _, v in s.points if v == v]
        if not values:
            continue
        rows.append((values[-1], _label_text(s.labels), values))
    rows.sort(key=lambda r: -r[0])
    lines = [f"{len(rows)} series over last {window} (step {step:.0f}s): first -> last [min..max]"]
    for last, labels, values in rows[:max_series]:
        lines.append(f"{labels}: {num(values[0], '.4g')} -> {num(last, '.4g')} "
                     f"[{num(min(values), '.4g')}..{num(max(values), '.4g')}]")
    if len(rows) > max_series:
        lines.append(f"... {len(rows) - max_series} more series; aggregate with sum/topk")
    return "\n".join(lines)


# --- logs ------------------------------------------------------------------------------

_ERRORISH = "(?i)(error|warn|fail|exception|timeout|refused|unavailable|deadline|panic|fatal|oom|killed)"
_NORMALIZE = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d+(\.\d+)?"), "#"),
]


def _parse_line(line: str) -> tuple[str, str]:
    """(severity, message) from a JSON or plain log line."""
    try:
        obj = json.loads(line)
    except ValueError:
        return "", line.strip()
    if not isinstance(obj, dict):
        return "", line.strip()
    message = str(obj.get("message") or obj.get("msg") or obj.get("log") or line).strip()
    severity = str(obj.get("severity") or obj.get("level") or "").lower()
    error = obj.get("error") or obj.get("err")
    if error and str(error) not in message:
        message = f"{message} | error: {error}"
    return severity, message


def _normalize(message: str) -> str:
    for pattern, repl in _NORMALIZE:
        message = pattern.sub(repl, message)
    return message[:200]


def search_logs(b: Backends, service: str, pattern: str = "", window: str = "10m",
                errors_only: bool = False, now: float | None = None, max_lines: int = 500) -> str:
    _check_service(service, allow_all=True)
    tr = TimeRange.last(window, now)
    selector = (f'{{namespace="{b.namespace}", app=~".+"}}' if service == "all"
                else f'{{namespace="{b.namespace}", app="{service}"}}')
    query = selector
    if pattern:
        safe = re.escape(pattern.replace("`", ""))
        query += f" |~ `(?i){safe}`"
    if errors_only:
        query += f" |~ `{_ERRORISH}`"
    lines = b.loki.query_range(query, tr, limit=max_lines)
    if not lines:
        return f"no log lines for {service} in the last {window}" + (f" matching {pattern!r}" if pattern else "")

    groups: dict[tuple[str, str, str], list] = {}
    for entry in lines:
        severity, message = _parse_line(entry.line)
        key = (entry.labels.get("app", "?"), severity, _normalize(message))
        groups.setdefault(key, []).append((entry.timestamp_ns, message))
    end_s = tr.end
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), -max(t for t, _ in kv[1])))
    capped = " (newest 500 only)" if len(lines) >= max_lines else ""
    out = [f"{len(lines)} lines{capped} in {len(groups)} distinct messages, last {window}, "
           f"service={service}{', errors only' if errors_only else ''}:"]
    for (app, severity, _), items in ordered:
        newest_ts, example = max(items)
        oldest_ts = min(t for t, _ in items)
        sev = f"[{severity}] " if severity else ""
        out.append(f"{len(items)}x {app} {sev}{example[:240]}  "
                   f"(first {ago(end_s - oldest_ts / 1e9)}, last {ago(end_s - newest_ts / 1e9)})")
    return "\n".join(out)


# --- traces ----------------------------------------------------------------------------

def _stats(values: list[float]) -> str:
    if not values:
        return "-"
    return f"{statistics.mean(values):.0f}/{max(values):.0f}"


def get_traces(b: Backends, service: str, errors_only: bool = False, window: str = "10m",
               limit: int = 20, now: float | None = None) -> str:
    _check_service(service)
    if service in NO_SPANS:
        return (f"{service} emits no spans. Look at traces of its callers (e.g. frontend, checkoutservice): "
                f"their client spans to {service} show calls, errors and latency.")
    limit = max(1, min(int(limit), 50))
    traces = b.jaeger.find_traces(service, TimeRange.last(window, now), limit=limit, errors_only=errors_only)
    if not traces:
        return f"no {'error ' if errors_only else ''}traces through {service} in the last {window}"

    durations = sorted(t.duration_ms for t in traces)
    n_err = sum(t.has_error for t in traces)
    hops: dict[tuple[str, str, str], dict[str, list]] = defaultdict(lambda: {"client": [], "server": [], "err": []})
    dangling: dict[tuple[str, str], dict[str, list]] = defaultdict(lambda: {"client": [], "err": []})
    errors: dict[tuple[str, str, str], int] = defaultdict(int)

    for trace in traces:
        by_id = {s.span_id: s for s in trace.spans}
        children = defaultdict(list)
        for s in trace.spans:
            if s.parent_id in by_id:
                children[s.parent_id].append(s)
        for s in trace.spans:
            parent = by_id.get(s.parent_id) if s.parent_id else None
            if parent and parent.service != s.service:
                h = hops[(parent.service, s.service, s.operation)]
                h["client"].append(parent.duration_ms)
                h["server"].append(s.duration_ms)
                h["err"].append(s.error or parent.error)
            is_client = str(s.tags.get("span.kind", "")).lower() == "client"
            if is_client and not any(c.service != s.service for c in children[s.span_id]):
                d = dangling[(s.service, s.operation)]
                d["client"].append(s.duration_ms)
                d["err"].append(s.error)
            if s.error:
                desc = str(s.tags.get("otel.status_description") or s.tags.get("error.message")
                           or s.tags.get("rpc.grpc.status_code") or "")
                errors[(s.service, s.operation, desc[:160])] += 1

    out = [
        f"{len(traces)} traces through {service}, last {window}{' (errors only)' if errors_only else ''}: "
        f"{n_err} with errors; root duration p50 {durations[len(durations) // 2]:.0f} ms, "
        f"max {durations[-1]:.0f} ms",
        "Hops (caller -> callee operation): calls, errors, caller-side ms avg/max, callee-side ms avg/max.",
        "A big gap between caller-side and callee-side time means time lost between the two (network).",
    ]
    for (caller, callee, op), h in sorted(hops.items(), key=lambda kv: -statistics.mean(kv[1]["client"])):
        out.append(f"  {caller} -> {callee} {op}: {len(h['client'])} calls, {sum(h['err'])} err, "
                   f"caller {_stats(h['client'])}, callee {_stats(h['server'])}")
    if dangling:
        out.append("Client calls with no callee span (callee untraced or unreachable):")
        for (caller, op), d in sorted(dangling.items(), key=lambda kv: -statistics.mean(kv[1]["client"])):
            out.append(f"  {caller} -> ? {op}: {len(d['client'])} calls, {sum(d['err'])} err, "
                       f"caller {_stats(d['client'])}")
    if errors:
        out.append("Error spans (service operation: status):")
        for (svc, op, desc), count in sorted(errors.items(), key=lambda kv: -kv[1])[:8]:
            out.append(f"  {count}x {svc} {op}: {desc or '(no description)'}")
    return "\n".join(out)

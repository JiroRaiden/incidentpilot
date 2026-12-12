"""The read-only tools the agents call.

`build_tools(investigation)` returns plain Python functions whose names,
type hints and docstrings ADK turns into the function declarations the model
sees. The docstrings are prompt text: they say what each tool returns and when
to use it. Every call goes through Investigation.call (id, budget, redaction,
record).
"""

from __future__ import annotations

from typing import Callable

from .base import Backends, Investigation, ToolCall, redact
from .cluster import cluster_state, recent_changes
from .telemetry import get_traces as _get_traces
from .telemetry import query_metrics as _query_metrics
from .telemetry import search_logs as _search_logs
from .telemetry import service_overview

__all__ = ["Backends", "Investigation", "ToolCall", "build_tools", "prefilter_for", "redact", "tool_set"]

B1_TOOLS = ["get_service_overview", "query_metrics", "search_logs", "get_traces", "get_cluster_state",
            "list_recent_changes"]


def build_tools(inv: Investigation) -> list[Callable[..., str]]:
    """B1's tools: everything except the pre-filter (that's B2's contribution, see docs/design.md D14)."""
    tools = tool_set(inv)
    return [tools[name] for name in B1_TOOLS]


def prefilter_for(inv: Investigation):
    """Run the pre-filter once per investigation and reuse it."""
    from ..prefilter import run_prefilter

    if "prefilter" not in inv.cache:
        now = inv.now()
        started = inv.incident_started_at or now - 120
        inv.cache["prefilter"] = run_prefilter(inv.backends, started, now)
    return inv.cache["prefilter"]


def tool_set(inv: Investigation) -> dict[str, Callable[..., str]]:
    """Every tool, by name. Agents pick their subset."""
    b = inv.backends

    def get_service_overview(window: str = "5m") -> str:
        """Dashboard for every service: request rate, error %, p95 latency (last 1 minute), pods
        ready/total/desired, restarts, CPU throttling %, memory as % of limit, and firing alerts.
        Start here.

        Args:
          window: how far back to count restarts, e.g. "5m", "15m".
        """
        return inv.call("get_service_overview", {"window": window}, lambda: service_overview(b, window))

    def query_metrics(promql: str, window: str = "") -> str:
        """Run a Prometheus query. With no window: the current value of each series. With a window
        (e.g. "15m"): first, last, min and max of each series over that time.
        Useful series: incidentpilot:service_requests:rate1m, incidentpilot:service_error_ratio:rate1m,
        incidentpilot:service_latency_p95_ms:rate1m (label service_name);
        kube_pod_container_status_restarts_total, kube_pod_container_status_last_terminated_reason,
        container_memory_working_set_bytes, container_cpu_cfs_throttled_periods_total
        (labels namespace="boutique", pod).

        Args:
          promql: a PromQL expression.
          window: optional lookback like "15m"; empty for the current value.
        """
        return inv.call("query_metrics", {"promql": promql, "window": window},
                        lambda: _query_metrics(b, promql, window, now=inv.now()))

    def search_logs(service: str, pattern: str = "", window: str = "10m", errors_only: bool = False) -> str:
        """Search one service's logs (or "all" services). Repeated messages are grouped and counted,
        newest-first counts included, so you see which errors dominate and when they started.

        Args:
          service: a service name like "cartservice", or "all".
          pattern: optional case-insensitive text to match, e.g. "timeout" or "redis".
          window: lookback like "10m".
          errors_only: keep only lines that look like errors, warnings, timeouts or failures.
        """
        return inv.call("search_logs",
                        {"service": service, "pattern": pattern, "window": window, "errors_only": errors_only},
                        lambda: _search_logs(b, service, pattern, window, errors_only, now=inv.now()))

    def get_traces(service: str, errors_only: bool = False, window: str = "10m") -> str:
        """Summarize recent request traces through a service: each hop between services with call
        and error counts, caller-side vs callee-side latency, and the most common error messages.
        cartservice, shippingservice, adservice and redis-cart emit no spans; look at their callers.

        Args:
          service: a traced service, e.g. "frontend" or "checkoutservice".
          errors_only: only traces that contain an error.
          window: lookback like "10m".
        """
        return inv.call("get_traces", {"service": service, "errors_only": errors_only, "window": window},
                        lambda: _get_traces(b, service, errors_only, window, now=inv.now()))

    def get_cluster_state(namespace: str = "boutique") -> str:
        """Kubernetes state of the app: each deployment's desired/ready/updated/available replicas,
        each pod's phase, readiness, restarts, waiting reason, last termination reason (e.g.
        OOMKilled) and image, plus recent warning events.

        Args:
          namespace: must be "boutique".
        """
        return inv.call("get_cluster_state", {"namespace": namespace},
                        lambda: cluster_state(b, namespace, inv.now()))

    def list_recent_changes(window: str = "30m") -> str:
        """Rollouts and scaling in the app, newest first. For each rollout, exactly what changed in
        the pod template versus the previous revision: image, env vars, resources, probes, command.

        Args:
          window: lookback like "30m".
        """
        return inv.call("list_recent_changes", {"window": window}, lambda: recent_changes(b, window, inv.now()))

    def get_anomalies() -> str:
        """Pre-filter output: which metrics and log patterns changed most versus the normal baseline
        (robust z-scores of error rate, latency, traffic, restarts, readiness, OOM kills, CPU
        throttling, memory; new or surging log templates), and services ranked by anomaly score.
        Statistics only: a high score means unusual, not necessarily the root cause.
        """
        from ..prefilter import render

        return inv.call("get_anomalies", {}, lambda: render(prefilter_for(inv)))

    tools = [get_service_overview, query_metrics, search_logs, get_traces, get_cluster_state,
             list_recent_changes, get_anomalies]
    return {t.__name__: t for t in tools}

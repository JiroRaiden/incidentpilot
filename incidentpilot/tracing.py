"""OpenTelemetry for the agents themselves: one trace per incident.

  incident <fault> <system>                    root span (ours): answer, score, tokens
    invoke_agent orchestrator                  ADK
      generate_content orchestrator            ADK: model, input/output tokens
      execute_tool cluster_specialist          ADK
        invoke_agent cluster_specialist        ADK
          execute_tool get_cluster_state       ADK
            tool get_cluster_state             ours: call id, output size, truncated, injection flags

ADK already emits its spans through the global OpenTelemetry API, so setting a
provider here is enough to capture them. TRACE_EXPORTER picks the backend:
  otlp     Jaeger's OTLP port (make forward maps it to localhost:4317)   [default]
  gcp      Cloud Trace (needs the [gcp] extra)
  console  print spans
  none     off
Agent spans go straight to Jaeger, not through the app's OTel Collector, so
they don't feed the spanmetrics the agents themselves read.
"""

from __future__ import annotations

import atexit
import json
import os
import socket
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import trace

TRACER = "incidentpilot"
_configured = False


def _reachable(endpoint: str) -> bool:
    host, _, port = endpoint.rpartition(":")
    try:
        with socket.create_connection((host or "localhost", int(port)), timeout=0.5):
            return True
    except (OSError, ValueError):
        return False


def setup_tracing(service_name: str = "incidentpilot", mode: str | None = None) -> str:
    """Install a global tracer provider once. Returns the mode actually used."""
    global _configured
    if _configured:
        return "already"
    mode = mode or os.environ.get("TRACE_EXPORTER", "otlp")
    if mode == "none":
        return "none"
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    if mode == "otlp":
        endpoint = os.environ.get("OTLP_ENDPOINT", "localhost:4317")
        if not _reachable(endpoint):
            print(f"tracing off: nothing listening on {endpoint} (run `make forward`, or TRACE_EXPORTER=none)")
            return "none"
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
    elif mode == "gcp":
        from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

        exporter = CloudTraceSpanExporter()
    elif mode == "console":
        exporter = ConsoleSpanExporter()
    else:
        raise ValueError(f"TRACE_EXPORTER={mode!r}; use otlp, gcp, console or none")

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    atexit.register(provider.shutdown)  # flush on exit
    _configured = True
    return mode


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER)


@contextmanager
def incident_span(name: str, **attributes: Any) -> Iterator[trace.Span]:
    with tracer().start_as_current_span(name) as span:
        set_attributes(span, attributes)
        yield span


def record_result(span: trace.Span, attributes: dict[str, Any]) -> None:
    """Attach results computed after `span` closed (score, proposal) to the same trace.

    An ended span ignores new attributes ("Setting attribute on ended span"), so the outcome
    goes on a short child span, "incident result", in the same trace.
    """
    parent = trace.set_span_in_context(span)
    with tracer().start_as_current_span("incident result", context=parent) as child:
        set_attributes(child, attributes)


def set_attributes(span: trace.Span, attributes: dict[str, Any]) -> None:
    for key, value in attributes.items():
        if value is None:
            continue
        if not isinstance(value, (str, bool, int, float)):
            value = json.dumps(value, default=str)[:1000]
        span.set_attribute(f"incidentpilot.{key}", value)


def trace_id(span: trace.Span) -> str | None:
    ctx = span.get_span_context()
    return format(ctx.trace_id, "032x") if ctx and ctx.is_valid else None

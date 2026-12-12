from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..timeutil import TimeRange
from .base import BackendError, HTTPBackend


@dataclass(frozen=True)
class Span:
    span_id: str
    parent_id: str | None
    service: str
    operation: str
    start_us: int
    duration_us: int
    error: bool
    tags: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        return self.duration_us / 1000


@dataclass(frozen=True)
class Trace:
    trace_id: str
    spans: list[Span]

    @property
    def root(self) -> Span:
        ids = {s.span_id for s in self.spans}
        roots = [s for s in self.spans if s.parent_id is None or s.parent_id not in ids]
        return min(roots or self.spans, key=lambda s: s.start_us)

    @property
    def services(self) -> list[str]:
        return sorted({s.service for s in self.spans})

    @property
    def has_error(self) -> bool:
        return any(s.error for s in self.spans)

    @property
    def duration_ms(self) -> float:
        return self.root.duration_ms

    def tree(self) -> list[str]:
        """Indented call tree, one line per span, children ordered by start time."""
        children: dict[str | None, list[Span]] = {}
        for span in self.spans:
            children.setdefault(span.parent_id, []).append(span)
        for kids in children.values():
            kids.sort(key=lambda s: s.start_us)

        lines: list[str] = []

        def walk(span: Span, depth: int) -> None:
            mark = "  ERROR" if span.error else ""
            lines.append(f"{'  ' * depth}{span.service}: {span.operation}  {span.duration_ms:.1f} ms{mark}")
            for child in children.get(span.span_id, []):
                walk(child, depth + 1)

        walk(self.root, 0)
        return lines


# --- OTLP JSON (Jaeger API v3) -> Span / Trace -------------------------------------------
#
# Jaeger's v3 HTTP API returns {"result": TracesData}, the OpenTelemetry (OTLP) JSON format:
#   resourceSpans[] -> resource.attributes (service.name) + scopeSpans[] -> spans[]
# A search returns the spans of every matching trace mixed together, so they are grouped by
# traceId. The parser accepts the encodings OTLP JSON allows (hex or base64 ids, enum values as
# numbers or names) so a Jaeger upgrade can't silently break it again.

SPAN_KINDS = {1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}
STATUS_ERROR = 2


def _hex_id(raw: Any) -> str:
    """OTLP ids are bytes: hex in OTLP/JSON, base64 in plain protobuf JSON. Always return hex."""
    value = str(raw or "")
    if re.fullmatch(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}", value):
        return value.lower()
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return value
    return decoded.hex() if len(decoded) in (8, 16) else value


def _value(v: dict[str, Any]) -> Any:
    """An OTLP AnyValue, e.g. {"stringValue": "x"} or {"intValue": "200"}, as a Python value."""
    if "stringValue" in v:
        return v["stringValue"]
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    return json.dumps(v)  # arrays, maps, bytes: kept as text


def _attributes(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a["key"]: _value(a.get("value") or {}) for a in items or [] if "key" in a}


def _enum(raw: Any, names: dict[int, str], prefix: str) -> int:
    """Enum fields arrive as numbers (OTLP/JSON) or names like "SPAN_KIND_CLIENT"."""
    if isinstance(raw, int):
        return raw
    text = str(raw or "").upper()
    for number, name in names.items():
        if text in (str(number), f"{prefix}{name.upper()}"):
            return number
    return 0


def _span(raw: dict[str, Any], service: str) -> tuple[str, Span]:
    attrs = _attributes(raw.get("attributes"))
    status = raw.get("status") or {}
    code = _enum(status.get("code"), {1: "ok", 2: "error"}, "STATUS_CODE_")
    kind = SPAN_KINDS.get(_enum(raw.get("kind"), SPAN_KINDS, "SPAN_KIND_"), "")
    # The tools read these keys; keep their names from the Jaeger span model.
    tags = {**attrs, "span.kind": kind}
    if code == STATUS_ERROR:
        tags["otel.status_code"] = "ERROR"
    if status.get("message"):
        tags["otel.status_description"] = status["message"]
    start_ns, end_ns = int(raw.get("startTimeUnixNano") or 0), int(raw.get("endTimeUnixNano") or 0)
    parent = _hex_id(raw.get("parentSpanId")) or None
    span = Span(
        span_id=_hex_id(raw.get("spanId")),
        parent_id=parent,
        service=service,
        operation=raw.get("name", ""),
        start_us=start_ns // 1000,
        duration_us=max(0, end_ns - start_ns) // 1000,
        error=code == STATUS_ERROR or attrs.get("error") in (True, "true"),
        tags=tags,
    )
    return _hex_id(raw.get("traceId")), span


def parse_traces(result: dict[str, Any] | None) -> list[Trace]:
    """TracesData -> one Trace per traceId, in the order they first appear."""
    by_trace: dict[str, list[Span]] = {}
    for rs in (result or {}).get("resourceSpans") or []:
        service = _attributes((rs.get("resource") or {}).get("attributes")).get("service.name", "unknown")
        for ss in rs.get("scopeSpans") or []:
            for raw in ss.get("spans") or []:
                trace_id, span = _span(raw, str(service))
                by_trace.setdefault(trace_id, []).append(span)
    return [Trace(trace_id=tid, spans=spans) for tid, spans in by_trace.items() if spans]


def _rfc3339(unix_s: float) -> str:
    return datetime.fromtimestamp(unix_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class JaegerClient(HTTPBackend):
    """Jaeger query API v3 (/api/v3/*: stable, OTLP JSON over HTTP).

    Not the /api/* JSON the Jaeger UI used to call: that API was internal and undocumented,
    and Jaeger 2.23 no longer serves it (docs/failure-log.md, 2026-12-12).
    """

    name = "jaeger"
    ready_path = "/"

    def services(self) -> list[str]:
        return sorted(self._get_json("/api/v3/services").get("services") or [])

    def find_traces(
        self,
        service: str,
        time_range: TimeRange,
        limit: int = 20,
        errors_only: bool = False,
        min_duration_ms: float | None = None,
    ) -> list[Trace]:
        # v3 GET has no tag filter, so errors are filtered here; look at more traces to find them.
        depth = min(limit * 5, 500) if errors_only else limit
        params: dict[str, Any] = {
            "query.serviceName": service,
            "query.startTimeMin": _rfc3339(time_range.start),
            "query.startTimeMax": _rfc3339(time_range.end),
            "query.searchDepth": depth,
        }
        if min_duration_ms is not None:
            params["query.durationMin"] = f"{min_duration_ms / 1000:.3f}s"
        body = self._get_json("/api/v3/traces", params, none_on_404=True)  # 404 = nothing matched
        traces = parse_traces((body or {}).get("result"))
        if errors_only:
            traces = [t for t in traces if t.has_error]
        return traces[:limit]

    def get_trace(self, trace_id: str) -> Trace:
        body = self._get_json(f"/api/v3/traces/{trace_id}", none_on_404=True)
        traces = parse_traces((body or {}).get("result"))
        if not traces:
            raise BackendError(self.name, f"trace {trace_id} not found")
        return traces[0]

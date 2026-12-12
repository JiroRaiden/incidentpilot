from __future__ import annotations

import json
from dataclasses import dataclass, field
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


def _is_error(tags: dict[str, Any]) -> bool:
    # OTel span status arrives in Jaeger as tags: otel.status_code=ERROR, error=true
    return tags.get("error") in (True, "true") or str(tags.get("otel.status_code", "")).upper() == "ERROR"


def parse_trace(raw: dict[str, Any]) -> Trace:
    processes = raw.get("processes", {})
    spans = []
    for s in raw.get("spans", []):
        tags = {t["key"]: t.get("value") for t in s.get("tags", [])}
        parent = next(
            (r["spanID"] for r in s.get("references", []) if r.get("refType") == "CHILD_OF"), None
        )
        spans.append(
            Span(
                span_id=s["spanID"],
                parent_id=parent,
                service=processes.get(s.get("processID"), {}).get("serviceName", "unknown"),
                operation=s.get("operationName", ""),
                start_us=int(s.get("startTime", 0)),
                duration_us=int(s.get("duration", 0)),
                error=_is_error(tags),
                tags=tags,
            )
        )
    if not spans:
        raise BackendError("jaeger", f"trace {raw.get('traceID')} has no spans")
    return Trace(trace_id=raw.get("traceID", spans[0].span_id), spans=spans)


class JaegerClient(HTTPBackend):
    """Jaeger query API (the JSON API the Jaeger UI uses)."""

    name = "jaeger"
    ready_path = "/"

    def services(self) -> list[str]:
        return sorted(self._get_json("/api/services").get("data") or [])

    def find_traces(
        self,
        service: str,
        time_range: TimeRange,
        limit: int = 20,
        errors_only: bool = False,
        min_duration_ms: float | None = None,
    ) -> list[Trace]:
        params: dict[str, Any] = {
            "service": service,
            "start": time_range.start_us,
            "end": time_range.end_us,
            "limit": limit,
        }
        if errors_only:
            params["tags"] = json.dumps({"error": "true"})
        if min_duration_ms is not None:
            params["minDuration"] = f"{min_duration_ms}ms"
        body = self._get_json("/api/traces", params)
        return [parse_trace(raw) for raw in body.get("data") or [] if raw.get("spans")]

    def get_trace(self, trace_id: str) -> Trace:
        body = self._get_json(f"/api/traces/{trace_id}")
        data = body.get("data") or []
        if not data:
            raise BackendError(self.name, f"trace {trace_id} not found")
        return parse_trace(data[0])

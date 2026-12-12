from __future__ import annotations

from dataclasses import dataclass

from ..timeutil import TimeRange
from .base import BackendError, HTTPBackend


@dataclass(frozen=True)
class LogLine:
    timestamp_ns: int
    labels: dict[str, str]
    line: str


class LokiClient(HTTPBackend):
    name = "loki"
    ready_path = "/ready"

    def query_range(
        self, logql: str, time_range: TimeRange, limit: int = 100, newest_first: bool = True
    ) -> list[LogLine]:
        """Run a LogQL log query and return lines as one flat, time-sorted list.

        Loki groups results into streams (one per unique label set). Agents
        care about order in time, not about streams, so they are merged here.
        """
        body = self._get_json(
            "/loki/api/v1/query_range",
            {
                "query": logql,
                "start": time_range.start_ns,
                "end": time_range.end_ns,
                "limit": limit,
                "direction": "backward" if newest_first else "forward",
            },
        )
        if body.get("status") != "success":
            raise BackendError(self.name, str(body)[:300])
        data = body["data"]
        if data.get("resultType") != "streams":
            raise BackendError(self.name, f"expected a log query, got {data.get('resultType')!r} (metric query?)")

        lines: list[LogLine] = []
        for stream in data["result"]:
            labels = stream.get("stream", {})
            for value in stream.get("values", []):
                # [timestamp_ns, line] or [timestamp_ns, line, {structured metadata}]
                lines.append(LogLine(timestamp_ns=int(value[0]), labels=labels, line=value[1]))
        lines.sort(key=lambda entry: entry.timestamp_ns, reverse=newest_first)
        return lines[:limit]

    def label_values(self, label: str, time_range: TimeRange) -> list[str]:
        body = self._get_json(
            f"/loki/api/v1/label/{label}/values",
            {"start": time_range.start_ns, "end": time_range.end_ns},
        )
        return sorted(body.get("data") or [])

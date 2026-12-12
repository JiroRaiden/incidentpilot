from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .base import BackendError, HTTPBackend


@dataclass(frozen=True)
class Sample:
    """One series from an instant query: its labels and current value."""

    labels: dict[str, str]
    value: float
    timestamp: float


@dataclass(frozen=True)
class Series:
    """One series from a range query."""

    labels: dict[str, str]
    points: list[tuple[float, float]]  # (unix seconds, value)


class PrometheusClient(HTTPBackend):
    name = "prometheus"
    ready_path = "/-/ready"

    def _data(self, path: str, params: dict[str, Any]) -> Any:
        body = self._get_json(path, params)
        if body.get("status") != "success":
            raise BackendError(self.name, f"{body.get('errorType', 'error')}: {body.get('error', body)}")
        return body["data"]

    def instant(self, promql: str, at: float | None = None) -> list[Sample]:
        params: dict[str, Any] = {"query": promql}
        if at is not None:
            params["time"] = at
        data = self._data("/api/v1/query", params)
        kind = data.get("resultType")
        if kind == "scalar":
            ts, value = data["result"]
            return [Sample(labels={}, value=float(value), timestamp=float(ts))]
        if kind != "vector":
            raise BackendError(self.name, f"expected a vector result, got {kind!r}")
        return [
            Sample(labels=item["metric"], value=float(item["value"][1]), timestamp=float(item["value"][0]))
            for item in data["result"]
        ]

    def range(self, promql: str, start: float, end: float, step_s: float) -> list[Series]:
        data = self._data(
            "/api/v1/query_range", {"query": promql, "start": start, "end": end, "step": step_s}
        )
        return [
            Series(labels=item["metric"], points=[(float(t), float(v)) for t, v in item["values"]])
            for item in data["result"]
        ]

    def rule_groups(self) -> dict[str, list[str]]:
        """Loaded rule groups -> rule names (recording and alerting)."""
        data = self._data("/api/v1/rules", {})
        return {
            group["name"]: [rule.get("name") or rule.get("alert", "") for rule in group.get("rules", [])]
            for group in data.get("groups", [])
        }

"""Shared in-memory stand-ins for the backends and the LLM."""

from __future__ import annotations

from typing import AsyncGenerator

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types

from incidentpilot.backends.loki import LogLine
from incidentpilot.backends.prometheus import Sample, Series
from incidentpilot.tools import Backends

NOW = 1_800_000_000.0


def iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeProm:
    def __init__(self, answers: dict[str, list[tuple[dict, float]]] | None = None):
        self.answers = answers or {}
        self.queries: list[str] = []

    def instant(self, promql, at=None):
        self.queries.append(promql)
        for key, rows in self.answers.items():
            if key in promql:
                return [Sample(labels=labels, value=value, timestamp=NOW) for labels, value in rows]
        return []

    def range(self, promql, start, end, step_s):
        self.queries.append(promql)
        return [Series(labels={"__name__": "up", "pod": "frontend-abc12345-xyz12"},
                       points=[(start, 1.0), (end, 3.0)])]


class FakeLoki:
    def __init__(self, lines: list[LogLine] | None = None):
        self.lines = lines or []
        self.queries: list[str] = []

    def query_range(self, logql, time_range, limit=100, newest_first=True):
        self.queries.append(logql)
        return self.lines[:limit]


class FakeJaeger:
    def __init__(self, traces=None):
        self.traces = traces or []

    def find_traces(self, service, time_range, limit=20, errors_only=False, min_duration_ms=None):
        return self.traces


class FakeKube:
    namespace = "boutique"

    def __init__(self, pods=None, deployments=None, replicasets=None, events=None):
        self._pods, self._deployments = pods or [], deployments or []
        self._replicasets, self._events = replicasets or [], events or []

    def pods(self):
        return self._pods

    def deployments(self):
        return self._deployments

    def replicasets(self):
        return self._replicasets

    def events(self):
        return self._events


def backends(**kw) -> Backends:
    return Backends(prometheus=kw.get("prom", FakeProm()), loki=kw.get("loki", FakeLoki()),
                    jaeger=kw.get("jaeger", FakeJaeger()), kube=kw.get("kube", FakeKube()))


class ScriptedLlm(BaseLlm):
    """Replays a fixed list of model turns; records every request it gets."""

    script: list = []
    requests: list = []

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False
                                     ) -> AsyncGenerator[LlmResponse, None]:
        self.requests.append(llm_request)
        parts = self.script.pop(0) if self.script else [types.Part.from_text(text="(script exhausted)")]
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=1000, candidates_token_count=50, thoughts_token_count=20),
        )


def call(name: str, **args) -> list[types.Part]:
    return [types.Part.from_function_call(name=name, args=args)]

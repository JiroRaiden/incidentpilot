"""Stand-in models for the simulation: they follow a fixed investigation plan.

They are not smart; they exist so every real code path (ADK loop, tools, HTTP
clients, specialists, critic, proposer, store, report) runs end to end without
Gemini. Each role reads its own conversation to decide the next step, and cites
call ids and copies facts from the tool outputs it actually received, so the
evidence checks are exercised for real.
"""

from __future__ import annotations

import json
import re
from typing import AsyncGenerator

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types


def _text_of(request: LlmRequest) -> str:
    out = []
    for c in request.contents or []:
        for p in c.parts or []:
            if p.text:
                out.append(p.text)
            if p.function_response:
                resp = p.function_response.response or {}
                result = resp.get("result")
                out.append(result if isinstance(result, str) else json.dumps(resp, default=str))
    return "\n".join(out)


def _calls_made(request: LlmRequest) -> list[str]:
    return [p.function_call.name for c in request.contents or [] for p in c.parts or [] if p.function_call]


def _fact(text: str, call_id: str, *needles: str) -> str:
    """The first line of call_id's output that contains one of the needles."""
    block = text.split(f"[{call_id}]", 1)[1] if f"[{call_id}]" in text else ""
    for line in block.splitlines()[1:40]:
        clean = line.strip().replace("\\n", " ").strip('"')
        if any(n.lower() in clean.lower() for n in needles) and "UNTRUSTED" not in clean:
            return clean[:160]
    return "redis-cart unavailable"


def _ids(text: str, tool: str) -> list[str]:
    return re.findall(rf"\[(c\d+)\] {tool}\(", text)


def _call(name: str, **args) -> list[types.Part]:
    return [types.Part.from_function_call(name=name, args=args)]


class OracleLlm(BaseLlm):
    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False
                                     ) -> AsyncGenerator[LlmResponse, None]:
        system = str(llm_request.config.system_instruction or "")
        text = _text_of(llm_request)
        made = _calls_made(llm_request)
        if "You review an incident diagnosis" in system:
            parts = [types.Part.from_text(text=json.dumps({"verdict": "accept", "reasons": ["cited outputs show it"]}))]
        elif "You lead an incident investigation" in system:
            parts = self._orchestrator(text, made, system)
        elif "specialist in an incident investigation" in system:
            parts = self._specialist(text, made, llm_request)
        else:
            parts = self._single(text, made)
        yield LlmResponse(content=types.Content(role="model", parts=parts),
                          usage_metadata=types.GenerateContentResponseUsageMetadata(
                              prompt_token_count=len(system + text) // 4, candidates_token_count=60))

    def _single(self, text: str, made: list[str]) -> list[types.Part]:
        plan = [("get_service_overview", {}), ("list_recent_changes", {"window": "30m"}),
                ("search_logs", {"service": "cartservice", "errors_only": True})]
        for name, args in plan:
            if name not in made:
                return _call(name, **args)
        changes, logs = _ids(text, "list_recent_changes")[-1], _ids(text, "search_logs")[-1]
        return _call("submit_diagnosis", status="diagnosed", root_cause_service="redis-cart",
                     fault_type="dependency_unavailable", confidence=0.8, ranked_services=["redis-cart", "cartservice"],
                     evidence=[f"{changes}: {_fact(text, changes, 'redis-cart')}",
                               f"{logs}: {_fact(text, logs, 'redis')}"],
                     summary="redis-cart was scaled to 0; cartservice can't reach it; every page shows the cart.")

    def _orchestrator(self, text: str, made: list[str], system: str) -> list[types.Part]:
        first = "get_anomalies" if "Call get_anomalies first" in system else "get_service_overview"
        if first not in made:
            return _call(first)
        if "cluster_specialist" not in made:
            return _call("cluster_specialist", request="Hypothesis: a dependency of cartservice was removed. "
                                                       "Check recent changes and pod state in boutique.")
        if "logs_specialist" not in made:
            return _call("logs_specialist", request="Hypothesis: cartservice can't reach redis-cart. "
                                                    "Check cartservice error logs in the last 10m.")
        cited = re.findall(r"- (c\d+): ([^\n\"\\]+)", text)
        return _call("submit_diagnosis", status="diagnosed", root_cause_service="redis-cart",
                     fault_type="dependency_unavailable", confidence=0.85, ranked_services=["redis-cart", "cartservice"],
                     evidence=[f"{cid}: {fact.strip()}" for cid, fact in cited[:3]],
                     summary="redis-cart scaled to 0, cartservice can't reach it, so every page fails.")

    def _specialist(self, text: str, made: list[str], request: LlmRequest) -> list[types.Part]:
        tools = {d.name for t in request.config.tools or [] for d in t.function_declarations or []}
        if not made:
            if "list_recent_changes" in tools:
                return _call("list_recent_changes", window="30m")
            if "search_logs" in tools:
                return _call("search_logs", service="cartservice", errors_only=True)
            if "get_traces" in tools:
                return _call("get_traces", service="frontend", errors_only=True)
            return _call("get_service_overview")
        cid = re.findall(r"\[(c\d+)\]", text)[-1]
        return [types.Part.from_text(text=f"FINDINGS:\n- {cid}: {_fact(text, cid, 'redis')}\n"
                                          "VERDICT: supports\nELSEWHERE: none")]


class FakeGenai:
    """google.genai.Client stand-in for B0 and the proposer (single JSON answers)."""

    def __init__(self, *args, **kwargs):
        self.models = self

    def generate_content(self, model, contents, config=None):
        prompt = str(contents)
        if "You propose ONE remediation" in prompt:
            service = re.search(r"root_cause_service: (\S+)", prompt).group(1)
            answer = {"type": "scale_deployment", "target": service, "replicas": 1, "reason": "it was scaled down"}
        else:
            blamed = "redis-cart" if "redis" in prompt.lower() else "frontend"
            answer = {"status": "diagnosed", "root_cause_service": blamed, "fault_type": "dependency_unavailable",
                      "confidence": 0.6, "ranked_services": [blamed, "cartservice"],
                      "evidence": ["cartservice: Can't access cart storage"], "summary": "from the logs"}
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[
                types.Part.from_text(text=json.dumps(answer))]))],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=len(prompt) // 4, candidates_token_count=40))

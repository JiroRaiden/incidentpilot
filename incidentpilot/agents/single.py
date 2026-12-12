"""B1: one ReAct agent (Google ADK) with every read-only tool.

ADK runs the loop (model -> tool -> model ...). This module adds what ADK
doesn't know about: the evidence log, the submit tool that ends the run with a
validated answer, and hard budgets on tool calls, tokens and wall time.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.run_config import RunConfig
from google.adk.models import BaseLlm, Gemini
from google.adk.runners import InMemoryRunner
from google.adk.tools import ToolContext
from google.genai import types

from ..diagnosis import FAULT_TYPE_NAMES, STATUS_HELP, STATUSES, Diagnosis, parse_evidence, problems
from ..tools import Investigation, build_tools
from .common import ARCHITECTURE, CURRENT, FAULT_TYPE_GUIDE, UNTRUSTED, Incident, SystemResult

INSTRUCTION = f"""\
You are the on-call SRE. An alert fired; find the root cause using the tools, then submit it.

{ARCHITECTURE}

{FAULT_TYPE_GUIDE}

How to investigate:
1. Call get_service_overview first.
2. Separate symptom from cause. A service showing errors is often a victim: follow the call graph
   to what it depends on, and consider that the caller's own configuration may be wrong.
3. Call list_recent_changes early. A rollout shortly before the alert is a strong suspect; read
   exactly what changed.
4. Before deciding, confirm with a second, independent signal (e.g. logs AND traces, or cluster
   state AND metrics).
5. For slowness, compare caller-side and callee-side time in get_traces: a gap means the network,
   a slow callee means the service itself.
6. {CURRENT}
7. {UNTRUSTED}
8. Don't repeat a tool call you already made with the same arguments: reuse its result.
9. Aim for about 12 tool calls. Then call submit_diagnosis exactly once.
   - evidence: 2-5 items, each "<call id>: <specific fact copied from that output>",
     e.g. "c4: cartservice last terminated OOMKilled (exit 137)".
   - If something is wrong but the evidence doesn't single out one service, use status "unsure"
     and still rank candidates. If nothing is wrong right now, use status "healthy".
"""


def _submit_tool(inv: Investigation, max_attempts: int = 3):
    attempts = {"n": 0}

    def submit_diagnosis(
        status: str,
        root_cause_service: str,
        fault_type: str,
        confidence: float,
        ranked_services: list[str],
        evidence: list[str],
        summary: str,
        tool_context: ToolContext,
    ) -> dict[str, Any]:
        """Submit your final diagnosis. Call exactly once, after investigating.

        Args:
          status: "diagnosed" (one service is the root cause), "unsure" (something is wrong now
            but the evidence doesn't single out a cause) or "healthy" (nothing is wrong now).
          root_cause_service: the service that is the root cause; "" unless diagnosed.
          fault_type: one of the fault_type values from your instructions; "" unless diagnosed.
          confidence: 0.0 to 1.0.
          ranked_services: up to 3 most likely root-cause services, best first.
          evidence: items like "c4: <fact from that tool output>", citing tool call ids.
          summary: one or two sentences: the chain from cause to the alert.
        """
        attempts["n"] += 1
        try:
            diagnosis = Diagnosis(
                status=status if status in STATUSES else "unsure",
                root_cause_service=root_cause_service, fault_type=fault_type,
                confidence=max(0.0, min(1.0, float(confidence))),
                ranked_services=ranked_services, evidence=parse_evidence(evidence), summary=summary,
            )
        except (ValueError, TypeError) as exc:
            return {"accepted": False, "problems": [str(exc)]}
        issues = problems(diagnosis, {c.call_id for c in inv.calls})
        if status not in STATUSES:
            issues.insert(0, f"status must be {STATUS_HELP}")
        if issues and attempts["n"] < max_attempts:
            return {"accepted": False, "problems": issues,
                    "hint": f"fix and call submit_diagnosis again; fault_type values: {FAULT_TYPE_NAMES}"}
        tool_context.state["diagnosis"] = diagnosis.model_dump()
        tool_context.state["diagnosis_problems"] = issues
        tool_context.actions.skip_summarization = True  # end the run here
        return {"accepted": True}

    return submit_diagnosis


def default_model(name: str) -> Gemini:
    # Retry rate limits and transient server errors with backoff instead of
    # failing the run (free-tier quotas are small).
    return Gemini(model=name, retry_options=types.HttpRetryOptions(
        attempts=6, initial_delay=2.0, max_delay=60.0, http_status_codes=[408, 429, 500, 502, 503, 504]))


async def _run(agent: LlmAgent, incident: Incident, result: SystemResult, inv: Investigation,
               max_llm_calls: int, max_tokens: int) -> dict[str, Any]:
    runner = InMemoryRunner(agent=agent, app_name="incidentpilot")
    session = await runner.session_service.create_session(app_name="incidentpilot", user_id="eval")
    message = types.Content(role="user", parts=[types.Part.from_text(text=(
        f"Current time: {time.strftime('%H:%M:%S UTC', time.gmtime(inv.now()))}\n\n{incident.alert_text}"))])
    hard_tool_limit = inv.max_calls + 5
    async for event in runner.run_async(user_id="eval", session_id=session.id, new_message=message,
                                        run_config=RunConfig(max_llm_calls=max_llm_calls)):
        usage = event.usage_metadata
        if usage is not None and event.author == agent.name:
            result.llm_calls += 1
            result.input_tokens += usage.prompt_token_count or 0
            result.output_tokens += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
        n_calls = sum(1 for _ in event.get_function_calls())
        if n_calls and len(inv.calls) > hard_tool_limit:
            result.stop_reason = "budget_tool_calls"
            break
        if result.input_tokens + result.output_tokens > max_tokens:
            result.stop_reason = "budget_tokens"
            break
    final = await runner.session_service.get_session(app_name="incidentpilot", user_id="eval",
                                                     session_id=session.id)
    return dict(final.state) if final else {}


def run_single_agent(
    incident: Incident,
    inv: Investigation,
    model: str | BaseLlm,
    max_llm_calls: int = 40,
    max_tokens: int = 400_000,
    timeout_s: float = 300,
) -> SystemResult:
    model_name = model if isinstance(model, str) else model.model
    llm = default_model(model) if isinstance(model, str) else model
    result = SystemResult(system="b1", model=model_name, diagnosis=None)
    agent = LlmAgent(
        name="sre_" + uuid.uuid4().hex[:6],
        model=llm,
        instruction=INSTRUCTION,
        tools=[*build_tools(inv), _submit_tool(inv)],
    )
    start = time.perf_counter()
    state: dict[str, Any] = {}
    try:
        state = asyncio.run(asyncio.wait_for(
            _run(agent, incident, result, inv, max_llm_calls, max_tokens), timeout=timeout_s))
    except asyncio.TimeoutError:
        result.stop_reason = "timeout"
    except Exception as exc:  # LLM call limit, API errors after retries, ...
        name = exc.__class__.__name__
        result.stop_reason = "budget_llm_calls" if "LlmCallsLimit" in name else "error"
        result.error = f"{name}: {exc}"
    result.wall_s = time.perf_counter() - start
    result.tool_calls = list(inv.calls)
    result.extra = {"injection_flags": inv.cache.get("injection_flags", 0),
                    "repeated_calls": inv.cache.get("repeated_calls", 0)}

    if "diagnosis" in state:
        result.diagnosis = Diagnosis.model_validate(state["diagnosis"])
        result.problems = list(state.get("diagnosis_problems", []))
        result.stop_reason = "submitted"
    elif result.stop_reason == "submitted":
        result.stop_reason = "no_submission"
    return result

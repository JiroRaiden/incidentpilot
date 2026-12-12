"""Token accounting and budgets for agent hierarchies.

Specialists run inside AgentTool, so their model calls never appear in the
orchestrator's event stream. Model callbacks do fire for every agent, so
usage is counted there, per agent, and budgets are enforced there too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from google.adk.models import LlmResponse
from google.genai import types


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Meter:
    max_tokens: int = 600_000
    max_llm_calls_per_delegation: int = 6   # a specialist's loop for one question
    capped_agents: set[str] = field(default_factory=set)
    by_agent: dict[str, dict[str, int]] = field(default_factory=dict)
    _in_delegation: dict[str, int] = field(default_factory=dict)

    @property
    def input_tokens(self) -> int:
        return sum(a["input"] for a in self.by_agent.values())

    @property
    def output_tokens(self) -> int:
        return sum(a["output"] for a in self.by_agent.values())

    @property
    def llm_calls(self) -> int:
        return sum(a["llm_calls"] for a in self.by_agent.values())

    # --- ADK callbacks ---
    def before_agent(self, ctx: Any) -> None:
        self._in_delegation[ctx.agent_name] = 0
        return None

    def before_model(self, ctx: Any, request: Any) -> LlmResponse | None:
        if self.input_tokens + self.output_tokens > self.max_tokens:
            raise BudgetExceeded(f"token budget {self.max_tokens} exceeded")
        name = ctx.agent_name
        if name in self.capped_agents:
            self._in_delegation[name] = self._in_delegation.get(name, 0) + 1
            if self._in_delegation[name] > self.max_llm_calls_per_delegation:
                # Short-circuit: no model call; the specialist "answers" with this.
                return LlmResponse(content=types.Content(role="model", parts=[types.Part.from_text(
                    text="Step limit reached for this question.\nFINDINGS: see the tool calls made so far.\n"
                         "VERDICT: inconclusive\nELSEWHERE: none")]))
        return None

    def after_model(self, ctx: Any, response: LlmResponse) -> None:
        usage = response.usage_metadata
        entry = self.by_agent.setdefault(ctx.agent_name, {"llm_calls": 0, "input": 0, "output": 0})
        entry["llm_calls"] += 1
        if usage is not None:
            entry["input"] += usage.prompt_token_count or 0
            entry["output"] += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
        return None

    def callbacks(self) -> dict[str, Any]:
        return {"before_agent_callback": self.before_agent, "before_model_callback": self.before_model,
                "after_model_callback": self.after_model}

"""Phase 0: one Gemini tool-calling round trip, written out by hand.

The SDK can run tools for you ("automatic function calling"), but this script
turns that off on purpose. Every agent in IncidentPilot repeats this loop:

    1. send the conversation + tool declarations to the model
    2. if the model answers with function calls, run them in *your* code
    3. append the model's turn and the tool results to the conversation
    4. go to 1, until the model answers with plain text (or a turn budget runs out)

Owning step 2 is what later lets you cap tool output, log every call with an
id, and refuse anything that isn't a read-only tool.

The one tool here returns canned data, so this runs without a cluster.

Usage:  python scripts/gemini_smoke.py ["your question"]
Needs:  GEMINI_API_KEY in the environment or in .env
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

from google.genai import types

DEFAULT_QUESTION = (
    "Checkout requests are failing. Use the tool to check paymentservice and "
    "cartservice, then tell me which one looks unhealthy and why, in two sentences."
)

SYSTEM_INSTRUCTION = (
    "You are an SRE assistant. Use the tools to gather facts before answering. "
    "Only state facts that came from a tool result."
)


# --- the tool ---------------------------------------------------------------

_FAKE_PODS: dict[str, dict[str, Any]] = {
    "paymentservice": {
        "phase": "Running",
        "restarts_last_10m": 4,
        "last_termination_reason": "OOMKilled",
        "memory_limit": "128Mi",
    },
    "cartservice": {
        "phase": "Running",
        "restarts_last_10m": 0,
        "last_termination_reason": None,
        "memory_limit": "128Mi",
    },
}


def get_pod_status(service: str) -> dict[str, Any]:
    """Fake read-only tool: pod health for one service."""
    return _FAKE_PODS.get(service, {"error": f"unknown service {service!r}"})


# The declaration is what the model sees. Its description is effectively
# prompt text: say what the tool returns and when to use it.
GET_POD_STATUS = types.FunctionDeclaration(
    name="get_pod_status",
    description=(
        "Return phase, restart count over the last 10 minutes, last termination "
        "reason and memory limit for the pod of one Online Boutique service."
    ),
    parameters_json_schema={
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "description": "Service name, e.g. 'paymentservice'.",
            }
        },
        "required": ["service"],
    },
)

TOOLS: dict[str, Callable[..., dict[str, Any]]] = {"get_pod_status": get_pod_status}


# --- the loop ---------------------------------------------------------------

@dataclass
class RunResult:
    answer: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model_turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def run(client: Any, model: str, question: str, max_turns: int = 4) -> RunResult:
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        tools=[types.Tool(function_declarations=[GET_POD_STATUS])],
        # We run the tools ourselves (step 2 above).
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    contents: list[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=question)])
    ]
    result = RunResult(answer="")

    for _ in range(max_turns):
        response = client.models.generate_content(
            model=model, contents=contents, config=config
        )
        result.model_turns += 1
        usage = response.usage_metadata
        if usage is not None:
            result.input_tokens += usage.prompt_token_count or 0
            result.output_tokens += usage.candidates_token_count or 0

        calls = response.function_calls
        if not calls:
            result.answer = (response.text or "").strip()
            return result

        # Append the model's own turn unchanged. Gemini 3 models attach
        # "thought signatures" to function-call parts and reject the next
        # request if they are dropped, so never rebuild this turn yourself.
        contents.append(response.candidates[0].content)

        reply_parts = []
        for call in calls:
            args = dict(call.args or {})
            fn = TOOLS.get(call.name)
            output = fn(**args) if fn else {"error": f"no such tool {call.name!r}"}
            result.tool_calls.append({"name": call.name, "args": args, "output": output})
            reply_parts.append(
                types.Part.from_function_response(name=call.name, response={"result": output})
            )
        contents.append(types.Content(role="user", parts=reply_parts))

    raise RuntimeError(f"no final answer after {max_turns} model turns")


def main() -> int:
    from dotenv import load_dotenv
    from google import genai

    load_dotenv()
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        print("GEMINI_API_KEY is not set. Copy .env.example to .env and add your key.")
        return 2

    model = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
    question = " ".join(sys.argv[1:]) or DEFAULT_QUESTION
    client = genai.Client()  # reads GEMINI_API_KEY

    print(f"model: {model}\nquestion: {question}\n")
    result = run(client, model, question)
    for i, call in enumerate(result.tool_calls, 1):
        print(f"tool call {i}: {call['name']}({json.dumps(call['args'])})")
        print(f"  -> {json.dumps(call['output'])}")
    print(f"\nanswer: {result.answer}")
    print(
        f"\nmodel turns: {result.model_turns}  "
        f"tokens in/out: {result.input_tokens}/{result.output_tokens}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

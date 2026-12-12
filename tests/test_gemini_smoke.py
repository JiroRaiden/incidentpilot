"""The hand-written tool loop, driven by a fake client (no API key needed)."""

import importlib.util
import sys
from pathlib import Path

import pytest
from google.genai import types

spec = importlib.util.spec_from_file_location(
    "gemini_smoke", Path(__file__).resolve().parents[1] / "scripts" / "gemini_smoke.py"
)
smoke = importlib.util.module_from_spec(spec)
sys.modules["gemini_smoke"] = smoke  # dataclasses look the module up by name
spec.loader.exec_module(smoke)


def _response(parts, prompt_tokens=10, output_tokens=5):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts))],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens, candidates_token_count=output_tokens
        ),
    )


class FakeModels:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def generate_content(self, model, contents, config):
        self.requests.append(list(contents))
        return self.responses.pop(0)


class FakeClient:
    def __init__(self, responses):
        self.models = FakeModels(responses)


def test_loop_runs_tools_then_returns_answer():
    client = FakeClient([
        _response([
            types.Part.from_function_call(name="get_pod_status", args={"service": "paymentservice"}),
            types.Part.from_function_call(name="get_pod_status", args={"service": "cartservice"}),
        ]),
        _response([types.Part.from_text(text="paymentservice is OOMKilled.")]),
    ])
    result = smoke.run(client, "fake-model", "what is broken?")

    assert result.answer == "paymentservice is OOMKilled."
    assert [c["args"]["service"] for c in result.tool_calls] == ["paymentservice", "cartservice"]
    assert result.tool_calls[0]["output"]["last_termination_reason"] == "OOMKilled"
    assert (result.model_turns, result.input_tokens, result.output_tokens) == (2, 20, 10)

    # Second request = question + the model's own call turn (unchanged) + our results.
    second = client.models.requests[1]
    assert [c.role for c in second] == ["user", "model", "user"]
    assert second[1].parts[0].function_call.name == "get_pod_status"
    responses = [p.function_response for p in second[2].parts]
    assert responses[0].response["result"]["restarts_last_10m"] == 4


def test_unknown_tool_returns_error_instead_of_crashing():
    client = FakeClient([
        _response([types.Part.from_function_call(name="delete_namespace", args={})]),
        _response([types.Part.from_text(text="cannot")]),
    ])
    result = smoke.run(client, "fake-model", "q")
    assert "no such tool" in result.tool_calls[0]["output"]["error"]


def test_turn_budget_is_enforced():
    looping = [_response([types.Part.from_function_call(name="get_pod_status", args={"service": "x"})])] * 3
    with pytest.raises(RuntimeError, match="no final answer"):
        smoke.run(FakeClient(looping), "fake-model", "q", max_turns=3)

"""B1 (ADK single agent) and B0 (plain Gemini) with a scripted model: no API key needed."""

import json

from google.genai import types

from incidentpilot.agents import Incident, run_plain_gemini, run_single_agent
from incidentpilot.backends.loki import LogLine
from incidentpilot.tools import Investigation

from .fakes import NOW, FakeKube, FakeLoki, ScriptedLlm, backends, call, iso

INCIDENT = Incident(alert_text="ALERT ServiceHighErrorRate service_name=frontend", started_at=NOW - 120)


def pod(name, restarts=0, reason=None):
    status = {"name": "server", "ready": reason is None, "restartCount": restarts, "image": "x/payment:v1",
              "state": {"running": {}}}
    if reason:
        status["lastState"] = {"terminated": {"reason": reason, "exitCode": 137, "finishedAt": iso(NOW - 30)}}
    return {"metadata": {"name": name, "creationTimestamp": iso(NOW - 600)},
            "status": {"phase": "Running", "containerStatuses": [status]}}


def make_inv():
    kube = FakeKube(pods=[pod("paymentservice-5d8f9c7b6d-x2x9z", restarts=4, reason="OOMKilled")])
    return Investigation(backends=backends(kube=kube), now=lambda: NOW)


def test_b1_investigates_then_submits_a_valid_diagnosis():
    llm = ScriptedLlm(model="scripted", script=[
        call("get_cluster_state", namespace="boutique"),
        call("submit_diagnosis", status="diagnosed", root_cause_service="paymentservice",
             fault_type="memory_exhaustion", confidence=0.8, ranked_services=["paymentservice", "checkoutservice"],
             evidence=["c1: paymentservice last terminated OOMKilled (exit 137)"], summary="OOM"),
    ], requests=[])
    inv = make_inv()
    result = run_single_agent(INCIDENT, inv, llm)

    assert result.stop_reason == "submitted", result.error
    assert result.diagnosis.root_cause_service == "paymentservice"
    assert result.diagnosis.evidence[0].call_id == "c1"
    assert result.problems == []
    assert [c.tool for c in result.tool_calls] == ["get_cluster_state"]
    assert "OOMKilled" in result.tool_calls[0].output
    assert (result.llm_calls, result.input_tokens, result.output_tokens) == (2, 2000, 140)

    # The model saw our instruction, the alert, and all 7 tools.
    first = llm.requests[0]
    declared = {d.name for t in first.config.tools for d in t.function_declarations}
    assert declared == {"get_service_overview", "query_metrics", "search_logs", "get_traces",
                        "get_cluster_state", "list_recent_changes", "submit_diagnosis"}
    assert "Separate symptom from cause" in str(first.config.system_instruction)
    assert "ServiceHighErrorRate" in str(first.contents)


def test_b1_rejected_submission_gets_problems_back_and_can_fix_it():
    llm = ScriptedLlm(model="scripted", script=[
        call("submit_diagnosis", status="diagnosed", root_cause_service="payments", fault_type="oom",
             confidence=0.9, ranked_services=[], evidence=["c9: made up"], summary=""),
        call("get_cluster_state", namespace="boutique"),
        call("submit_diagnosis", status="diagnosed", root_cause_service="paymentservice",
             fault_type="memory_exhaustion", confidence=0.7, ranked_services=[],
             evidence=["c1: OOMKilled"], summary=""),
    ], requests=[])
    result = run_single_agent(INCIDENT, make_inv(), llm)
    assert result.stop_reason == "submitted"
    assert result.diagnosis.root_cause_service == "paymentservice"
    # the first rejection was sent back to the model as the tool response
    rejection = str(llm.requests[1].contents[-1])
    assert "root_cause_service must be one of" in rejection and "don't exist" in rejection


def test_b1_without_submission_is_recorded_not_crashed():
    llm = ScriptedLlm(model="scripted", script=[[types.Part.from_text(text="I think it's payment.")]],
                      requests=[])
    result = run_single_agent(INCIDENT, make_inv(), llm)
    assert result.diagnosis is None and result.stop_reason == "no_submission"


def test_b1_tool_budget_tells_the_model_to_stop():
    # Different arguments each time: identical calls are reused, not counted (tools/base.py).
    script = [call("query_metrics", promql=f'up{{job="j{i}"}}') for i in range(4)]
    script.append(call("submit_diagnosis", status="unsure", root_cause_service="", fault_type="",
                       confidence=0.2, ranked_services=["paymentservice"], evidence=["c1: OOMKilled"],
                       summary="ran out"))
    inv = make_inv()
    inv.max_calls = 2
    result = run_single_agent(INCIDENT, inv, ScriptedLlm(model="s", script=script, requests=[]))
    assert len(result.tool_calls) == 2
    assert result.diagnosis.status == "unsure"


class FakeGenai:
    def __init__(self, payload):
        self.payload, self.prompts = payload, []
        self.models = self

    def generate_content(self, model, contents, config):
        self.prompts.append(contents)
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[
                types.Part.from_text(text=json.dumps(self.payload))]))],
            usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=9000,
                                                                      candidates_token_count=200))


def test_b0_pastes_logs_and_parses_json():
    loki = FakeLoki([
        LogLine(int((NOW - 5) * 1e9), {"app": "cartservice"}, "Can't access cart storage: redis timeout"),
        LogLine(int((NOW - 4) * 1e9), {"app": "boutique"}, "NetworkChaos ip-redis-cart-hang-0 applied"),
    ])
    client = FakeGenai({"status": "diagnosed", "root_cause_service": "redis-cart",
                        "fault_type": "dependency_hang", "confidence": 0.6, "ranked_services": ["redis-cart"],
                        "evidence": ["cart storage timeout"], "summary": "redis hangs"})
    result = run_plain_gemini(INCIDENT, loki, "fake-model", client=client, now=NOW)
    assert result.diagnosis.root_cause_service == "redis-cart" and result.problems == []
    prompt = client.prompts[0]
    assert "Can't access cart storage" in prompt and "ServiceHighErrorRate" in prompt
    assert "ip-redis-cart-hang" not in prompt  # answer key never reaches the model
    assert (result.input_tokens, result.output_tokens) == (9000, 200)


def test_b0_api_failure_is_recorded():
    class Broken:
        models = None

        def __init__(self):
            self.models = self

        def generate_content(self, **kw):
            raise RuntimeError("quota exceeded")

    result = run_plain_gemini(INCIDENT, FakeLoki(), "m", client=Broken(), now=NOW)
    assert result.stop_reason == "error" and "quota" in result.error


def test_healthy_is_a_valid_answer_but_names_no_cause():
    from incidentpilot.diagnosis import Diagnosis, problems

    assert problems(Diagnosis(status="healthy", summary="all ready, 0% errors"), set()) == []
    wrong = problems(Diagnosis(status="healthy", root_cause_service="frontend", fault_type="misconfiguration"),
                     set())
    assert wrong and "leave root_cause_service" in wrong[0]



def test_b1_can_report_a_healthy_cluster():
    script = [call("get_service_overview", window="5m"),
              call("submit_diagnosis", status="healthy", root_cause_service="", fault_type="", confidence=0.9,
                   ranked_services=[], evidence=["c1: every service 0.0% errors"], summary="nothing is wrong")]
    result = run_single_agent(INCIDENT, make_inv(), ScriptedLlm(model="s", script=script, requests=[]))
    assert result.diagnosis.status == "healthy" and result.problems == []

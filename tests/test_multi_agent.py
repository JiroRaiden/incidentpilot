"""B2 with one scripted model per role: delegation, shared evidence, critic rules, budgets."""

from google.genai import types

from incidentpilot.agents import Incident, run_multi_agent, run_prefilter_only
from incidentpilot.backends.prometheus import Series
from incidentpilot.tools import Investigation

from .fakes import NOW, FakeKube, FakeProm, ScriptedLlm, backends, call, iso
from .test_agents import pod

INCIDENT = Incident(alert_text="ALERT BoutiquePodRestarting pod=paymentservice-5d8f9c7b6d-x2x9z", started_at=NOW - 120)
FINDINGS = ("FINDINGS:\n- c2: paymentservice last terminated OOMKilled (exit 137)\n"
            "VERDICT: supports\nELSEWHERE: none")


def text(t):
    return [types.Part.from_text(text=t)]


def submit(service="paymentservice", evidence=("c2: paymentservice last terminated OOMKilled (exit 137)",),
           status="diagnosed"):
    return call("submit_diagnosis", status=status, root_cause_service=service, fault_type="memory_exhaustion",
                confidence=0.8, ranked_services=[service, "checkoutservice"], evidence=list(evidence), summary="oom")


def run(scripts, **kw):
    llms = {role: ScriptedLlm(model=role, script=list(s), requests=[]) for role, s in scripts.items()}
    inv = Investigation(backends=backends(kube=FakeKube(pods=[pod("paymentservice-5d8f9c7b6d-x2x9z", 4, "OOMKilled")])),
                        now=lambda: NOW)
    result = run_multi_agent(INCIDENT, inv, lambda role: llms.setdefault(role, ScriptedLlm(model=role, script=[],
                                                                                          requests=[])),
                             "fake", **kw)
    return result, llms


def test_b2_delegates_and_critic_accepts():
    result, llms = run({
        "orchestrator": [call("get_anomalies"),
                         call("cluster_specialist", request="Hypothesis: paymentservice OOM. Check pod state."),
                         submit()],
        "cluster_specialist": [call("get_cluster_state", namespace="boutique"), text(FINDINGS)],
        "critic": [text('{"verdict": "accept", "reasons": ["OOMKilled is shown in c2"]}')],
    })
    assert result.stop_reason == "submitted", result.error
    assert result.diagnosis.status == "diagnosed" and result.diagnosis.root_cause_service == "paymentservice"
    assert [c.tool for c in result.tool_calls] == ["get_anomalies", "get_cluster_state"]  # one shared log
    [delegation] = result.extra["delegations"]
    assert delegation["specialist"] == "cluster_specialist" and "VERDICT: supports" in delegation["report"]
    assert result.extra["critic"][0]["verdict"] == "accept"
    assert set(result.extra["usage_by_agent"]) == {"orchestrator", "cluster_specialist", "critic"}
    assert result.input_tokens == 1000 * result.llm_calls

    # the critic saw the cited tool output itself, not just the claim
    critic_prompt = str(llms["critic"].requests[0].contents)
    assert "last terminated OOMKilled (exit 137)" in critic_prompt and "CITED TOOL OUTPUTS" in critic_prompt
    # the specialist only had its own tools
    spec_tools = {d.name for t in llms["cluster_specialist"].requests[0].config.tools for d in t.function_declarations}
    assert spec_tools == {"get_cluster_state", "list_recent_changes"}


def test_two_critic_rejections_force_unsure_but_keep_ranking():
    reject = text('{"verdict": "reject", "reasons": ["only symptoms"], "missing_check": "check memory trend"}')
    result, llms = run({
        "orchestrator": [call("get_anomalies"), call("cluster_specialist", request="pods?"), submit(),
                         call("logs_specialist", request="payment errors?"), submit()],
        "cluster_specialist": [call("get_cluster_state", namespace="boutique"), text(FINDINGS)],
        "logs_specialist": [call("search_logs", service="paymentservice"), text("FINDINGS:\n- c3: no lines\nVERDICT: inconclusive")],
        "critic": [reject, reject],
    })
    assert result.diagnosis.status == "unsure"
    assert result.diagnosis.ranking[0] == "paymentservice"
    assert [h["verdict"] for h in result.extra["critic"]] == ["reject", "reject"]
    # after the first rejection the orchestrator was told to do one more round
    assert "one more round" in str(llms["orchestrator"].requests[3].contents)


def test_unsupported_evidence_is_rejected_by_code_without_a_critic_call():
    result, llms = run({
        "orchestrator": [call("get_anomalies"), call("cluster_specialist", request="pods?"),
                         submit(evidence=["c2: redis latency 900ms on cartservice"]),
                         submit(status="unsure")],
        "cluster_specialist": [call("get_cluster_state", namespace="boutique"), text(FINDINGS)],
    })
    assert result.extra["critic"][0]["reasons"][0].startswith("code check")
    assert "critic" not in result.extra["usage_by_agent"]   # no model call spent
    assert result.diagnosis.status == "unsure"


def test_ablations_change_the_wiring():
    result, llms = run({"orchestrator": [call("get_service_overview"), call("cluster_specialist", request="pods?"),
                                         submit()],
                        "cluster_specialist": [call("get_cluster_state", namespace="boutique"), text(FINDINGS)]},
                       critic=False, prefilter=False)
    assert result.system == "b2-nocritic-noprefilter"
    assert result.diagnosis.status == "diagnosed" and result.extra["critic"] == []
    orch_tools = {d.name for t in llms["orchestrator"].requests[0].config.tools for d in t.function_declarations}
    assert "get_anomalies" not in orch_tools and "get_service_overview" in orch_tools
    assert "critic checks your answer" not in str(llms["orchestrator"].requests[0].config.system_instruction)


def test_specialist_step_cap_short_circuits_the_loop():
    looping = [call("get_cluster_state", namespace="boutique") for _ in range(10)]
    result, llms = run({"orchestrator": [call("get_anomalies"), call("cluster_specialist", request="pods?"),
                                         submit(status="unsure")],
                        "cluster_specialist": looping}, critic=False)
    assert len(llms["cluster_specialist"].requests) == 6      # 7th model call was never made
    assert "Step limit reached" in result.extra["delegations"][0]["report"]


def test_token_budget_stops_the_run():
    result, _ = run({"orchestrator": [call("get_anomalies"), call("get_anomalies"), call("get_anomalies")]},
                    max_tokens=1500)
    assert result.stop_reason == "budget_tokens" and result.diagnosis is None


class RangeProm(FakeProm):
    """Baseline flat, recent spike for one service and one signal."""

    def range(self, promql, start, end, step_s):
        recent = end - start <= 300
        if "service_error_ratio" in promql:
            pts = [(start, 0.6 if recent else 0.0), (end, 0.6 if recent else 0.0)]
            return [Series({"svc": "paymentservice"}, pts), Series({"svc": "frontend"}, [(start, 0.01), (end, 0.01)])]
        return []


def test_p0_names_the_top_anomaly_without_any_llm():
    inv = Investigation(backends=backends(prom=RangeProm()), now=lambda: NOW)
    result = run_prefilter_only(INCIDENT, inv)
    assert result.diagnosis.root_cause_service == "paymentservice"
    assert result.input_tokens == 0 and result.tool_calls[0].tool == "get_anomalies"
    assert "paymentservice error_ratio: 0.6 now vs 0 baseline" in result.tool_calls[0].output


def test_p0_says_healthy_when_only_info_logs_changed(monkeypatch):
    from incidentpilot.agents import prefilter_only
    from incidentpilot.prefilter import Prefilter
    from incidentpilot.prefilter.logs import LogAnomaly

    info = LogAnomaly("recommendationservice", "[Recv ListRecommendations] <*>", 3, 0.0, 4.0, errorish=False)
    monkeypatch.setattr(prefilter_only, "prefilter_for",
                        lambda inv: Prefilter(logs=[info], ranking=[("recommendationservice", 4.0)]))
    inv = Investigation(backends=backends(), now=lambda: NOW)
    d = run_prefilter_only(INCIDENT, inv).diagnosis
    assert d.status == "healthy" and d.root_cause_service == "" and "info-level" in d.summary

    error = LogAnomaly("cartservice", "Can't access cart storage <*>", 30, 0.0, 30.0, errorish=True)
    monkeypatch.setattr(prefilter_only, "prefilter_for",
                        lambda inv: Prefilter(logs=[info, error],
                                              ranking=[("recommendationservice", 4.0), ("cartservice", 9.0)]))
    d = run_prefilter_only(INCIDENT, Investigation(backends=backends(), now=lambda: NOW)).diagnosis
    assert d.status == "diagnosed" and d.root_cause_service == "cartservice"   # info-only service skipped

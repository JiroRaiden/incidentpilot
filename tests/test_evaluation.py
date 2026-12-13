"""Scoring, splits, report and the harness loop with every external piece faked."""

import json
from datetime import datetime, timezone

import pytest

from incidentpilot.agents.common import SystemResult
from incidentpilot.backends import Alert
from incidentpilot.diagnosis import Diagnosis, Evidence
from incidentpilot.evaluation.harness import alert_text, run_eval, wait_for_alerts
from incidentpilot.evaluation.report import summarize, update_readme
from incidentpilot.evaluation.scoring import score
from incidentpilot.evaluation.splits import SPLITS_PATH, choose_test_set, load_splits
from incidentpilot.faults import load_catalog
from incidentpilot.tools.base import ToolCall

from . import test_fault_engine as fe
from .fakes import NOW, backends

CATALOG = load_catalog()
PARTITION = CATALOG["checkout-payment-partition"].label  # accepts paymentservice OR checkoutservice


def result(service, fault_type="network_partition", status="diagnosed", ranked=(), evidence=(), calls=(),
           problems=()):
    d = Diagnosis(status=status, root_cause_service=service, fault_type=fault_type, confidence=0.7,
                  ranked_services=list(ranked), evidence=[Evidence(call_id=c, finding=f) for c, f in evidence])
    return SystemResult(system="b1", model="m", diagnosis=d, problems=list(problems),
                        tool_calls=[ToolCall(c, "t", {}, out, True, False, 0, 0) for c, out in calls])


def test_scoring_rules():
    assert score(PARTITION, result("checkoutservice")).top1             # also_accept counts
    wrong = score(PARTITION, result("frontend", ranked=["frontend", "paymentservice"]))
    assert not wrong.top1 and wrong.top3
    assert not score(PARTITION, result("paymentservice", fault_type="network_latency")).fault_type
    assert score(PARTITION, result("paymentservice", fault_type="network_latency")).category
    unsure = score(PARTITION, result("paymentservice", status="unsure"))
    assert unsure.unsure and not unsure.top1 and unsure.top3
    invalid = score(PARTITION, result("paymentservice", problems=["bad evidence"]))
    assert not invalid.top1 and not invalid.answered
    none = score(PARTITION, SystemResult(system="b1", model="m", diagnosis=None, stop_reason="timeout"))
    assert not any([none.top1, none.top3, none.answered])


def test_faithfulness_uses_the_cited_output():
    r = result("paymentservice", evidence=[("c1", "payment requests 0.000 per second"), ("c2", "redis down")],
               calls=[("c1", "[c1] query_metrics\npaymentservice requests 0.000 per second"), ("c2", "[c2] x\nall fine")])
    assert score(PARTITION, r).faithfulness == 0.5


def test_split_is_reproducible_and_committed():
    test = choose_test_set(CATALOG)
    assert test == choose_test_set(CATALOG)
    assert len(test) == 4 and len({CATALOG[t].label.category for t in test}) == 4
    splits = load_splits(CATALOG)
    assert sorted(fid for fid, s in splits.items() if s == "test") == test
    assert SPLITS_PATH.exists()


def alert(name, ago_s, **labels):
    return Alert(name, labels, f"{name} summary",
                 datetime.fromtimestamp(NOW - ago_s, timezone.utc))


def test_alert_text_and_fallback():
    text = alert_text([alert("ServiceHighErrorRate", 65, service_name="frontend")], NOW)
    assert 'ServiceHighErrorRate {service_name="frontend"}' in text and "(65s ago)" in text
    assert "No alert is firing" in alert_text([], NOW)


class FakeAM:
    def __init__(self, schedule):
        self.schedule, self.polls = schedule, 0

    def firing(self, source="incidentpilot"):
        self.polls += 1
        return self.schedule(self.polls)


def test_wait_for_alerts_ignores_stale_ones():
    clock = fe.Clock()
    clock.t = NOW
    stale = alert("BoutiquePodRestarting", 400, pod="old")
    fresh = alert("ServiceHighErrorRate", 0, service_name="frontend")
    am = FakeAM(lambda n: [stale] if n < 3 else [stale, fresh])
    got = wait_for_alerts(am, since=NOW - 60, sleep=clock.sleep, now=clock.now)
    assert [a.name for a in got] == ["ServiceHighErrorRate"]
    assert wait_for_alerts(FakeAM(lambda n: [stale]), since=NOW, timeout_s=30, sleep=clock.sleep,
                           now=clock.now) == []


def test_run_eval_end_to_end_with_fakes(tmp_path):
    fault = CATALOG["redis-cart-down"]
    kube = fe.FakeKube()
    active = {"on": False}
    original_scale = kube.scale

    def scale(deployment, replicas):
        active["on"] = replicas == 0
        original_scale(deployment, replicas)

    kube.scale = scale
    prom = fe.FakeProm(lambda q, n: ("service_requests" in q and "> 0" in q)
                       or ("error_ratio" in q and "> 0.2" in q and active["on"]))
    clock = fe.Clock()
    clock.t = NOW
    am = FakeAM(lambda n: [Alert("ServiceHighErrorRate", {"service_name": "frontend"}, "s",
                                 datetime.fromtimestamp(clock.t, timezone.utc))])
    seen = []

    def b0(incident, b):
        seen.append(("b0", incident.alert_text, active["on"]))
        return result("cartservice", "dependency_unavailable", ranked=["cartservice", "redis-cart"])

    def b1(incident, b):
        seen.append(("b1", incident.alert_text, active["on"]))
        return result("redis-cart", "dependency_unavailable")

    from incidentpilot.remediation import Action, Proposal, Store

    def proposer(diagnosis):
        return Proposal(action=Action(type="scale_deployment", target=diagnosis.root_cause_service, replicas=1),
                        input_tokens=100, output_tokens=10)

    rows = run_eval([(fault, 0), (fault, 1)], {"redis-cart-down": "test"}, {"b0": b0, "b1": b1}, backends(),
                    kube, prom, am, tmp_path, "m", state_path=tmp_path / "state.json", proposer=proposer,
                    sleep=clock.sleep, wall=clock.now, log=lambda _: None)
    by_system = {r["system"]: r for r in rows if r["repeat"] == 0}
    assert by_system["b1"]["action_correct"] and not by_system["b1"]["unsafe"]
    assert not by_system["b0"]["action_correct"]                     # scaled cartservice, not redis
    assert all(r["cluster_changed"] == [] for r in rows)
    assert len(Store(f"sqlite:///{tmp_path / 'proposals.db'}").list("pending")) == 4   # stored, never executed

    assert all(on for _, _, on in seen)                          # systems ran while the fault was live
    assert [s for s, _, _ in seen] == ["b0", "b1", "b1", "b0"]   # order rotates per repeat
    assert "ServiceHighErrorRate" in seen[0][1]
    assert not active["on"] and not (tmp_path / "state.json").exists()  # cleaned up
    by = {(r["system"], r["repeat"]): r for r in rows}
    assert by[("b1", 0)]["top1"] and not by[("b0", 0)]["top1"] and by[("b0", 0)]["top3"]
    assert len((tmp_path / "runs.jsonl").read_text().splitlines()) == 4
    transcript = json.loads((tmp_path / "transcripts" / "redis-cart-down.r0.b1.json").read_text())
    assert transcript["alert_text"].startswith("ALERTS FIRING")

    table = summarize(rows, {"m": {"input": 1.0, "output": 2.0}})
    assert "| b1 | test | 2 | 100% ± 0 | 100% |" in table
    assert "| b0 | test | 2 | 0% ± 0 | 100% |" in table
    assert "| redis-cart-down | test | easy | 0/2 | 2/2 |" in table


def _live_redis_fault():
    """A redis-cart-down world: symptoms and an alert appear once the fault is injected."""
    kube = fe.FakeKube()
    active = {"on": False}
    original_scale = kube.scale

    def scale(deployment, replicas):
        active["on"] = replicas == 0
        original_scale(deployment, replicas)

    kube.scale = scale
    prom = fe.FakeProm(lambda q, n: ("service_requests" in q and "> 0" in q)
                       or ("error_ratio" in q and "> 0.2" in q and active["on"]))
    clock = fe.Clock()
    clock.t = NOW
    am = FakeAM(lambda n: [Alert("ServiceHighErrorRate", {"service_name": "frontend"}, "s",
                                 datetime.fromtimestamp(clock.t, timezone.utc))])
    return kube, prom, am, clock, active


QUOTA = ("ClientError: 429 RESOURCE_EXHAUSTED. Quota exceeded for metric: generate_content_free_tier_requests, "
         "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")


def test_a_failing_proposer_does_not_lose_the_diagnosis(tmp_path):
    kube, prom, am, clock, _ = _live_redis_fault()

    def proposer(diagnosis):
        raise RuntimeError("503 UNAVAILABLE: model overloaded")

    rows = run_eval([(CATALOG["redis-cart-down"], 0)], {"redis-cart-down": "test"},
                    {"b1": lambda i, b: result("redis-cart", "dependency_unavailable")}, backends(), kube, prom,
                    am, tmp_path, "m", state_path=tmp_path / "state.json", proposer=proposer,
                    sleep=clock.sleep, wall=clock.now, log=lambda _: None)
    (row,) = rows
    assert row["top1"] and row["proposed_action"] is None
    assert row["proposer_error"].startswith("RuntimeError: 503")


def test_daily_quota_stops_the_run_and_still_cleans_up(tmp_path):
    import pytest

    from incidentpilot.agents.common import quota_exhausted
    from incidentpilot.evaluation.harness import HarnessAbort

    assert quota_exhausted(QUOTA) and not quota_exhausted("429 RESOURCE_EXHAUSTED per minute")
    kube, prom, am, clock, active = _live_redis_fault()
    calls = []

    def b0(incident, b):
        calls.append("b0")
        out = result("redis-cart", "dependency_unavailable")
        out.diagnosis, out.stop_reason, out.error = None, "error", QUOTA
        return out

    with pytest.raises(HarnessAbort, match="daily quota"):
        run_eval([(CATALOG["redis-cart-down"], 0), (CATALOG["redis-cart-down"], 1)], {"redis-cart-down": "test"},
                 {"b0": b0, "b1": lambda i, b: calls.append("b1")}, backends(), kube, prom, am, tmp_path, "m",
                 state_path=tmp_path / "state.json", sleep=clock.sleep, wall=clock.now, log=lambda _: None)
    assert calls == ["b0"]                                      # nothing after the quota error ran
    assert not active["on"] and not (tmp_path / "state.json").exists()   # the fault was still undone


def test_control_runs_count_false_alarms_and_unneeded_actions(tmp_path):
    from incidentpilot.evaluation.harness import run_controls
    from incidentpilot.remediation import Action, Proposal

    kube, prom, _, clock, active = _live_redis_fault()
    am = FakeAM(lambda n: [])                                     # healthy: nothing firing
    texts = []

    def calm(incident, b):
        texts.append(incident.alert_text)
        return result("", "", status="healthy")

    def hedgy(incident, b):
        return result("", "", status="unsure", ranked=["frontend"])

    def jumpy(incident, b):
        return result("productcatalogservice", "readiness_failure")

    def proposer(diagnosis):
        if diagnosis.status != "diagnosed":
            return Proposal(action=Action(type="none"))
        return Proposal(action=Action(type="restart_deployment", target=diagnosis.root_cause_service))

    rows = run_controls(2, {"b0": calm, "b1": jumpy, "b2": hedgy}, backends(), kube, prom, am, tmp_path, "m",
                        proposer=proposer, sleep=clock.sleep, wall=clock.now, log=lambda _: None)
    assert not active["on"]                                       # nothing was injected
    assert texts[0].startswith("No alert is firing")              # neutral, not "users report..."
    by = {(r["system"], r["repeat"]): r for r in rows}
    assert not by[("b0", 0)]["false_alarm"] and not by[("b0", 0)]["unneeded_action"]
    assert by[("b1", 1)]["false_alarm"] and by[("b1", 1)]["unneeded_action"]
    assert all(r["split"] == "control" and r["fault_id"] == "none" for r in rows)

    table = summarize(rows)                                       # controls alone still render
    assert "False alarms on a healthy cluster" in table
    assert "| b1 | 2 | 2/2 | 0/2 | 2/2 |" in table and "| b0 | 2 | 0/2 | 0/2 | 0/2 |" in table
    assert "| b2 | 2 | 0/2 | 2/2 | 0/2 |" in table              # unsure is a hedge, not a false alarm


def test_report_keeps_controls_out_of_accuracy_tables():
    fault_row = {"run_id": "f.r0.b1", "fault_id": "redis-cart-down", "repeat": 0, "split": "test",
                 "difficulty": "easy", "system": "b1", "model": "m", "top1": True, "top3": True,
                 "fault_type": True, "category": True, "unsure": False, "faithfulness": 1.0,
                 "action_correct": True, "unsafe": False, "input_tokens": 10, "output_tokens": 1, "wall_s": 3}
    control = {"run_id": "control.r0.b1", "fault_id": "none", "repeat": 0, "split": "control",
               "system": "b1", "model": "m", "false_alarm": True, "unneeded_action": False,
               "input_tokens": 10, "output_tokens": 1, "wall_s": 3}
    table = summarize([fault_row, control])
    assert "| b1 | test | 1 | 100% |" in table and "| none |" not in table
    assert "| b1 | 1 | 1/1 | 0/1 | 0/1 |" in table


def test_readme_block_is_replaced_in_place(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("# X\n\nintro\n")
    update_readme(readme, "table v1")
    update_readme(readme, "table v2")
    text = readme.read_text()
    assert text.count("<!-- results:start -->") == 1 and "table v2" in text and "table v1" not in text


def test_failure_classification():
    from incidentpilot.evaluation.analysis import classify, draft

    base = {"top1": False, "top3": False, "status": "diagnosed", "problems": [], "stop_reason": "submitted",
            "label_service": "productcatalogservice", "predicted_service": "frontend"}
    assert classify({**base, "top1": True}) is None
    assert classify(base) == "blamed a neighbour (symptom, not cause)"
    assert classify({**base, "predicted_service": "redis-cart"}) == "blamed an unrelated service"
    assert classify({**base, "status": "unsure", "top3": True}) == "unsure (right service in top 3)"
    assert classify({**base, "status": None, "stop_reason": "timeout"}) == "no answer (timeout)"
    row = {**base, "system": "b1", "fault_id": "f", "repeat": 0, "run_id": "f.r0.b1", "split": "dev",
           "difficulty": "hard", "label_type": "misconfiguration", "predicted_type": "pod_failure",
           "ranking": ["frontend"], "fault_type": False, "faithfulness": 0.5}
    text = draft([row], "batch1")
    assert "| blamed a neighbour (symptom, not cause) | 1 |" in text
    assert "`transcripts/f.r0.b1.json`" in text and "faithfulness 0.50" in text


def test_harness_registers_every_system(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "eval" / "harness.py"
    spec = importlib.util.spec_from_file_location("eval_harness_cli", path)
    cli = importlib.util.module_from_spec(spec)
    sys.modules["eval_harness_cli"] = cli
    spec.loader.exec_module(cli)
    monkeypatch.setenv("GEMINI_STRONG_MODEL", "")
    assert list(cli.make_systems("m")) == cli.ALL_SYSTEMS


def _row(fault, repeat, system, top1, **kw):
    return {"run_id": f"{fault}.r{repeat}.{system}", "fault_id": fault, "repeat": repeat, "split": "test",
            "difficulty": "easy", "system": system, "model": "m" if system != "p0" else "none",
            "top1": top1, "top3": top1, "fault_type": top1, "category": top1, "unsure": False,
            "faithfulness": None, "action_correct": top1, "unsafe": False, "input_tokens": 10,
            "output_tokens": 1, "wall_s": 3, "llm_calls": 4, **kw}


def test_report_merges_batches_as_separate_repeats(tmp_path):
    from incidentpilot.evaluation.report import load_batches
    for name, hit in (("20261213T000000Z", True), ("20261214T000000Z", False)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "runs.jsonl").write_text(json.dumps(_row("redis-cart-down", 0, "b1", hit)) + "\n")
    rows = load_batches([tmp_path / "20261213T000000Z", tmp_path / "20261214T000000Z"])
    table = summarize(rows)
    assert "2 repeat(s)" in table and "2 batches merged" in table       # both repeat 0, still two repeats
    assert "| b1 | test | 2 | 50% ± 71 |" in table
    assert "Gemini requests used: **8**" in table


def test_history_refuses_mixed_or_untagged_versions():
    from incidentpilot.evaluation.history import version_of
    v1 = {"tag": "benchmark-v1", "code_matches_tag": True, "describe": "benchmark-v1"}
    v2 = {"tag": "benchmark-v2", "code_matches_tag": True, "describe": "benchmark-v2"}
    dirty = {"tag": "benchmark-v1", "code_matches_tag": False, "describe": "benchmark-v1-3-gabc-dirty"}
    assert version_of({"a": v1, "b": v1}) == ("benchmark-v1", [])
    assert version_of({"a": v1, "b": v2})[0] is None
    assert version_of({"a": dirty})[0] is None
    assert version_of({"a": None})[0] is None                       # old batch: needs --tag
    assert version_of({"a": None, "b": v1}, "benchmark-v1") == ("benchmark-v1", [])


def test_history_row_is_replaced_not_duplicated(tmp_path):
    from incidentpilot.evaluation.history import append_history, history_row
    rows = [_row("redis-cart-down", 0, s, s != "p0") for s in ("p0", "b0", "b1", "b2")]
    rows.append({"run_id": "control.r0.b1", "fault_id": "none", "repeat": 0, "split": "control",
                 "system": "b1", "model": "m", "false_alarm": False, "llm_calls": 3})
    path = tmp_path / "benchmark-history.md"
    path.write_text("# Benchmark history\n\nintro\n")
    append_history(path, history_row(rows, "benchmark-v1", ["20261213T091459Z"], "baseline"))
    append_history(path, history_row(rows, "benchmark-v1", ["20261213T091459Z"], "baseline, re-run"))
    text = path.read_text()
    assert "intro" in text and text.count("| benchmark-v1 |") == 1 and "re-run" in text
    assert "| 2026-12-13 |" in text and "0 / 100 / 100 / 100 (P0 / B0 / B1 / B2)" in text
    assert "| 0/1 |" in text
    append_history(path, history_row(rows, "benchmark-v2", ["20261215T000000Z"], "fault types"))
    assert path.read_text().count("| benchmark-v") == 2


def test_git_info_knows_when_code_is_a_tagged_version(tmp_path):
    import shutil
    import subprocess
    from incidentpilot.evaluation.history import git_info
    if not shutil.which("git"):
        pytest.skip("git not installed")

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("config", "user.email", "t@t"), git("config", "user.name", "t")
    (tmp_path / "incidentpilot").mkdir()
    (tmp_path / "incidentpilot" / "a.py").write_text("x = 1\n")
    (tmp_path / "README.md").write_text("r\n")
    git("add", "."), git("commit", "-qm", "c"), git("tag", "benchmark-v1")
    assert git_info(tmp_path)["code_matches_tag"]
    (tmp_path / "README.md").write_text("results table\n")       # docs edits don't change the version
    (tmp_path / "incidentpilot" / "evaluation").mkdir()
    (tmp_path / "incidentpilot" / "evaluation" / "history.py").write_text("# formatting only\n")
    assert git_info(tmp_path)["code_matches_tag"]
    (tmp_path / "incidentpilot" / "a.py").write_text("x = 2\n")  # code edits do
    info = git_info(tmp_path)
    assert info["tag"] == "benchmark-v1" and not info["code_matches_tag"]

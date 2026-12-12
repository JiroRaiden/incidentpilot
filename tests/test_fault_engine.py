"""Inject / cleanup / symptoms / health, driven by in-memory fakes."""

import copy
import json
from pathlib import Path

import pytest
import yaml

from incidentpilot.backends.prometheus import Sample
from incidentpilot.faults import engine
from incidentpilot.faults.engine import FaultError, SymptomTimeout, cleanup, inject, reset, run_cycle
from incidentpilot.faults.health import HealthTimeout, violations, wait_healthy
from incidentpilot.faults.kube import KubectlError
from incidentpilot.faults.schema import load_catalog

ROOT = Path(__file__).resolve().parents[1]
CATALOG = load_catalog()
MANIFESTS = [d for d in yaml.safe_load_all((ROOT / "infra/app/upstream/kubernetes-manifests.yaml").read_text()) if d]


class FakeKube:
    """Just enough of Kubectl to observe what the engine does."""

    namespace = "boutique"

    def __init__(self, fail_on: str | None = None):
        self.deployments = {d["metadata"]["name"]: copy.deepcopy(d) for d in MANIFESTS if d["kind"] == "Deployment"}
        self.chaos: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.fail_on = fail_on

    def _call(self, *call):
        self.calls.append(call)
        if self.fail_on and call[0] == self.fail_on:
            raise KubectlError(f"{call[0]} failed (fake)")

    def get_json(self, kind, name):
        return copy.deepcopy(self.deployments[name])

    def deployment_states(self):
        return {n: (d["metadata"].get("generation", 0), d["spec"].get("replicas", 1))
                for n, d in self.deployments.items()}

    def names(self, kinds, selector=None):
        return [f"{m['kind'].lower()}/{name}" for name, m in self.chaos.items()]

    def apply(self, manifest):
        self._call("apply", manifest["kind"], manifest["metadata"]["name"])
        self.chaos[manifest["metadata"]["name"]] = manifest

    def delete(self, kind, name):
        self._call("delete", kind, name)
        self.chaos.pop(name, None)

    def patch_json(self, kind, name, ops):
        self._call("patch", name, ops)
        for op in ops:
            if op["path"] == "/spec/template" and op["op"] == "replace":
                self.deployments[name]["spec"]["template"] = op["value"]
            elif op["path"] == "/spec/replicas":
                self.deployments[name]["spec"]["replicas"] = op["value"]
            elif op["op"] != "test":
                self.deployments[name]["spec"]["template"]["metadata"].setdefault("annotations", {})["patched"] = "1"

    def set_env(self, deployment, container, env):
        self._call("set_env", deployment, env)
        self.deployments[deployment]["spec"]["template"]["spec"]["containers"][0]["env"].append(
            {"name": "INJECTED", "value": "1"})

    def set_image(self, deployment, container, image):
        self._call("set_image", deployment, image)

    def scale(self, deployment, replicas):
        self._call("scale", deployment, replicas)
        self.deployments[deployment]["spec"]["replicas"] = replicas

    def exec(self, deployment, container, command, timeout=30):
        self._call("exec", deployment, tuple(command))
        return ""

    def delete_pods(self, selector):
        self._call("delete_pods", selector)

    def rollout_status(self, deployment, timeout_s=300):
        self._call("rollout_status", deployment)

    def run(self, *args, input=None, **kwargs):
        self._call("run", *args[:2])
        if args[0] == "kustomize":
            return yaml.safe_dump_all(MANIFESTS[:3] + [{"kind": "Service", "metadata": {"name": "s"}}])
        if args[0] == "replace":
            self.replaced = [d["metadata"]["name"] for d in yaml.safe_load_all(input)]
        return ""


class FakeProm:
    def __init__(self, answer):
        self.answer = answer  # fn(query, poll_number) -> bool (series present?)
        self.polls = 0

    def instant(self, promql):
        hit = self.answer(promql, self.polls)
        return [Sample(labels={"pod": "p", "service_name": "s", "deployment": "d"}, value=1.0, timestamp=0)] if hit else []


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture
def state(tmp_path):
    return tmp_path / "active-fault.json"


# --- inject / cleanup ----------------------------------------------------------------

def test_set_env_fault_is_restored_exactly(state):
    kube = FakeKube()
    original = copy.deepcopy(kube.deployments["frontend"]["spec"]["template"])
    inject(CATALOG["frontend-bad-catalog-address"], kube, state, log=lambda _: None)

    saved = json.loads(state.read_text())
    assert saved["fault_id"] == "frontend-bad-catalog-address"
    assert saved["records"][0]["template"] == original           # snapshot taken before the change
    assert kube.deployments["frontend"]["spec"]["template"] != original

    cleanup(kube, state, log=lambda _: None)
    assert kube.deployments["frontend"]["spec"]["template"] == original
    assert ("rollout_status", "frontend") in kube.calls
    assert not state.exists()


def test_chaos_fault_cleanup_deletes_object_and_waits(state):
    kube = FakeKube()
    inject(CATALOG["paymentservice-network-delay"], kube, state, log=lambda _: None)
    assert list(kube.chaos) == ["ip-paymentservice-network-delay-0"]
    cleanup(kube, state, log=lambda _: None)
    assert kube.chaos == {}
    assert ("rollout_status", "paymentservice") in kube.calls


def test_scale_and_exec_undo(state):
    kube = FakeKube()
    inject(CATALOG["redis-cart-down"], kube, state, log=lambda _: None)
    assert kube.deployments["redis-cart"]["spec"]["replicas"] == 0
    cleanup(kube, state, log=lambda _: None)
    assert kube.deployments["redis-cart"]["spec"]["replicas"] == 1

    inject(CATALOG["redis-cart-hang"], kube, state, log=lambda _: None)
    assert ("exec", "redis-cart", ("redis-cli", "CLIENT", "PAUSE", "900000", "ALL")) in kube.calls
    cleanup(kube, state, log=lambda _: None)
    assert ("delete_pods", "app=redis-cart") in kube.calls


def test_refuses_second_fault_while_one_is_active(state):
    kube = FakeKube()
    inject(CATALOG["redis-cart-down"], kube, state, log=lambda _: None)
    with pytest.raises(FaultError, match="still active"):
        inject(CATALOG["adservice-bad-image"], kube, state, log=lambda _: None)


def test_failed_injection_rolls_back_and_clears_state(state):
    kube = FakeKube(fail_on="set_image")
    with pytest.raises(KubectlError):
        inject(CATALOG["adservice-bad-image"], kube, state, log=lambda _: None)
    assert not state.exists()
    assert ("rollout_status", "adservice") in kube.calls  # the snapshot was restored


def test_failed_cleanup_keeps_state_for_retry(state):
    kube = FakeKube()
    inject(CATALOG["paymentservice-network-delay"], kube, state, log=lambda _: None)
    kube.fail_on = "delete"
    with pytest.raises(FaultError, match="make reset"):
        cleanup(kube, state, log=lambda _: None)
    assert state.exists()


def test_reset_replaces_only_deployments(state):
    kube = FakeKube()
    state.write_text("{}")
    reset(kube, Path("infra/app"), state, log=lambda _: None)
    assert ("run", "delete", "podchaos,networkchaos,stresschaos") in kube.calls
    assert kube.replaced == [d["metadata"]["name"] for d in MANIFESTS[:3] if d["kind"] == "Deployment"]
    assert ("delete_pods", "app=redis-cart") in kube.calls
    assert not state.exists()


# --- symptoms and health ---------------------------------------------------------------

def test_symptoms_need_two_consecutive_polls():
    clock = Clock()
    seen = iter([True, False, True, True])  # a flap, then stable
    prom = FakeProm(lambda q, n: next(seen))
    elapsed = engine.wait_for_symptoms(CATALOG["redis-cart-down"], prom, sleep=clock.sleep, now=clock.now,
                                       log=lambda _: None)
    assert elapsed == 30


def test_symptoms_timeout_names_what_was_missing():
    clock = Clock()
    with pytest.raises(SymptomTimeout, match="frontend error ratio above 20%"):
        engine.wait_for_symptoms(CATALOG["redis-cart-down"], FakeProm(lambda q, n: False),
                                 sleep=clock.sleep, now=clock.now, log=lambda _: None)


def healthy_prom():
    return FakeProm(lambda q, n: q.startswith('incidentpilot:service_requests:rate1m{service_name="frontend"}'))


def test_health_reports_problems_by_name():
    bad = FakeProm(lambda q, n: "error_ratio" in q or "waiting_reason" in q)
    kube = FakeKube()
    kube.chaos["ip-x-0"] = {"kind": "NetworkChaos"}
    problems = violations(bad, kube)
    assert "container waiting: p ? (1)" in problems
    assert "error ratio above threshold: s (1)" in problems
    assert "no frontend traffic (is the loadgenerator running?)" in problems
    assert "chaos object still present: networkchaos/ip-x-0" in problems
    assert violations(healthy_prom(), FakeKube()) == []


def test_wait_healthy_needs_a_streak(monkeypatch):
    import incidentpilot.faults.health as health

    polls = iter([[], [], ["pod not ready: x"], [], [], []])  # 2 clean, a relapse, then 3 clean
    monkeypatch.setattr(health, "violations", lambda *a, **k: next(polls))
    clock = Clock()
    assert wait_healthy(None, None, sleep=clock.sleep, now=clock.now) == 50

    monkeypatch.setattr(health, "violations", lambda *a, **k: ["still broken"])
    with pytest.raises(HealthTimeout, match="still broken"):
        wait_healthy(None, None, sleep=clock.sleep, now=clock.now, timeout_s=30)


# --- the full cycle -----------------------------------------------------------------

def test_run_cycle_ok_and_logged(state, tmp_path):
    clock, kube = Clock(), FakeKube()
    injected = {"on": False}

    def answer(q, n):
        if "service_requests" in q and "frontend" in q and "> 0" in q:
            return True  # traffic
        if "error_ratio" in q and "> 0.2" in q:
            return injected["on"]  # the fault's symptom
        return False

    original_apply = kube.scale

    def scale(deployment, replicas):
        injected["on"] = replicas == 0
        original_apply(deployment, replicas)

    kube.scale = scale
    log = tmp_path / "runs.jsonl"
    result = run_cycle(CATALOG["redis-cart-down"], kube, FakeProm(answer), hold_s=5, state_path=state,
                       runs_log=log, sleep=clock.sleep, now=clock.now, log=lambda _: None)
    assert result.status == "ok", result.error
    assert result.symptoms_after_s == 10 and result.recovered_after_s == 20
    assert json.loads(log.read_text())["status"] == "ok"
    assert not state.exists()


def test_run_cycle_cleans_up_even_without_symptoms(state):
    clock, kube = Clock(), FakeKube()
    prom = healthy_prom()
    result = run_cycle(CATALOG["paymentservice-network-delay"], kube, prom, hold_s=0, state_path=state,
                       runs_log=None, sleep=clock.sleep, now=clock.now, log=lambda _: None)
    assert result.status == "no_symptoms"
    assert kube.chaos == {} and not state.exists()


def test_run_cycle_refuses_to_start_on_unhealthy_cluster(state):
    clock, kube = Clock(), FakeKube()
    result = run_cycle(CATALOG["redis-cart-down"], kube, FakeProm(lambda q, n: False), state_path=state,
                       runs_log=None, sleep=clock.sleep, now=clock.now, log=lambda _: None)
    assert result.status == "unhealthy_start"
    assert not any(c[0] == "scale" for c in kube.calls)  # nothing was injected

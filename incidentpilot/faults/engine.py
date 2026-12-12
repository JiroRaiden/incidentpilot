"""Inject a fault, wait for its symptoms, clean it up, confirm recovery.

This is steps 1, 2 and 5 of the plan's evaluation run. The Phase 3 harness
calls `inject` / `wait_for_symptoms` / `cleanup` / `wait_healthy` and runs
the agent in between; `run_cycle` does the same with a pause instead of an
agent, which is how you try each fault by hand.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import yaml

from ..backends import PrometheusClient
from . import actions
from .health import Thresholds, wait_healthy
from .kube import Kubectl, KubectlError
from .schema import Fault

ROOT = Path(__file__).resolve().parents[2]
RUN_DIR = ROOT / ".run"
STATE_PATH = RUN_DIR / "active-fault.json"
RUNS_LOG = RUN_DIR / "fault-runs.jsonl"
APP_DIR = ROOT / "infra" / "app"

Log = Callable[[str], None]


class FaultError(RuntimeError):
    pass


class SymptomTimeout(FaultError):
    pass


# --- active-fault state on disk ----------------------------------------------

@dataclass
class ActiveFault:
    fault_id: str
    injected_at: str
    records: list[dict] = field(default_factory=list)


def _save(state: ActiveFault, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2))
    tmp.replace(path)  # atomic: never a half-written state file


def load_active(path: Path = STATE_PATH) -> ActiveFault | None:
    if not path.exists():
        return None
    return ActiveFault(**json.loads(path.read_text()))


# --- inject / clean up -----------------------------------------------------------

def inject(fault: Fault, kube: Kubectl, state_path: Path = STATE_PATH, log: Log = print) -> ActiveFault:
    current = load_active(state_path)
    if current is not None:
        raise FaultError(f"fault {current.fault_id!r} is still active; run `make fault-clean` first")

    state = ActiveFault(fault.id, datetime.now(timezone.utc).isoformat())
    _save(state, state_path)
    try:
        for i, action in enumerate(fault.inject):
            state.records.append(actions.prepare(action, fault.id, i, kube))
            _save(state, state_path)          # how to undo it is on disk before the change
            actions.execute(action, fault.id, i, kube)
            log(f"  injected: {action.type} {getattr(action, 'deployment', '') or action.kind}")
    except Exception:
        log("  injection failed; rolling back what was applied")
        cleanup(kube, state_path, log=log)
        raise
    return state


def cleanup(kube: Kubectl, state_path: Path = STATE_PATH, log: Log = print, rollout_timeout_s: int = 300) -> None:
    """Undo the active fault (newest action first) and wait for rollouts."""
    state = load_active(state_path)
    if state is None:
        log("  nothing to clean up")
        return
    errors: list[str] = []
    to_wait: set[str] = set()
    for record in reversed(state.records):
        try:
            deployment = actions.undo(record, kube)
            if deployment:
                to_wait.add(deployment)
            log(f"  undone: {record['type']} {record.get('deployment') or record.get('name')}")
        except KubectlError as exc:
            errors.append(str(exc))
    for deployment in sorted(to_wait):
        try:
            kube.rollout_status(deployment, rollout_timeout_s)
        except KubectlError as exc:
            errors.append(str(exc))
    if errors:
        raise FaultError("cleanup incomplete (state kept; try `make reset`): " + " | ".join(errors))
    state_path.unlink(missing_ok=True)
    log(f"  cleaned up {state.fault_id}")


def reset(kube: Kubectl, app_dir: Path = APP_DIR, state_path: Path = STATE_PATH, log: Log = print) -> None:
    """Safety net: remove all chaos, put every Deployment back exactly as in infra/app."""
    try:
        kube.run("delete", "podchaos,networkchaos,stresschaos", "--all", "--wait=false")
        log("  deleted all chaos objects")
    except KubectlError as exc:
        log(f"  could not delete chaos objects (is Chaos Mesh installed?): {exc}")

    kube.run("apply", "-k", str(app_dir))
    # `apply` won't remove fields a fault added (e.g. `command`), so replace
    # each Deployment wholesale with the rendered manifest.
    rendered = [d for d in yaml.safe_load_all(kube.run("kustomize", str(app_dir))) if d]
    deployments = [d for d in rendered if d.get("kind") == "Deployment"]
    kube.run("replace", "-f", "-", input=yaml.safe_dump_all(deployments))
    # A paused Redis (CLIENT PAUSE) only recovers on restart.
    kube.delete_pods("app=redis-cart")
    log(f"  replaced {len(deployments)} deployments, restarted redis-cart")
    state_path.unlink(missing_ok=True)
    for d in deployments:
        kube.rollout_status(d["metadata"]["name"], 300)
    log("  all deployments rolled out")


# --- symptoms ---------------------------------------------------------------------

def wait_for_symptoms(
    fault: Fault,
    prom: PrometheusClient,
    interval_s: float = 10,
    consecutive: int = 2,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    log: Log = print,
) -> float:
    """Block until every symptom query returns data on `consecutive` polls in a row."""
    start = now()
    streak = 0
    while True:
        status = {c.description: bool(prom.instant(c.promql)) for c in fault.symptoms.all}
        streak = streak + 1 if all(status.values()) else 0
        elapsed = now() - start
        log(f"  [{elapsed:4.0f}s] " + ", ".join(f"{'✓' if ok else '·'} {d}" for d, ok in status.items()))
        if streak >= consecutive:
            return elapsed
        if elapsed >= fault.symptoms.timeout_s:
            missing = [d for d, ok in status.items() if not ok]
            raise SymptomTimeout(f"{fault.id}: no symptoms after {fault.symptoms.timeout}: {missing}")
        sleep(interval_s)


# --- one full cycle ---------------------------------------------------------------

@dataclass
class RunResult:
    fault_id: str
    started_at: str
    status: str = "error"          # ok | no_symptoms | not_recovered | unhealthy_start | error
    symptoms_after_s: float | None = None
    recovered_after_s: float | None = None
    error: str | None = None


def run_cycle(
    fault: Fault,
    kube: Kubectl,
    prom: PrometheusClient,
    hold_s: float = 60,
    thresholds: Thresholds = Thresholds(),
    state_path: Path = STATE_PATH,
    runs_log: Path | None = RUNS_LOG,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    log: Log = print,
) -> RunResult:
    result = RunResult(fault.id, datetime.now(timezone.utc).isoformat())
    try:
        log("1/5 waiting for a stably healthy baseline")
        try:
            wait_healthy(prom, kube, thresholds, sleep=sleep, now=now)
        except Exception as exc:
            result.status, result.error = "unhealthy_start", str(exc)
            return result

        log(f"2/5 injecting {fault.id}: {fault.title}")
        inject(fault, kube, state_path, log=log)
        try:
            log("3/5 waiting for symptoms")
            try:
                result.symptoms_after_s = wait_for_symptoms(fault, prom, sleep=sleep, now=now, log=log)
                log(f"    symptoms visible after {result.symptoms_after_s:.0f}s; holding for {hold_s:.0f}s")
                sleep(hold_s)
            except SymptomTimeout as exc:
                result.status, result.error = "no_symptoms", str(exc)
        finally:
            log("4/5 cleaning up")
            cleanup(kube, state_path, log=log)

        log("5/5 waiting for recovery")
        try:
            result.recovered_after_s = wait_healthy(prom, kube, thresholds, sleep=sleep, now=now)
        except Exception as exc:
            result.status, result.error = "not_recovered", str(exc)
            return result
        if result.status != "no_symptoms":
            result.status = "ok"
        return result
    except Exception as exc:  # anything unexpected: record it, keep the message
        result.status, result.error = "error", f"{exc.__class__.__name__}: {exc}"
        return result
    finally:
        if runs_log is not None:
            runs_log.parent.mkdir(parents=True, exist_ok=True)
            with runs_log.open("a") as f:
                f.write(json.dumps(asdict(result)) + "\n")

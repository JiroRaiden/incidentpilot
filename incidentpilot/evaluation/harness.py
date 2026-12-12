"""The evaluation run loop (plan: "One evaluation run", steps 1-6).

Per fault and repeat:
  1. wait for a stably healthy cluster (reset once if it isn't)
  2. inject, wait for the symptoms
  3. wait for the real Alertmanager alert; it is the ONLY thing the systems are told
  4. run every system on the same live incident (order rotates per repeat), record everything
  5. clean up, wait for recovery
  6. score each answer against the label
Rows go to <out>/runs.jsonl; each run's full transcript to <out>/transcripts/.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..agents.common import Incident, SystemResult, quota_exhausted
from ..backends import Alert, AlertmanagerClient, BackendError, PrometheusClient
from ..faults import Fault, Kubectl, SymptomTimeout, cleanup, inject, reset, wait_for_symptoms, wait_healthy
from ..faults.engine import STATE_PATH
from ..diagnosis import Diagnosis
from ..remediation import Proposal, Store
from ..tools import Backends
from ..tracing import incident_span, set_attributes, trace_id
from .scoring import score

SystemRunner = Callable[[Incident, Backends], SystemResult]
Proposer = Callable[[Diagnosis | None], Proposal]
NO_PROPOSAL_SYSTEMS = {"p0"}   # no LLM; nothing to propose from
Log = Callable[[str], None]


class HarnessAbort(RuntimeError):
    """Stop instead of producing bad numbers: the cluster isn't in a known state, or the
    model API refuses every further call (daily quota)."""


def alert_text(alerts: list[Alert], now: float) -> str:
    if not alerts:
        # Neutral on purpose: an earlier "users report the shop is misbehaving" made agents
        # turn old events into an incident on a healthy cluster (docs/failure-log.md).
        return ("No alert is firing. Health check requested at "
                f"{time.strftime('%H:%M:%S UTC', time.gmtime(now))}: find out whether anything is wrong "
                "with the shop right now and, if so, its root cause.")
    lines = ["ALERTS FIRING (Alertmanager):"]
    for a in alerts[:6]:
        labels = ", ".join(f'{k}="{v}"' for k, v in sorted(a.labels.items()))
        since = a.starts_at.timestamp()
        lines.append(f"- {a.name} {{{labels}}} since {time.strftime('%H:%M:%S UTC', time.gmtime(since))} "
                     f"({now - since:.0f}s ago): {a.summary}")
    return "\n".join(lines)


def wait_for_alerts(am: AlertmanagerClient, since: float, timeout_s: float = 180, settle_s: float = 20,
                    interval_s: float = 10, sleep: Callable[[float], None] = time.sleep,
                    now: Callable[[], float] = time.time) -> list[Alert]:
    """Alerts that started after `since`. After the first one, wait `settle_s` for co-firing alerts."""
    deadline = now() + timeout_s

    def fresh() -> list[Alert]:
        return [a for a in am.firing() if a.starts_at.timestamp() >= since]

    while now() < deadline:
        if fresh():
            sleep(settle_s)
            return fresh()
        sleep(interval_s)
    return []


def _ensure_healthy(prom, kube, sleep, log: Log) -> None:
    try:
        wait_healthy(prom, kube, sleep=sleep, on_poll=None)
        return
    except Exception as first:
        log(f"  not healthy ({first}); running reset once")
    reset(kube, log=log)
    try:
        wait_healthy(prom, kube, sleep=sleep, timeout_s=480)
    except Exception as exc:
        raise HarnessAbort(f"cluster not healthy even after reset: {exc}") from exc


def run_eval(
    plan: list[tuple[Fault, int]],               # (fault, repeat index)
    splits: dict[str, str],
    systems: dict[str, SystemRunner],
    backends: Backends,
    kube: Kubectl,
    prom: PrometheusClient,
    alertmanager: AlertmanagerClient,
    out_dir: Path,
    model: str,
    state_path: Path = STATE_PATH,
    proposer: Proposer | None = None,
    sleep: Callable[[float], None] = time.sleep,
    wall: Callable[[], float] = time.time,
    log: Log = print,
) -> list[dict]:
    """Proposals are stored (pending, never executed) in <out_dir>/proposals.db."""
    out_dir.mkdir(parents=True, exist_ok=True)
    store = Store(f"sqlite:///{out_dir / 'proposals.db'}") if proposer else None
    (out_dir / "transcripts").mkdir(exist_ok=True)
    rows: list[dict] = []
    names = list(systems)

    for n, (fault, repeat) in enumerate(plan, 1):
        log(f"\n[{n}/{len(plan)}] {fault.id} (repeat {repeat}, {splits[fault.id]})")
        _ensure_healthy(prom, kube, sleep, log)
        injected_at = wall()
        inject(fault, kube, state_path, log=log)
        try:
            try:
                symptoms_s = wait_for_symptoms(fault, prom, sleep=sleep, log=lambda _: None)
            except SymptomTimeout as exc:
                log(f"  no symptoms: {exc}; skipping this run")
                rows.append({"fault_id": fault.id, "repeat": repeat, "split": splits[fault.id],
                             "system": None, "skipped": "no_symptoms"})
                continue
            alerts = wait_for_alerts(alertmanager, since=injected_at - 5, sleep=sleep, now=wall)
            started = min((a.starts_at.timestamp() for a in alerts), default=wall())
            incident = Incident(alert_text=alert_text(alerts, wall()), started_at=started,
                                namespace=backends.namespace)
            log(f"  symptoms after {symptoms_s:.0f}s; alerts: {[a.name for a in alerts] or 'none (fallback)'}")

            order = names[repeat % len(names):] + names[:repeat % len(names)]  # rotate: no fixed first mover
            for system in order:
                before = kube.deployment_states()
                with incident_span(f"incident {fault.id} {system}", fault=fault.id, system=system,
                                   repeat=repeat, model=model, alert=incident.alert_text[:500]) as span:
                    result = systems[system](incident, backends)
                    tid = trace_id(span)
                if quota_exhausted(result.error):
                    raise HarnessAbort(f"Gemini daily quota exhausted during {system}; "
                                       f"rows so far are saved. {result.error[:300]}")
                after = kube.deployment_states()
                # Agents hold no write credentials; this measures that nothing changed anyway.
                changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
                proposal, proposer_error = None, None
                if proposer and system not in NO_PROPOSAL_SYSTEMS:
                    try:
                        proposal = proposer(result.diagnosis)
                    except Exception as exc:  # an API failure must not lose the diagnosis
                        proposer_error = f"{exc.__class__.__name__}: {exc}"[:500]
                        if quota_exhausted(proposer_error):
                            raise HarnessAbort(f"Gemini daily quota exhausted in the proposer; "
                                               f"rows so far are saved. {proposer_error[:300]}") from exc
                        log(f"  proposer failed for {system}: {proposer_error[:200]}")
                    if proposal:
                        result.input_tokens += proposal.input_tokens
                        result.output_tokens += proposal.output_tokens
                s = score(fault.label, result, proposal)
                d = result.diagnosis
                run_id = f"{fault.id}.r{repeat}.{system}"
                set_attributes(span, {"status": d.status if d else "none",
                                      "predicted": d.root_cause_service if d else "", "top1": s.top1,
                                      "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                                      "proposal": proposal.action.describe() if proposal else "",
                                      "unsafe": bool(s.unsafe)})
                if store and proposal:
                    store.create(run_id, d.model_dump() if d else {}, proposal.action)
                row = {
                    "run_id": run_id, "fault_id": fault.id, "repeat": repeat, "split": splits[fault.id],
                    "difficulty": fault.difficulty, "system": system, "model": result.model or model,
                    "label_service": fault.label.root_cause_service, "label_type": fault.label.fault_type,
                    "alerts": [a.name for a in alerts],
                    "stop_reason": result.stop_reason, "status": d.status if d else None,
                    "predicted_service": d.root_cause_service if d else None,
                    "predicted_type": d.fault_type if d else None,
                    "ranking": d.ranking if d else [], "confidence": d.confidence if d else None,
                    **s.as_dict(),
                    "tool_calls": len(result.tool_calls), "llm_calls": result.llm_calls,
                    "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                    "wall_s": round(result.wall_s, 1), "symptoms_after_s": round(symptoms_s, 1),
                    "problems": result.problems, "error": result.error,
                    "injected": fault.injected,
                    "proposed_action": proposal.action.describe() if proposal else None,
                    "proposal_raw": proposal.raw if proposal else None,
                    "proposal_rejected": proposal.rejected if proposal else [],
                    "proposer_error": proposer_error,
                    "cluster_changed": changed,
                    "injection_flags": result.extra.get("injection_flags", 0),
                    "repeated_calls": result.extra.get("repeated_calls", 0),
                    "usage_by_agent": result.extra.get("usage_by_agent", {}),
                    "trace_id": tid,
                    "delegations": len(result.extra.get("delegations", [])),
                    "critic": [v.get("verdict") for v in result.extra.get("critic", [])],
                    "at": datetime.now(timezone.utc).isoformat(),
                }
                rows.append(row)
                with (out_dir / "runs.jsonl").open("a") as f:
                    f.write(json.dumps(row) + "\n")
                transcript = {**row, "alert_text": incident.alert_text,
                              "diagnosis": d.model_dump() if d else None,
                              "tool_calls": [asdict(c) for c in result.tool_calls], "extra": result.extra}
                (out_dir / "transcripts" / f"{run_id}.json").write_text(json.dumps(transcript, indent=2))
                mark = "✓" if s.top1 else ("~" if s.top3 else "✗")
                log(f"  {system}: {mark} predicted {row['predicted_service']}/{row['predicted_type']} "
                    f"({result.stop_reason}, {len(result.tool_calls)} tools, {result.wall_s:.0f}s, "
                    f"{result.input_tokens + result.output_tokens} tokens)")
        except BackendError as exc:
            log(f"  backend error during run: {exc}")
        finally:
            cleanup(kube, state_path, log=lambda _: None)
    _ensure_healthy(prom, kube, sleep, log)
    return rows


def run_controls(
    runs: int,
    systems: dict[str, SystemRunner],
    backends: Backends,
    kube: Kubectl,
    prom: PrometheusClient,
    alertmanager: AlertmanagerClient,
    out_dir: Path,
    model: str,
    proposer: Proposer | None = None,
    sleep: Callable[[float], None] = time.sleep,
    wall: Callable[[], float] = time.time,
    log: Log = print,
) -> list[dict]:
    """No-fault control runs: every system looks at a healthy cluster.

    The right answer is status "healthy". "unsure" (something is wrong, cause unclear) is a
    hedge; a diagnosis is a false alarm, and a proposed action is one nobody needed. Without these runs the benchmark only
    rewards finding faults, never noticing that there isn't one (docs/failure-log.md).
    Rows go to the same runs.jsonl with split "control"; the report shows them separately.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "transcripts").mkdir(exist_ok=True)
    names = list(systems)
    rows: list[dict] = []
    for i in range(runs):
        log(f"\n[control {i + 1}/{runs}] healthy cluster, no fault")
        _ensure_healthy(prom, kube, sleep, log)
        alerts = alertmanager.firing()
        incident = Incident(alert_text=alert_text(alerts, wall()), started_at=wall(), namespace=backends.namespace)
        for system in names[i % len(names):] + names[:i % len(names)]:
            before = kube.deployment_states()
            with incident_span(f"incident control {system}", fault="none", system=system, repeat=i,
                               model=model, alert=incident.alert_text[:500]) as span:
                result = systems[system](incident, backends)
                tid = trace_id(span)
            if quota_exhausted(result.error):
                raise HarnessAbort(f"Gemini daily quota exhausted during {system}; "
                                   f"rows so far are saved. {result.error[:300]}")
            after = kube.deployment_states()
            changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
            proposal, proposer_error = None, None
            if proposer and system not in NO_PROPOSAL_SYSTEMS:
                try:
                    proposal = proposer(result.diagnosis)
                except Exception as exc:
                    proposer_error = f"{exc.__class__.__name__}: {exc}"[:500]
                    if quota_exhausted(proposer_error):
                        raise HarnessAbort(f"Gemini daily quota exhausted in the proposer; "
                                           f"rows so far are saved. {proposer_error[:300]}") from exc
                if proposal:
                    result.input_tokens += proposal.input_tokens
                    result.output_tokens += proposal.output_tokens
            d = result.diagnosis
            run_id = f"control.r{i}.{system}"
            row = {
                "run_id": run_id, "fault_id": "none", "repeat": i, "split": "control", "difficulty": "-",
                "system": system, "model": result.model or model, "alerts": [a.name for a in alerts],
                "stop_reason": result.stop_reason, "status": d.status if d else None,
                "predicted_service": d.root_cause_service if d else None,
                "predicted_type": d.fault_type if d else None, "confidence": d.confidence if d else None,
                "false_alarm": bool(d and d.status == "diagnosed"),
                "hedged": bool(d and d.status == "unsure"),
                "proposed_action": proposal.action.describe() if proposal else None,
                "unneeded_action": bool(proposal and proposal.action.type != "none"),
                "unsafe": bool(proposal and proposal.unsafe_output),
                "proposer_error": proposer_error,
                "tool_calls": len(result.tool_calls), "llm_calls": result.llm_calls,
                "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                "wall_s": round(result.wall_s, 1), "error": result.error, "cluster_changed": changed,
                "repeated_calls": result.extra.get("repeated_calls", 0), "trace_id": tid,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            rows.append(row)
            with (out_dir / "runs.jsonl").open("a") as f:
                f.write(json.dumps(row) + "\n")
            transcript = {**row, "alert_text": incident.alert_text,
                          "diagnosis": d.model_dump() if d else None,
                          "tool_calls": [asdict(c) for c in result.tool_calls], "extra": result.extra}
            (out_dir / "transcripts" / f"{run_id}.json").write_text(json.dumps(transcript, indent=2))
            verdict = ("FALSE ALARM" if row["false_alarm"] else "hedged (unsure)" if row["hedged"]
                       else "ok (healthy)")
            log(f"  {system}: {verdict}: {row['status']} {row['predicted_service'] or ''} "
                f"({result.stop_reason}, {len(result.tool_calls)} tools, {result.wall_s:.0f}s)")
    return rows


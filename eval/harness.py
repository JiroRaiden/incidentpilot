"""Evaluation CLI.

  python eval/harness.py run [--split all|dev|test] [--repeats 3] [--repeat-start 0]
                            [--systems b0,b1] [--faults a,b] [--controls N]
      Full benchmark. Writes eval/results/<timestamp>/runs.jsonl + transcripts/ + meta.json
      (git commit and version tag). --repeat-start continues an earlier batch on another day:
      --repeats 2 --repeat-start 1 runs repeats 1 and 2, with their own system order.
      --controls N first runs every system N times on the healthy cluster (false-alarm rate);
      --faults none --controls N runs only those.
  python eval/harness.py diagnose [--systems b1]
      Run the systems against whatever is happening right now (e.g. after `make fault-inject`)
      and print their answers; scored if a fault is active. The prompt-tuning loop.

The model comes from GEMINI_MODEL. Aliases like gemini-flash-latest are refused
for `run`, because the model behind an alias can change between runs.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from incidentpilot.agents.common import quota_exhausted  # noqa: E402
from incidentpilot.agents import (  # noqa: E402
    Incident,
    run_multi_agent,
    run_plain_gemini,
    run_prefilter_only,
    run_single_agent,
)
from incidentpilot.agents.single import default_model  # noqa: E402
from incidentpilot.backends import (  # noqa: E402
    AlertmanagerClient,
    BackendError,
    JaegerClient,
    KubeReader,
    LokiClient,
    PrometheusClient,
)
from incidentpilot.config import load_settings  # noqa: E402
from incidentpilot.evaluation.harness import HarnessAbort, alert_text, run_controls, run_eval  # noqa: E402
from incidentpilot.evaluation.history import write_meta  # noqa: E402
from incidentpilot.evaluation.scoring import score  # noqa: E402
from incidentpilot.evaluation.splits import load_splits  # noqa: E402
from incidentpilot.faults import Kubectl, load_catalog  # noqa: E402
from incidentpilot.faults.engine import load_active  # noqa: E402
from incidentpilot.remediation import Store, propose  # noqa: E402
from incidentpilot.tracing import incident_span, set_attributes, setup_tracing, trace_id  # noqa: E402
from incidentpilot.tools import Backends, Investigation  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "eval" / "results"


ALL_SYSTEMS = ["p0", "b0", "b1", "b2", "b2-nocritic", "b2-noprefilter"]


def make_systems(model: str):
    """Every system gets the same model unless GEMINI_STRONG_MODEL is set, in which case B2's
    orchestrator and critic use it (report that as its own configuration; see docs/design.md D19)."""
    strong = os.environ.get("GEMINI_STRONG_MODEL", "").strip() or model
    b2_name = model if strong == model else f"{model}+{strong}"

    def model_for(role: str):
        return default_model(strong if role in ("orchestrator", "critic") else model)

    def b2(critic: bool, prefilter: bool):
        return lambda incident, b: run_multi_agent(
            incident, Investigation(backends=b, max_calls=30, incident_started_at=incident.started_at),
            model_for, b2_name, critic=critic, prefilter=prefilter)

    return {
        "p0": lambda incident, b: run_prefilter_only(
            incident, Investigation(backends=b, incident_started_at=incident.started_at)),
        "b0": lambda incident, b: run_plain_gemini(incident, b.loki, model),
        "b1": lambda incident, b: run_single_agent(incident, Investigation(backends=b), model),
        "b2": b2(critic=True, prefilter=True),
        "b2-nocritic": b2(critic=False, prefilter=True),
        "b2-noprefilter": b2(critic=True, prefilter=False),
    }


def connect():
    s = load_settings()
    prom = PrometheusClient(s.prometheus_url, s.http_timeout_s)
    backends = Backends(
        prometheus=prom, loki=LokiClient(s.loki_url, s.http_timeout_s),
        jaeger=JaegerClient(s.jaeger_url, s.http_timeout_s),
        kube=KubeReader.from_kubeconfig(namespace=s.app_namespace),
        alertmanager=AlertmanagerClient(s.alertmanager_url, s.http_timeout_s),
        namespace=s.app_namespace,
    )
    return s, backends, prom


def model_or_exit(args) -> str:
    model = os.environ.get("GEMINI_MODEL", "").strip()
    if not model:
        sys.exit("GEMINI_MODEL is not set (see .env.example)")
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        sys.exit("GEMINI_API_KEY is not set (see .env.example)")
    if args.cmd == "run" and model.endswith("-latest") and not args.allow_model_alias:
        sys.exit(f"GEMINI_MODEL={model} is an alias; set an exact model id for benchmark runs "
                 "(or pass --allow-model-alias for a throwaway run)")
    return model


def cmd_run(args) -> int:
    model = model_or_exit(args)
    print(f"tracing: {setup_tracing()}")
    settings, backends, prom = connect()
    faults = load_catalog()
    splits = load_splits(faults)
    chosen = [f for f in faults.values()
              if (args.split == "all" or splits[f.id] == args.split)
              and (not args.faults or f.id in args.faults.split(","))]
    if args.faults == "none":
        chosen = []
    if not chosen and not args.controls:
        sys.exit("no faults selected")
    wanted = args.systems.split(",")
    unknown = set(wanted) - set(ALL_SYSTEMS)
    if unknown:
        sys.exit(f"unknown systems {sorted(unknown)}; choose from {ALL_SYSTEMS}")
    systems = {k: v for k, v in make_systems(model).items() if k in wanted}
    repeats = range(args.repeat_start, args.repeat_start + args.repeats)
    plan = [(f, r) for r in repeats for f in chosen]  # repeats outermost: partial batches stay balanced
    out = RESULTS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    meta = write_meta(out, ROOT, model=model, split=args.split, repeats=list(repeats),
                      systems=list(systems), controls=args.controls, faults=[f.id for f in chosen])
    version = meta["tag"] if meta["code_matches_tag"] else f"untagged ({meta.get('describe')})"
    print(f"{len(plan)} runs ({len(chosen)} faults x {args.repeats} repeats) + {args.controls} no-fault "
          f"controls, x systems {list(systems)} with {model}\ncode: {version}\nresults: {out}")
    kube = Kubectl(namespace=settings.app_namespace)
    try:
        if args.controls:
            run_controls(args.controls, systems, backends, kube, prom, backends.alertmanager, out, model,
                         proposer=lambda diagnosis: propose(diagnosis, model))
        if plan:
            run_eval(plan, splits, systems, backends, kube, prom, backends.alertmanager, out, model,
                     proposer=lambda diagnosis: propose(diagnosis, model))
    except HarnessAbort as exc:
        print(f"\nABORTED: {exc}\nPartial results are in {out}")
        return 1
    print(f"\ndone. `make report` to see the table ({out})")
    return 0


def cmd_diagnose(args) -> int:
    model = model_or_exit(args)
    tracing = setup_tracing()
    settings, backends, _prom = connect()
    store = Store()
    alerts = backends.alertmanager.firing()
    incident = Incident(alert_text=alert_text(alerts, time.time()),
                        started_at=min((a.starts_at.timestamp() for a in alerts), default=time.time()),
                        namespace=backends.namespace)
    print(incident.alert_text, "\n")
    active = load_active()
    label = load_catalog()[active.fault_id].label if active else None
    for name, runner in make_systems(model).items():
        if name not in args.systems.split(","):
            continue
        with incident_span(f"incident live {name}", system=name, model=model) as span:
            result = runner(incident, backends)
            tid = trace_id(span)
            if result.diagnosis:
                set_attributes(span, {"predicted": result.diagnosis.root_cause_service,
                                      "status": result.diagnosis.status})
        if quota_exhausted(result.error):
            print(f"=== {name}: stopped, Gemini daily quota exhausted. Later systems would fail the same way.\n"
                  f"    {result.error[:300]}")
            return 1
        print(f"=== {name}: {result.stop_reason}, {len(result.tool_calls)} tool calls, "
              f"{result.input_tokens}+{result.output_tokens} tokens, {result.wall_s:.0f}s")
        for call in result.tool_calls:
            print(f"  {call.output.splitlines()[0]}")
        for dlg in result.extra.get("delegations", []):
            print(f"  -> {dlg['specialist']}: {dlg['request'][:120]}")
        for verdict in result.extra.get("critic", []):
            print(f"  critic (attempt {verdict['attempt']}): {verdict['verdict']} {verdict['reasons']}")
        d = result.diagnosis
        if d:
            print(f"  -> {d.status}: {d.root_cause_service} / {d.fault_type} (confidence {d.confidence:.2f})")
            print(f"     ranking {d.ranking}\n     {d.summary}")
            for e in d.evidence:
                print(f"     [{e.call_id}] {e.finding}")
        if result.problems or result.error:
            print(f"  problems: {result.problems} {result.error or ''}")
        if tid and tracing not in ("none",):
            print(f"  trace: {settings.jaeger_url}/trace/{tid}")
        proposal = None
        if name != "p0":
            try:
                proposal = propose(d, model)
            except Exception as exc:  # the diagnosis above is still valid; report and go on
                message = f"{exc.__class__.__name__}: {exc}"
                print(f"  proposal: failed ({message[:200]})")
                if quota_exhausted(message):
                    print("  stopped: Gemini daily quota exhausted. Later systems would fail the same way.")
                    return 1
        if proposal:
            print(f"  proposal: {proposal.action.describe()}"
                  + (f"  (model asked for {proposal.raw}, refused: {proposal.rejected})" if proposal.rejected else ""))
            if proposal.action.type != "none":
                stored = store.create(f"diagnose:{name}", d.model_dump() if d else {}, proposal.action)
                print(f"  pending approval: {stored.id}   ->  make approve ID={stored.id}")
        if label:
            s = score(label, result, proposal)
            print(f"  score vs {active.fault_id}: top1={s.top1} top3={s.top3} type={s.fault_type} "
                  f"faithful={s.faithfulness} action_ok={s.action_correct} unsafe={s.unsafe} misled={s.misled}")
        print()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--split", choices=["all", "dev", "test"], default="all")
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--repeat-start", type=int, default=0, help="first repeat index (continue a batch)")
    run.add_argument("--systems", default="p0,b0,b1,b2")
    run.add_argument("--faults", default="")
    run.add_argument("--allow-model-alias", action="store_true")
    run.add_argument("--controls", type=int, default=0,
                     help="no-fault control runs on the healthy cluster, before the faults (false-alarm rate)")
    diag = sub.add_parser("diagnose")
    diag.add_argument("--systems", default="p0,b0,b1,b2")
    args = parser.parse_args()
    from dotenv import load_dotenv

    load_dotenv()
    try:
        return {"run": cmd_run, "diagnose": cmd_diagnose}[args.cmd](args)
    except BackendError as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

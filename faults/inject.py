"""Fault library CLI.

  python faults/inject.py list                 table of all faults
  python faults/inject.py validate             schema-check every file (no cluster)
  python faults/inject.py health               is the app healthy right now?
  python faults/inject.py run <id> [--hold 60] healthy? -> inject -> symptoms -> hold -> clean -> recovered?
  python faults/inject.py run --all --hold 0   every fault in turn (Phase 2 exit check)
  python faults/inject.py inject <id>          inject + wait for symptoms, then leave it running
  python faults/inject.py clean                undo the active fault
  python faults/inject.py reset                safety net: remove all chaos, restore every deployment

`make help` shows the Makefile shortcuts for these.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from incidentpilot.backends import BackendError, PrometheusClient  # noqa: E402
from incidentpilot.config import load_settings  # noqa: E402
from incidentpilot.faults import (  # noqa: E402
    FaultError,
    Kubectl,
    KubectlError,
    cleanup,
    inject,
    load_catalog,
    reset,
    run_cycle,
    violations,
    wait_for_symptoms,
)
from incidentpilot.faults.engine import RUNS_LOG, load_active  # noqa: E402


def cmd_list(_args, faults) -> int:
    print(f"{'id':<32}{'service':<24}{'fault type':<24}{'category':<12}{'difficulty'}")
    for f in faults.values():
        print(f"{f.id:<32}{f.label.root_cause_service:<24}{f.label.fault_type:<24}"
              f"{f.label.category:<12}{f.difficulty}")
    by_category: dict[str, int] = {}
    for f in faults.values():
        by_category[f.label.category] = by_category.get(f.label.category, 0) + 1
    print(f"\n{len(faults)} faults: " + ", ".join(f"{k} {v}" for k, v in sorted(by_category.items())))
    return 0


def cmd_validate(_args, faults) -> int:
    print(f"{len(faults)} fault files valid")  # load_catalog already raised on any error
    return 0


def cmd_health(_args, _faults) -> int:
    settings = load_settings()
    problems = violations(PrometheusClient(settings.prometheus_url), Kubectl(namespace=settings.app_namespace))
    if not problems:
        print("healthy")
        return 0
    print("not healthy:")
    for p in problems:
        print(f"  - {p}")
    return 1


def _pick(args, faults):
    if args.id not in faults:
        sys.exit(f"unknown fault {args.id!r}; see `python faults/inject.py list`")
    return faults[args.id]


def cmd_run(args, faults) -> int:
    settings = load_settings()
    prom = PrometheusClient(settings.prometheus_url)
    kube = Kubectl(namespace=settings.app_namespace, verbose=args.verbose)
    selected = list(faults.values()) if args.all else [_pick(args, faults)]
    results = []
    for fault in selected:
        print(f"\n=== {fault.id} ({fault.label.root_cause_service}, {fault.label.fault_type}) ===")
        result = run_cycle(fault, kube, prom, hold_s=args.hold)
        results.append(result)
        print(f"--> {result.status}" + (f": {result.error}" if result.error else ""))
        if result.status in ("not_recovered", "error", "unhealthy_start") and args.all:
            print("stopping: the cluster is not in a known state. Fix it (make reset) and re-run.")
            break

    width = max([len("fault"), *(len(r.fault_id) for r in results)]) + 2
    print(f"\n{'fault':<{width}}{'status':<16}{'symptoms after':>15}{'recovered after':>17}")
    for r in results:
        sym = f"{r.symptoms_after_s:.0f}s" if r.symptoms_after_s is not None else "-"
        rec = f"{r.recovered_after_s:.0f}s" if r.recovered_after_s is not None else "-"
        print(f"{r.fault_id:<{width}}{r.status:<16}{sym:>15}{rec:>17}")
    print(f"\nlogged to {RUNS_LOG}")
    return 0 if all(r.status == "ok" for r in results) else 1


def cmd_inject(args, faults) -> int:
    settings = load_settings()
    fault = _pick(args, faults)
    kube = Kubectl(namespace=settings.app_namespace, verbose=args.verbose)
    inject(fault, kube)
    try:
        wait_for_symptoms(fault, PrometheusClient(settings.prometheus_url))
    except (FaultError, BackendError) as exc:
        print(f"warning: {exc}")
    print(f"\n{fault.id} is active. Investigate, then run `make fault-clean`.")
    return 0


def cmd_clean(args, _faults) -> int:
    settings = load_settings()
    active = load_active()
    if active:
        print(f"cleaning up {active.fault_id} (injected {active.injected_at})")
    cleanup(Kubectl(namespace=settings.app_namespace, verbose=args.verbose))
    return 0


def cmd_reset(args, _faults) -> int:
    settings = load_settings()
    reset(Kubectl(namespace=settings.app_namespace, verbose=args.verbose))
    print("reset done; run `make health` in a minute to confirm")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true", help="print every kubectl command")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("validate")
    sub.add_parser("health")
    p_run = sub.add_parser("run")
    p_run.add_argument("id", nargs="?")
    p_run.add_argument("--all", action="store_true")
    p_run.add_argument("--hold", type=float, default=60, help="seconds to keep the fault active after symptoms")
    p_inj = sub.add_parser("inject")
    p_inj.add_argument("id")
    sub.add_parser("clean")
    sub.add_parser("reset")
    args = parser.parse_args()
    if args.cmd == "run" and not (args.id or args.all):
        parser.error("run needs a fault id or --all")

    faults = load_catalog()
    handler = {"list": cmd_list, "validate": cmd_validate, "health": cmd_health, "run": cmd_run,
               "inject": cmd_inject, "clean": cmd_clean, "reset": cmd_reset}[args.cmd]
    try:
        return handler(args, faults)
    except (FaultError, BackendError, KubectlError) as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

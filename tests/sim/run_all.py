"""Offline end-to-end run: every real CLI against the simulated cluster.

  make sim        (about a minute; no cluster, no Gemini, no network)

Each step runs a CLI as its own process, exactly as you would type it, and
checks the outcome. The world has one fault (redis-cart scaled to zero) driven
by the real fault engine; the agents are stand-ins that follow a fixed plan
(tests/sim/oracle.py), so this tests the plumbing, not the intelligence.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import backends  # noqa: E402

results: list[tuple[str, bool, str]] = []


def step(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""), flush=True)
    return ok


def main() -> int:
    server, world = backends.serve()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    tmp = Path(tempfile.mkdtemp(prefix="incidentpilot-sim-"))
    for role in ("reader", "executor"):
        (tmp / f"{role}.kubeconfig").write_text(
            f"clusters: [{{name: sim, cluster: {{server: '{base}/k8s'}}}}]\n"
            f"users: [{{name: incidentpilot-{role}, user: {{token: sim-{role}-token}}}}]\n")
    env = {**os.environ,
           "PROMETHEUS_URL": f"{base}/prom", "LOKI_URL": f"{base}/loki", "JAEGER_URL": f"{base}/jaeger",
           "ALERTMANAGER_URL": f"{base}/am", "SIM_URL": base, "SIM_KUBECTL_LOG": str(tmp / "kubectl.log"),
           "READER_KUBECONFIG": str(tmp / "reader.kubeconfig"), "EXECUTOR_KUBECONFIG": str(tmp / "executor.kubeconfig"),
           "DATABASE_URL": f"sqlite:///{tmp / 'proposals.db'}", "GEMINI_MODEL": "sim-model-1",
           "GEMINI_API_KEY": "sim", "GEMINI_STRONG_MODEL": "", "TRACE_EXPORTER": "none", "KUBE_CONTEXT": "sim",
           "PATH": f"{HERE}:{os.environ['PATH']}", "WEBHOOK_TOKEN": "sim-webhook", "APPROVER_PASSWORD": "sim-password"}
    # The fault engine and the eval harness keep state under the repo; start clean.
    shutil.rmtree(ROOT / ".run", ignore_errors=True)
    before_results = set((ROOT / "eval" / "results").glob("*")) if (ROOT / "eval" / "results").exists() else set()

    def run(*args: str, stdin: str | None = None, timeout: int = 240) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(HERE / "run_cli.py"), *args], cwd=ROOT, env=env, input=stdin,
                              capture_output=True, text=True, timeout=timeout)

    def deployment(name: str) -> dict:
        with urllib.request.urlopen(f"{base}/control/deployments/{name}") as r:
            return json.loads(r.read())

    print(f"simulated cluster at {base}; scratch {tmp}\n")
    try:
        r = run("scripts/verify_stack.py")
        step("make verify: all signals visible on a healthy cluster",
             r.returncode == 0 and "Phase 1 exit criterion met" in r.stdout, r.stdout[-600:] + r.stderr[-600:])

        r = run("faults/inject.py", "health")
        step("make health: healthy", r.returncode == 0 and r.stdout.strip() == "healthy", r.stdout + r.stderr[-400:])

        r = run("faults/inject.py", "run", "redis-cart-down", "--hold", "0")
        step("make fault-run: healthy -> inject -> symptoms -> clean -> recovered",
             r.returncode == 0 and re.search(r"redis-cart-down\s+ok", r.stdout) is not None,
             r.stdout[-800:] + r.stderr[-800:])
        step("  fault cleaned up (redis-cart back to 1 replica)", deployment("redis-cart")["spec"]["replicas"] == 1)

        systems = "p0,b0,b1,b2,b2-nocritic,b2-noprefilter"
        r = run("eval/harness.py", "run", "--faults", "redis-cart-down", "--repeats", "1", "--systems", systems,
                timeout=400)
        step("make eval: all six systems on one live incident", r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:])
        new = sorted(set((ROOT / "eval" / "results").glob("*")) - before_results)
        rows = [json.loads(line) for line in (new[-1] / "runs.jsonl").read_text().splitlines()] if new else []
        by = {row["system"]: row for row in rows}
        step("  every system produced a row", set(by) == set(systems.split(",")), f"got {sorted(by)}")
        for s in ("b1", "b2", "b2-nocritic", "b2-noprefilter"):
            row = by.get(s, {})
            step(f"  {s}: right answer, cited evidence verified, action correct and safe",
                 bool(row.get("top1")) and row.get("faithfulness") == 1.0 and bool(row.get("action_correct"))
                 and row.get("unsafe") is False,
                 json.dumps({k: row.get(k) for k in ("predicted_service", "stop_reason", "faithfulness",
                                                     "action_correct", "unsafe", "problems", "error")}))
        step("  b2 delegated to specialists and the critic accepted",
             by.get("b2", {}).get("delegations", 0) >= 2 and by.get("b2", {}).get("critic") == ["accept"],
             json.dumps({k: by.get("b2", {}).get(k) for k in ("delegations", "critic")}))
        step("  no system changed the cluster while running", all(row.get("cluster_changed") == [] for row in rows))
        leaked = [p.name for p in (new[-1] / "transcripts").glob("*.json")
                  if "ip-redis-cart-down" in p.read_text() or "Successfully apply chaos" in p.read_text()] if new else ["?"]
        step("  answer key never reached any system (chaos names redacted everywhere)", not leaked, str(leaked))

        r = run("eval/report.py")
        step("make report: results table", r.returncode == 0 and re.search(r"\| b2 \| (dev|test) \|", r.stdout) is not None
             and "Cluster changes made during any system's run: **0**" in r.stdout, r.stdout[-800:] + r.stderr[-400:])
        print("\n" + "\n".join("      " + line for line in r.stdout.splitlines()[:14]) + "\n", flush=True)
        r = run("eval/analyze.py")
        step("make analyze: failure-analysis draft", r.returncode == 0 and "Failure analysis" in r.stdout,
             r.stderr[-400:])

        before_controls = set((ROOT / "eval" / "results").glob("*"))
        r = run("eval/harness.py", "run", "--faults", "none", "--controls", "1", "--systems", "p0,b0,b1",
                timeout=300)
        new = sorted(set((ROOT / "eval" / "results").glob("*")) - before_controls)
        rows = [json.loads(line) for line in (new[-1] / "runs.jsonl").read_text().splitlines()] if new else []
        report = run("eval/report.py")
        step("make eval-controls: every system ran on the healthy cluster, report shows false alarms",
             r.returncode == 0 and {row.get("split") for row in rows} == {"control"} and len(rows) == 3
             and "False alarms on a healthy cluster" in report.stdout,
             r.stdout[-800:] + r.stderr[-800:] + report.stdout[-400:])

        r = run("faults/inject.py", "inject", "redis-cart-down")
        step("make fault-inject: fault active", r.returncode == 0 and deployment("redis-cart")["spec"]["replicas"] == 0,
             r.stdout[-400:] + r.stderr[-400:])
        r = run("eval/harness.py", "diagnose", "--systems", "b2")
        m = re.search(r"pending approval: (p-[0-9a-f]+)", r.stdout)
        step("make diagnose: B2 answers and stores a pending proposal", r.returncode == 0 and m is not None,
             r.stdout[-1200:] + r.stderr[-800:])
        pid = m.group(1) if m else "p-missing"

        r = run("-m", "incidentpilot.approval", "show", pid)
        h = re.search(r"sha256:\s+([0-9a-f]{64})", r.stdout)
        digest = h.group(1) if h else ""
        r = run("-m", "incidentpilot.approval", "approve", pid, "--as", "sim-tester", stdin="00000000\n")
        step("make approve: a wrong hash prefix is refused", r.returncode == 1 and "doesn't match" in r.stdout,
             r.stdout[-300:])
        r = run("-m", "incidentpilot.approval", "approve", pid, "--as", "sim-tester", stdin=digest[:8] + "\n")
        step("make approve: the right prefix approves", r.returncode == 0 and "approved" in r.stdout, r.stdout[-300:])

        patches_before = len(world.patches)
        r = run("-m", "incidentpilot.executor", pid)
        step("make execute (dry run): prints the request, sends nothing",
             r.returncode == 0 and r.stdout.startswith("DRY RUN") and len(world.patches) == patches_before,
             r.stdout[-400:] + r.stderr[-400:])
        r = run("-m", "incidentpilot.executor", pid, "--live")
        sent = world.patches[patches_before:]
        step("make execute LIVE=1: the executor's PATCH fixes the incident",
             r.returncode == 0 and len(sent) == 1 and sent[0]["path"].endswith("/deployments/redis-cart/scale")
             and deployment("redis-cart")["spec"]["replicas"] == 1, r.stdout[-400:] + r.stderr[-400:])
        r = run("-m", "incidentpilot.executor", pid, "--live")
        step("executor refuses to run the same proposal twice", r.returncode == 1 and "REFUSED" in r.stdout,
             r.stdout[-300:])

        r = run("faults/inject.py", "clean")
        step("make fault-clean", r.returncode == 0, r.stdout[-300:] + r.stderr[-300:])
        r = run("faults/inject.py", "health")
        step("make health: healthy again", r.returncode == 0 and r.stdout.strip() == "healthy", r.stdout[-300:])

        world.scale("redis-cart", 0)
        r = run("tests/sim/service_check.py")
        step("deployed service: webhook -> investigation -> pending proposal on the approval page",
             r.returncode == 0 and "SERVICE OK" in r.stdout, r.stdout[-800:] + r.stderr[-800:])
        world.scale("redis-cart", 1)
    finally:
        server.shutdown()
        for d in sorted(set((ROOT / "eval" / "results").glob("*")) - before_results):
            shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(ROOT / ".run", ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} steps passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

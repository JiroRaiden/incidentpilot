# Phase 2 — Trying the fault library

The plan says every fault is "tried by hand first." That's this page. The
automation (`make faults-check`) only proves symptoms appear and go away; doing
it by hand teaches you what evidence each fault leaves, which is exactly what
the agent prompts will need in Phase 3.

## Setup

```bash
make cluster        # now also installs Chaos Mesh (fenced to the boutique namespace)
make forward
make health         # must print "healthy" before you start
make faults         # the 15 faults, with label and difficulty
```

## One fault by hand

```bash
make fault-inject ID=paymentservice-network-delay   # injects, waits for symptoms, leaves it running
# ... investigate (below) ...
make fault-clean                                    # exact undo
make health                                         # wait until healthy again (~1-2 min)
```

Or the whole cycle with a pause in the middle:
`make fault-run ID=paymentservice-network-delay HOLD=300`.

**Investigate like the agent will**, using only what the tools will see:

| Signal | Where | Try |
| --- | --- | --- |
| Error rate, latency | Prometheus :9090 | `incidentpilot:service_error_ratio:rate1m`, `incidentpilot:service_latency_p95_ms:rate1m` |
| CPU, memory, restarts | Prometheus | `kube_pod_container_status_restarts_total{namespace="boutique"}`, `container_memory_working_set_bytes` |
| Logs | Grafana :3000 → Explore → Loki | `{namespace="boutique", app="cartservice"} \|= "error"` |
| Events | Grafana → Loki | `{job="kubernetes-events"}` |
| Traces | Jaeger :16686 | service `frontend`, tag `error=true` |
| Cluster state | kubectl | `kubectl -n boutique get pods`, `kubectl -n boutique rollout history deploy/X` |
| Alerts | Alertmanager :9093 | which alert fired first? |

For each fault, write down: **the first signal that pointed at the right
answer, and the misleading one.** That list becomes the specialists' prompts
in Phase 3 and your interview answer to "which faults does it get wrong, and
why?"

## Your checklist

| Fault | Symptoms OK? | First right signal | Misleading signal | Notes |
| --- | --- | --- | --- | --- |
| productcatalog-pod-failure | | | | |
| shippingservice-crash-loop | | | | |
| paymentservice-oom | | | | |
| paymentservice-network-delay | | | | |
| currencyservice-packet-loss | | | | |
| checkout-payment-partition | | | | |
| recommendation-cpu-stress | | | | |
| frontend-cpu-stress | | | | |
| frontend-bad-catalog-address | | | | |
| checkout-bad-payment-address | | | | |
| productcatalog-extra-latency | | | | |
| adservice-bad-image | | | | |
| cartservice-readiness-broken | | | | |
| redis-cart-down | | | | |
| redis-cart-hang | | | | |

## When a fault doesn't behave

The plan's rule: *a clean library of 15 beats a noisy one of 40*. Tune first,
then redesign or drop, and log it in `docs/failure-log.md`.

| Problem | Knob |
| --- | --- |
| `paymentservice-oom` starts fine | lower the memory limit in the YAML (24Mi → 16Mi) |
| packet loss too mild / too brutal | `loss: "30"` up or down |
| CPU stress shows no throttling | `workers: 2` → 4 |
| a symptom threshold never trips | check the baseline value in Prometheus, then adjust the PromQL |
| baseline never "healthy" | `make health` lists why; thresholds live in `incidentpilot/faults/health.py` |
| anything stuck | `make reset` (removes all chaos, restores every deployment) |

Things that may need attention on first run, because they depend on your
machine: Chaos Mesh 2.8 with a very new Kubernetes version from kind (if
chaos objects never take effect, check `kubectl -n chaos-mesh logs ds/chaos-daemon`),
and StressChaos on cgroup v2 under WSL.

## Exit check

```bash
make faults-check   # every fault: healthy -> inject -> symptoms -> clean -> healthy (~1 hour)
```

Run it twice. Phase 2 is done when both runs end with every row `ok`. Every
run is appended to `.run/fault-runs.jsonl` (time to symptoms, time to recover),
and the "time to symptoms" numbers tell you how long the Phase 3 harness must
wait before triggering the agent.

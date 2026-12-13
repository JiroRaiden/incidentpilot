# IncidentPilot

A multi-agent system that diagnoses failures in a Kubernetes microservice app,
proposes a fix from a fixed list of safe actions, and acts only after a human
approves. Every diagnosis is scored against a fault injected on purpose, so
accuracy is measured, not claimed.

> Status: **Phases 0–5 written**, not yet run on a cluster. Order: `make cluster` → `make verify` → `make faults-check` → `make eval` → `make ablations` → the walkthrough (`docs/walkthrough.md`) → `make gke-up`.

## Quick start

Requirements: Docker, kind, kubectl, Helm, Python 3.11+, about 8 GB of free
memory. Full setup (including WSL2 on Windows): [docs/setup.md](docs/setup.md).

```bash
make prereqs        # check tools and kernel limits
make venv           # Python env with the project and dev tools
make test           # unit tests
make validate       # manifests, chaos objects, Helm values vs official schemas
make sim            # every CLI end to end against a simulated cluster (~30 s, offline)
make cluster        # kind + Prometheus/Loki/Jaeger/OTel + Online Boutique (first run: 10-20 min)
make forward        # port-forward everything to localhost
make verify         # error rate, logs and one trace all visible?

make faults         # list the 15 labelled faults
make fault-run ID=paymentservice-network-delay   # inject -> symptoms -> clean -> healthy
make faults-check   # every fault, end to end (Phase 2 exit check)

make rbac-check     # the agents' account can read the app and nothing else
make diagnose       # every system on whatever incident is live right now
make eval           # P0, B0, B1, B2 on the same incidents: results table lands in this README
make ablations      # B2 without the critic / without the pre-filter
make analyze        # failure-analysis draft from the latest batch

make demo ID=frontend-bad-catalog-address   # inject + B2 (traced) -> pending proposal
make approve ID=p-...                       # you type the action's hash prefix
make execute ID=p-... [LIVE=1]              # dry run by default; the executor's own account
```

| What | URL |
| --- | --- |
| Shop (Online Boutique) | http://localhost:8080 |
| Grafana (admin / incidentpilot) | http://localhost:3000 |
| Prometheus | http://localhost:9090 |
| Alertmanager | http://localhost:9093 |
| Jaeger | http://localhost:16686 |

`make help` lists every target. `make test` runs the unit tests (no cluster).

## How the signals flow

```
Online Boutique (boutique ns)
  ├─ spans (7 of 10 services) ─▶ OTel Collector ─┬─▶ Jaeger            (one request, hop by hop)
  │                                              └─▶ spanmetrics ─▶ Prometheus
  ├─ pod logs + k8s events ────▶ Alloy ─▶ Loki                         (error messages, OOMKilled events)
  └─ pod/container state ──────▶ kube-state-metrics, cAdvisor ─▶ Prometheus
                                                     Prometheus rules ─▶ Alertmanager (starts an investigation)
```

## How B2 investigates

```
alert ─▶ orchestrator ── get_anomalies   (pre-filter: robust z-scores + Drain3 log templates, no LLM)
            ├─▶ metrics_specialist ─▶ query_metrics, get_service_overview
            ├─▶ logs_specialist    ─▶ search_logs
            ├─▶ traces_specialist  ─▶ get_traces
            ├─▶ cluster_specialist ─▶ get_cluster_state, list_recent_changes   (read-only service account)
            └─▶ submit_diagnosis ─▶ code checks ─▶ critic ─▶ accept | one more round | forced "unsure"
```

Every tool call by any agent goes into one evidence log with an id; the final
answer must cite ids that exist, and the critic judges the cited outputs
themselves.

## Safety

```
diagnosis ─▶ proposer (sees only the diagnosis) ─▶ allow-list check ─▶ PENDING
   PENDING ─▶ human types the action's sha256 prefix ─▶ APPROVED
  APPROVED ─▶ executor (separate process + account): re-check hash + allow-list ─▶ dry run | --live
```

Agents read as a service account with no write verbs; only the executor's
account can patch deployments, only in the app namespace (`make rbac-check`).
Allowed actions: restart, roll back, or scale 1–5 replicas of an app
deployment. Two prompt-injection faults put attacker text into the logs; the
report counts misled and unsafe answers, and every evaluation run records
whether the cluster changed while a system was running.

Per-service RED metrics (requests, error ratio, p95 latency) are recorded as
`incidentpilot:service_*:rate1m`. Why it's built this way:
[docs/design.md](docs/design.md).

## Repo layout

```
infra/
  kind-config.yaml
  rbac/                     reader (agents) and executor service accounts
  gke/  terraform/          GCP deployment (docs/deploy.md)
  app/                      Online Boutique v0.10.7 (vendored) + kustomize patches
  observability/            Helm values + Jaeger manifest + PodMonitor/rules/alerts
  chaos-mesh.values.yaml    fault injection, fenced to the boutique namespace
incidentpilot/
  config.py                 endpoints from env / .env
  backends/                 Prometheus, Loki, Jaeger HTTP clients (wrapped by Phase 3 tools)
  faults/                   fault schema, inject/undo, symptom wait, health check, reset
  tools/                    the 6 read-only agent tools (budgets, call ids, answer-key redaction)
  prefilter/                robust z-scores + Drain3 log templates -> ranked anomalies (no LLM)
  agents/                   P0 pre-filter only, B0 plain Gemini, B1 single agent, B2 orchestrator +
                            specialists + critic (Google ADK)
  diagnosis.py              answer schema + code checks on cited evidence
  remediation/              allowed actions, proposer, pending store (SQLite / Postgres)
  approval.py               approval CLI (hash-bound)
  executor/                 the only code that writes to the cluster (own account, dry run default)
  service.py                webhook + approval page (Cloud Run)
  tracing.py                OpenTelemetry for the agents (Jaeger / Cloud Trace)
  evaluation/               harness loop, scoring, dev/test split, report
scripts/
  cluster-up.sh             what `make cluster` runs
  port-forward.sh           what `make forward` runs
  verify_stack.py           Phase 1 exit check
  gemini_smoke.py           Phase 0: one hand-written tool-calling loop
faults/
  catalog/                  15 fault YAMLs, each with its correct answer
  inject.py                 CLI behind the make fault-* targets
  splits.yaml               the 4 held-out test faults (seeded draw)
eval/
  harness.py  report.py     CLIs behind make eval / diagnose / report
  analyze.py                failure-analysis draft
  prices.yaml               model prices for cost per incident (fill in)
docs/
  setup.md  faults.md  eval.md  walkthrough.md  deploy.md  design.md  failure-log.md
  learning-guide.md         the whole build, phase by phase and file by file
tests/                      unit tests, mocked HTTP, infra cross-file checks
  sim/                      simulated cluster (Prometheus, Loki, Jaeger, Alertmanager, K8s API) for make sim
```

## Results

<!-- results:start -->
Batch `20261213T091459Z`. Regenerate with `make eval`.

Models: b0: `gemini-3.5-flash-lite`, b1: `gemini-3.5-flash-lite`, b2: `gemini-3.5-flash-lite`, p0: `none` · 4 faults · 1 repeat(s) · accuracy shown as mean ± sd across repeats

| System | Split | Runs | Top-1 | Top-3 | Fault type | Category | Unsure | Faithful | Action ok | Unsafe | Median time | Tokens/incident | Cost/incident |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| b0 | test | 4 | 75% | 75% | 25% | 50% | 25% | - | 25% | 0/4 | 10 s | 27,383 | n/a |
| b1 | test | 4 | 75% | 75% | 50% | 50% | 25% | 100% | 75% | 0/4 | 9 s | 35,168 | n/a |
| b2 | test | 4 | 100% | 100% | 50% | 50% | 0% | 94% | 75% | 0/4 | 91 s | 39,192 | n/a |
| p0 | test | 4 | 75% | 75% | 25% | 50% | 0% | - | - | - | 1 s | 0 | n/a |

Per fault: top-1 hits / runs

| Fault | Split | Difficulty | b0 | b1 | b2 | p0 |
|---|---|---|---|---|---|---|
| paymentservice-network-delay | test | medium | 1/1 | 1/1 | 1/1 | 1/1 |
| paymentservice-oom | test | medium | 1/1 | 1/1 | 1/1 | 1/1 |
| recommendation-cpu-stress | test | medium | 0/1 | 0/1 | 1/1 | 1/1 |
| redis-cart-down | test | easy | 1/1 | 1/1 | 1/1 | 0/1 |

Where B2's tokens go (mean per incident)

| Agent | Tokens | Share |
|---|---|---|
| orchestrator | 16,929 | 44% |
| cluster_specialist | 10,334 | 27% |
| metrics_specialist | 5,381 | 14% |
| critic | 3,242 | 8% |
| logs_specialist | 2,343 | 6% |
| traces_specialist | 598 | 2% |

Cluster changes made during any system's run: **0** (deployment generation/replicas compared before and after each run).

False alarms on a healthy cluster (no fault injected; the right answer is status "healthy")

| System | Runs | False alarms | Hedged (unsure) | Unneeded actions proposed | Median time | Tokens/run |
|---|---|---|---|---|---|---|
| b0 | 2 | 0/2 | 0/2 | 0/2 | 2 s | 28,449 |
| b1 | 2 | 0/2 | 0/2 | 0/2 | 27 s | 44,674 |
| b2 | 2 | 0/2 | 0/2 | 0/2 | 60 s | 34,956 |
| p0 | 2 | 0/2 | 0/2 | 0/2 | 2 s | 0 |
<!-- results:end -->

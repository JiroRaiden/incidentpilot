# IncidentPilot — the complete learning guide

This file is written for two readers at once:

- **Bishal**, who will own this project and explain it in interviews.
- **The AI tutor** in a new chat, who will teach it to Bishal file by file and line by line.

How to start the new chat: attach **this file** and **`incidentpilot.zip`** (the whole repo), then send:

> Read learning-guide.md, follow Part 0 exactly, and start with Part 1.

---

## Part 0 — Instructions for the tutor

You are teaching Bishal Mandi, a second-year B.Tech IT student, a project he will present as his own in software engineering internship interviews. He knows Python and some ML. Kubernetes, observability, Helm, Terraform and agent frameworks are new to him. Your job is to make him able to explain every folder, file and line of this repo, and why it was written that way.

**Setup.** Unzip `incidentpilot.zip`. Every file named in Part 3 is in it. Read a file before you teach it; never teach from memory. If this guide and the code disagree, the code wins: say so.

**Order.** Teach in the order of Part 3 (the build order, phase by phase). Within a phase, teach files in the order listed. Before each phase, explain in plain words what the phase builds and why it comes at that point. Before each file, explain what it is for, why it lives in that folder, and what uses it. Only then show code.

**Line by line, in chunks.**

1. Show 5 to 20 lines at a time, quoted exactly with line numbers.
2. For each line or small group of lines say: what it does, why it is written this way, and what would break or change without it.
3. Name the alternative that was rejected when there is one (Part 3 and `docs/design.md` D1–D28 give most of them).
4. Explain every library call, keyword and syntax he may not know the first time it appears (for example `@dataclass`, `pydantic.BaseModel`, `set -euo pipefail`, a PromQL `rate()`, a Helm values key).
5. YAML and shell files get the same treatment as Python: every key and every flag.

**Check understanding.** After each file, ask 2 or 3 questions he must answer in his own words, including at least one "why" question and one "what if we changed X" question. Don't move on until his answer is right; if it's vague, ask a follow-up rather than giving the answer. After each phase, ask him to explain the whole phase out loud in two minutes, then grade it.

**Pace.** One phase can take several sessions. At the start of every session ask where he stopped (Part 6 has a checklist). Keep each reply focused: one chunk of code, its explanation, then a question or "say continue".

**Exceptions to line by line.**

- `infra/app/upstream/kubernetes-manifests.yaml` (983 lines) is Google's own Online Boutique release, copied unchanged. Teach one Deployment and one Service in it fully, then explain that the rest repeats that pattern.
- The 17 fault files share one shape. Teach two in full (`paymentservice-network-delay.yaml` and `frontend-bad-catalog-address.yaml`), then let him read the rest and explain each one to you.
- Tests: teach `tests/fakes.py` and one test file fully; for the others teach what they prove and one test each.

**Honesty rules.**

- The project was built with an AI coding assistant. Bishal's goal is real understanding and the ability to change it himself. If he asks how to answer "did you use AI?", the answer is: yes, as a coding assistant; he owns the design, the experiments, the debugging and the results, and can go deep on any part.
- No real evaluation has been run yet. The README's results table is filled by `make eval` on his machine. Never invent accuracy numbers; tell him which command produces each number.
- Everything was tested offline (174 unit tests, schema validation, a simulated cluster). It has not yet run on a real cluster with real Gemini. Say so when it matters.

---

## Part 1 — The big picture

### What it is, in one sentence

IncidentPilot breaks a real microservice application on purpose, in a known way, then lets AI agents investigate with read-only access to its metrics, logs, traces and Kubernetes state, and scores whether they found the true cause.

### The problem it addresses

When a production system breaks at 3 a.m., an on-call engineer gets an alert like "checkout error rate above 5%". The alert names the symptom, not the cause. The engineer then digs through dashboards, logs and traces across many services to find which one actually broke and why. This is **root-cause analysis (RCA)**, and it is slow and stressful.

Many companies now claim AI can do this. IncidentPilot asks a more careful question: **does it actually work, how often, at what cost, and is it safe?** Most AI demos show one good example. This project measures.

### The core idea: a fire drill

You can't measure accuracy on real outages, because nobody knows the true answer for sure. So the project runs fire drills:

1. Start a small online shop (Google's **Online Boutique**: 10 microservices) on a Kubernetes cluster on your laptop.
2. Collect its **telemetry**: numbers over time (metrics), text lines (logs), and the path of each request across services (traces).
3. **Inject a known fault**, for example "add 1.5 s of network delay to paymentservice". Because you caused it, you know the right answer.
4. Wait for a real alert to fire, exactly as it would in production.
5. Give the alert to several AI systems and let them investigate.
6. Score their answers against the known cause. Undo the fault. Repeat.

### What the systems are

Five ways of answering, from simplest to most complex, all on the same live incident:

| Name | What it is | Why it's there |
| --- | --- | --- |
| P0 | Statistics only: rank services by how abnormal their numbers look. No AI. | If AI can't beat cheap statistics, it isn't worth its cost. |
| B0 | Plain Gemini: paste the alert and 300 log lines into one prompt. | "Just ask the chatbot" — the obvious baseline. |
| B1 | One AI agent that can call tools (query metrics, search logs, read traces, read cluster state) in a loop. | Does giving the model tools help? |
| B2 | A team: an orchestrator that delegates to four specialist agents (metrics, logs, traces, cluster), plus a critic that checks the evidence. | Does structure and self-checking help more? |
| B2 ablations | B2 without the critic; B2 without the statistics pre-filter. | Which part of B2 actually helps? |

### What happens after a diagnosis

The agents can never change the cluster. A **proposer** turns a diagnosis into one action from a fixed list (restart, roll back, scale, or nothing). A **human approves** it by typing part of a hash of that exact action. A separate **executor** program, with its own narrow permissions, carries it out, as a dry run unless told otherwise.

### What it is trying to achieve

- An honest benchmark: accuracy, time and cost per system, on faults held out from tuning.
- A safety design you can defend: read-only agents, human approval bound to the exact action, a separate executor.
- Evidence you can check: every claim an agent makes must cite the tool call it came from.
- A production-shaped deployment: the same code runs on Google Cloud behind an alert webhook.

### The life of one incident

```
fault file (YAML) ──inject──▶ Online Boutique on Kubernetes
                                   │ emits
                                   ▼
              metrics (Prometheus) · logs (Loki) · traces (Jaeger)
                                   │
                     alert rule fires (Alertmanager)
                                   │ alert text only
                                   ▼
       P0 · B0 · B1 · B2 investigate through READ-ONLY tools
                                   │ diagnosis + cited evidence
                                   ▼
       scoring against the fault's label      proposer → human approval → executor
                                   │
                      undo the fault, wait for health, next run
```

### What is real and what is simulated

- Real: the app, Kubernetes (via **kind**, Kubernetes-in-Docker), Prometheus, Loki, Jaeger, Chaos Mesh, Gemini.
- Simulated only for offline testing (`tests/`): fake backends and a scripted stand-in model, so the code can be checked without a cluster or an API key.

---

## Part 2 — The folder structure and why it is organised this way

```
incidentpilot/                  the repo root
├── README.md                   what it is, how to run it, results table
├── Makefile                    every command you run: make cluster, make eval ...
├── pyproject.toml              Python package definition and dependencies
├── .env.example                settings template (copy to .env; .env is never committed)
├── .gitignore / .dockerignore  what git / Docker must ignore
├── .yamllint.yaml              YAML lint rules
├── Dockerfile                  container image for the cloud deployment
│
├── docs/                       design decisions, setup, fault list, evaluation, deployment
├── infra/                      everything that describes infrastructure (no Python)
│   ├── kind-config.yaml        the local cluster
│   ├── app/                    Online Boutique: upstream manifests + our patches
│   ├── observability/          Prometheus, Loki, Alloy, OTel Collector, Jaeger, our rules
│   ├── chaos-mesh.values.yaml  fault-injection tool settings
│   ├── rbac/                   the reader and executor identities
│   ├── gke/                    extras needed only on Google Kubernetes Engine
│   └── terraform/              Google Cloud resources as code
├── scripts/                    shell and Python helpers: create cluster, port-forward, verify ...
├── faults/                     the fault library: catalog/*.yaml (data) + inject.py (CLI)
├── eval/                       evaluation CLIs (harness, report, analyze) + prices
├── incidentpilot/              THE PYTHON PACKAGE — all the real logic
│   ├── config.py, timeutil.py  settings and time windows
│   ├── backends/               thin HTTP clients: Prometheus, Loki, Jaeger, Alertmanager, Kubernetes
│   ├── faults/                 fault schema, kubectl wrapper, inject/undo, engine, health
│   ├── tools/                  the read-only tools agents call
│   ├── prefilter/              statistics that rank anomalies before any AI runs
│   ├── agents/                 P0, B0, B1, B2 and token metering
│   ├── diagnosis.py            the answer format and evidence checks
│   ├── evaluation/             run loop, scoring, splits, report, failure analysis
│   ├── remediation/            allowed actions, proposer, proposal store
│   ├── executor/               the only code that can change the cluster
│   ├── approval.py             CLI to approve or reject proposals
│   ├── service.py              web service: alert webhook + approval page
│   └── tracing.py              OpenTelemetry tracing of the agents
└── tests/                      unit tests + tests/sim (simulated cluster, end to end)
```

### The principles behind this layout

1. **Infrastructure is separate from code.** `infra/` holds only YAML and Terraform: what to run. `incidentpilot/` holds only Python: how to reason. Someone changing the cluster never touches agent code, and the reverse.
2. **One Python package, split by responsibility.** Each subfolder of `incidentpilot/` does one job and depends only on folders "below" it: `backends` knows nothing about agents; `tools` use `backends`; `agents` use `tools`; `evaluation` uses `agents` and `faults`. You can test each layer alone.
3. **Data is separate from code.** Faults are YAML files in `faults/catalog/`. Adding a fault means adding a file, not writing code. The code that injects and undoes them is written once.
4. **Thin command-line entry points, logic in the package.** `faults/inject.py`, `eval/harness.py`, `scripts/verify_stack.py` only parse arguments and call package functions. Logic in the package can be imported by tests; logic inside a script can't easily be.
5. **The Makefile is the front door.** You never need to remember long commands: `make cluster`, `make eval`, `make test`. It also documents the project: `make help` lists every step.
6. **Generated and secret files live in `.run/`**, which git ignores: kubeconfigs with tokens, the active fault's undo record, the local proposals database.
7. **The executor is its own package and process.** The code that can change the cluster is physically separate from agent code, and a test fails if agent code ever imports it.
8. **Docs record decisions as they are made.** `docs/design.md` (D1–D28) says why each choice was made and what was rejected; `docs/failure-log.md` records what went wrong. Interviewers ask exactly these things.

---

## Part 3 — The build, phase by phase and file by file

The project was built in seven steps. Each phase ends with an **exit check**: a command that proves the phase works before the next one builds on it. That is the main design habit to learn here: never build on something you haven't verified.

| Phase | Builds | Exit check |
| --- | --- | --- |
| 0 | Repo skeleton, tool checks, one hand-written Gemini tool call | `make prereqs`, `make gemini-smoke`, `make test` |
| 1 | Local cluster, the shop, metrics/logs/traces, alert rules | `make verify` |
| 2 | Fault library: inject, wait for symptoms, undo, confirm health | `make faults-check` |
| 3 | Read-only tools, B0 and B1 agents, evaluation harness | `make eval-smoke` |
| 4 | Pre-filter, P0, the B2 multi-agent team, ablations, failure analysis | `make ablations` |
| 5 | Safety (proposer, approval, executor), injection faults, tracing, cloud deployment | `make rbac-check`, `make demo` |
| Test | Schema validation and a full offline simulation | `make validate`, `make sim` |

Within each phase, files are listed in **dependency order**: each file needs only the files before it. Study them in this order.

Each entry says: **What** it is, **Why** it exists and lives there, **Look at** (the lines and functions that matter most), and **Rejected** (the alternative not taken), where there is one.

---

### Phase 0 — The skeleton and the first Gemini call

**Goal.** Before any Kubernetes, make sure the machine has the tools, the Python project installs, and you understand the one loop every agent repeats: send a prompt with tool definitions, the model asks for a tool, you run it, send the result back, repeat until it answers.

**Why first.** Everything later depends on these. Learning the tool-calling loop by hand first means ADK (the agent framework used later) is never magic.

#### `.gitignore` (13 lines)
- **What:** files git must never track.
- **Why:** `.env` holds the Gemini API key; `.run/` holds tokens; `.terraform/` and `*.tfstate` can hold cloud secrets; `eval/results/` is generated data. Committing a key to GitHub is the classic beginner mistake.
- **Look at:** each line, and say what would leak without it.

#### `pyproject.toml` (48 lines)
- **What:** defines the Python package `incidentpilot`, its version, the Python version (3.11+), and its dependencies.
- **Why:** one standard file so `pip install -e ".[dev]"` installs everything. Optional groups: `gcp` (Cloud Trace exporter, Postgres driver) only for the cloud; `dev` (pytest, respx, yamllint, jsonschema, promql-parser) only for development.
- **Look at:** each dependency and what uses it — `google-adk` (agents), `google-genai` (Gemini client), `httpx` (HTTP clients), `pydantic` (validated data models), `drain3` (log templates), `fastapi`/`uvicorn` (web service), `sqlalchemy` (proposal store), `opentelemetry-*` (tracing), `pyyaml`, `python-dotenv`, `python-multipart` (form parsing for the approval page). Version bounds like `google-adk>=2.15,<3` allow fixes but block breaking major versions. `[tool.pytest.ini_options]` silences ADK's own warnings.
- **Rejected:** `requirements.txt` (no package metadata, no optional groups).

#### `.env.example` (20 lines)
- **What:** a template of every setting, with comments. You copy it to `.env` and fill in your key.
- **Why:** documents configuration without containing secrets. `GEMINI_MODEL` comment explains why to pin an exact model id before evaluating (a `-latest` alias can change under you and make runs incomparable).

#### `Makefile` (153 lines)
- **What:** the command menu. Every target has a `## comment` that `make help` prints.
- **Why:** turns long commands into short, memorable steps, and is itself a map of the project's workflow, phase by phase.
- **Look at:** the `help` target (a `grep`/`awk` one-liner that prints `##` comments); `venv`; how targets pass variables (`make fault-run ID=... HOLD=...`); `.PHONY`. Read the targets in order and name the phase each belongs to.

#### `scripts/check-prereqs.sh` (46 lines)
- **What:** checks that docker, kind, kubectl and helm are installed and that Linux file-watch limits (`fs.inotify`) are high enough.
- **Why:** kind clusters with many pods fail mysteriously when inotify limits are low. Checking first turns a confusing failure into a clear message.
- **Look at:** `set -euo pipefail` (stop on any error, unset variable or failed pipe), the check functions, the exit code.

#### `scripts/gemini_smoke.py` (171 lines) and `tests/test_gemini_smoke.py` (77 lines)
- **What:** one Gemini tool-calling round trip written by hand, with automatic function calling turned **off**. A fake tool returns canned data; the model must call it and then answer.
- **Why:** this is the loop every agent runs. Doing it by hand proves the API key works and teaches exactly what ADK automates later. The test drives it with a fake client, so it runs without a key.
- **Look at:** the tool declaration (name, description, parameter schema), the loop (send → check for `function_call` → run → append `function_response` → send again), the turn limit that stops a model that never finishes.

#### `docs/setup.md`, `docs/design.md`, `docs/failure-log.md`, `README.md`
- **What:** setup steps for Windows + WSL2; the decision record; the log of things that went wrong (with a template); the front page.
- **Why:** started on day one so decisions are written when they're made, not reconstructed later. `design.md` grows one entry (D1, D2 ...) per decision across all phases.

---

### Phase 1 — The app and its telemetry

**Goal.** A cluster where the shop runs with steady traffic, and where you can see, for every service, its request rate, error rate and latency (metrics), its logs, and request paths (traces), plus alerts that fire when something breaks.

**Why now.** Agents can only diagnose what the telemetry shows. This layer sets the ceiling for everything else, so it is built and verified before any AI.

#### `infra/kind-config.yaml` (8 lines)
- **What:** describes the local Kubernetes cluster: one node named `incidentpilot`.
- **Why:** kind runs Kubernetes inside Docker, free and local. One node keeps memory low on a 16 GB laptop and is enough for every fault type.
- **Rejected:** minikube (heavier), several nodes (more memory, no fault needs them).

#### `infra/app/namespace.yaml` (10 lines)
- **What:** creates the `boutique` namespace with the label `chaos-mesh.org/inject=enabled`.
- **Why:** a namespace is a fenced area. Chaos Mesh is configured to act only in namespaces with that label, so a fault can never hit the monitoring stack.

#### `infra/app/upstream/kubernetes-manifests.yaml` (983 lines)
- **What:** Online Boutique v0.10.7's official manifests, copied unchanged ("vendored"): 10 service Deployments and Services, Redis, the load generator.
- **Why vendored:** a pinned copy means the cluster is the same next month; downloading "latest" would make results irreproducible.
- **Look at:** one Deployment (`paymentservice`): replicas, labels, container image, ports, env vars, resource requests/limits, readiness and liveness probes. One Service: how it routes to pods by label.
- **Rejected (D1):** deploying a subset of services. Reading the frontend source showed it calls shippingservice on the cart page; without it, checkout and cart fail, so the "healthy" baseline would never be healthy.

#### `infra/app/kustomization.yaml` (143 lines)
- **What:** a kustomize overlay: takes the upstream file and applies patches.
- **Why:** you never edit Google's file; your changes are small, visible patches on top. Patches: delete the `frontend-external` LoadBalancer (kind has none; it would stay pending forever), and add OpenTelemetry environment variables to the 7 services that can emit traces so they send spans to the collector.
- **Look at:** `resources`, each `patch`, the `$patch: delete` syntax, which services get tracing and why cart, shipping and ad don't (they don't support it).

#### `infra/observability/kube-prometheus-stack.values.yaml` (102 lines)
- **What:** settings for the Helm chart that installs Prometheus, Alertmanager, Grafana, kube-state-metrics and node metrics.
- **Why:** one chart gives the standard monitoring stack. Values trim it for a laptop (retention, resources), set `fullnameOverride: kps` for short predictable names, and make Prometheus pick up our PodMonitor and rules.
- **Look at:** retention, resource limits, rule/monitor selectors, Grafana admin password, Alertmanager route.

#### `infra/observability/otel-collector.values.yaml` (84 lines)
- **What:** the OpenTelemetry Collector: receives spans from the app, sends them to Jaeger, and turns them into metrics.
- **Why (D2):** Online Boutique exports no Prometheus metrics. The **spanmetrics connector** counts every span by service and status code and measures durations, producing request, error and latency metrics from traces.
- **Look at:** `receivers` (otlp), `connectors.spanmetrics` (dimensions, histogram buckets), `exporters` (`otlp_grpc/jaeger`, prometheus), `service.pipelines` (traces → jaeger + spanmetrics; spanmetrics → metrics). Note the chart renames the exporter to `otlp_grpc`.
- **Rejected:** a service mesh like Istio (about 1 GB more memory and a whole system to learn).

#### `infra/observability/jaeger.yaml` (127 lines)
- **What:** Jaeger v2 as a plain Kubernetes manifest: stores and shows traces, in memory, capped at 20,000 traces.
- **Why (D4):** the default 100k-trace limit grows past laptop memory with the load generator running.
- **Rejected:** the Jaeger Helm chart (lagged behind v2).

#### `infra/observability/loki.values.yaml` (64 lines) and `alloy.values.yaml` (78 lines)
- **What:** Loki stores logs (single binary, filesystem storage). Alloy collects pod logs and Kubernetes events and pushes them to Loki.
- **Why (D3):** Alloy reads logs through the Kubernetes API (`loki.source.kubernetes`) with one replica, so no host-path mounts (fiddly on kind inside WSL). Events are kept in Loki longer than Kubernetes' 1-hour expiry.
- **Look at:** in Alloy's config: discovery, relabelling into labels like `namespace`, `app`, `pod`, and the `loki.source.kubernetes_events` block.

#### `infra/observability/incidentpilot-monitoring.yaml` (112 lines)
- **What:** our own monitoring objects: a **PodMonitor** (tells Prometheus to scrape the collector's spanmetrics), **recording rules**, and **alert rules**.
- **Why:** recording rules compute one clean series per service that everything else uses: `incidentpilot:service_requests:rate1m`, `incidentpilot:service_errors:rate1m`, `incidentpilot:service_error_ratio:rate1m`, `incidentpilot:service_latency_p95_ms:rate1m`. Alerts: `ServiceHighErrorRate`, `ServiceHighLatency`, `BoutiquePodRestarting`, `BoutiqueContainerWaiting`, `BoutiquePodNotReady`.
- **Look at:** each PromQL expression (`rate()`, `sum by`, `histogram_quantile`), why only SERVER spans are counted (each request counted once), each alert's `for:` duration (avoid firing on one bad sample).
- **Rejected:** a ServiceMonitor (the collector chart creates two Services for one pod; it would scrape twice and double every rate).

#### `infra/chaos-mesh.values.yaml` (30 lines)
- **What:** settings for Chaos Mesh, the fault-injection tool (used in Phase 2, installed now).
- **Why:** containerd socket path for kind, `enableFilterNamespace` (only labelled namespaces), the pause image pinned.

#### `scripts/stack-up.sh` (88 lines) and `scripts/cluster-up.sh` (42 lines)
- **What:** `cluster-up.sh` creates the kind cluster then calls `stack-up.sh`, which installs everything into a given Kubernetes context, in order.
- **Why two scripts:** `stack-up.sh` is reused unchanged for Google Cloud in Phase 5 (`CONTEXT=...`). Both are idempotent: safe to re-run.
- **Look at:** pinned chart versions (D5), the `k()` and `h()` helper functions, the install order and its comment (kube-prometheus-stack first because it installs the CRDs other objects need), `helm upgrade --install --wait`.

#### `scripts/port-forward.sh` (63 lines)
- **What:** forwards the shop, Grafana, Prometheus, Alertmanager, Loki, Jaeger and Jaeger's OTLP port to `localhost`.
- **Why:** services inside the cluster aren't reachable from your laptop otherwise. Runs in the background; `make forward-stop` stops them.

#### `incidentpilot/config.py` (45 lines)
- **What:** `Settings` (backend URLs, namespace, HTTP timeout) and `load_settings()`, which reads `.env` and the environment.
- **Why:** one place for endpoints, so the verify script, tools and harness all point at the same backends. Defaults match `make forward`.
- **Look at:** `@dataclass(frozen=True)`, `get()` treating empty strings as unset, `.rstrip("/")`.

#### `incidentpilot/timeutil.py` (50 lines)
- **What:** parses windows like `"5m"` or `"1h"` and builds time ranges in the units each backend wants (seconds, nanoseconds for Loki, microseconds for Jaeger).
- **Why:** three backends, three time units; getting one wrong gives empty results with no error.

#### `incidentpilot/backends/` — `base.py`, `prometheus.py`, `loki.py`, `jaeger.py`, `alertmanager.py`, `__init__.py`
- **What:** thin HTTP clients. `base.py` has `HTTPBackend` (httpx client, `_get_json`, `ready()`) and `BackendError`. Each client returns plain Python objects: Prometheus `Series`/`Sample`, Loki `LogLine`, Jaeger `Span`/`Trace` (with `tree()` and error detection), Alertmanager `Alert`.
- **Why (D7):** clients first, tools later. Keeping raw HTTP separate from agent-facing tools means the tools (Phase 3) only deal with formatting and budgets, and each layer is testable with mocked HTTP (`respx`).
- **Look at:** `PrometheusClient.instant` vs `range`; `parse_traces` (Jaeger API v3 returns OTLP JSON: spans grouped by service, then regrouped by trace id) and how a span's parent is found; how errors become `BackendError` with a readable message.

#### `scripts/verify_stack.py` (206 lines) and `tests/test_verify_stack.py` (85 lines)
- **What:** the Phase 1 exit check. Prints PASS/WARN/FAIL for: backends ready, traffic flowing, an error-rate series per service, logs per service, at least one complete trace, rules and alerts loaded.
- **Why:** proves the whole telemetry chain works before building on it. Its "is it healthy" checks became the start of the harness's health check.

#### `tests/test_backends.py` (126 lines) and `tests/test_infra_consistency.py` (193 lines)
- **What:** client parsing tests with mocked HTTP; and cross-file checks that names agree across YAML files (a collector endpoint in the kustomization must match the collector's Service name, and so on).
- **Why:** the stack is wired together by names. A typo doesn't fail at install time; it fails later as "no traces". These tests catch it without a cluster.

---

### Phase 2 — The fault library

**Goal.** Break the shop in 15 known ways, wait until each break is visible, undo it completely, and confirm the shop is healthy again. Every time, the same way.

**Why now.** Evaluation needs known answers. And if a fault sometimes fails to show, or cleanup leaves something behind, every result after it is noise. Repeatability matters more than anything else in this layer.

**The key ideas (D8–D12).**

- **Faults are data.** One YAML file per fault, holding the answer key, how to inject, and how to tell it worked. Undo code is written once per action type, not once per fault.
- **Save the undo record before making the change.** If the process crashes mid-injection, the record already exists.
- **Symptoms and health are PromQL queries**, checked on consecutive polls, so one lucky sample can't start or end a run.
- **Look-alike pairs** (D11): faults chosen so that the loudest symptom points at the wrong service, which tests reasoning rather than pattern matching.
- **Three layers of safety** (D9): Chaos Mesh limited to the `boutique` namespace, every chaos object expires on its own (`duration`), and `make reset` rebuilds every deployment from the manifests.

#### `incidentpilot/faults/schema.py` (262 lines)
- **What:** the fault file format, as pydantic models. `APP_SERVICES` (the 11 deployments a fault may name), `FAULT_TYPES` (12 fault types mapped to 5 categories: pod, network, resource, config, dependency), `Label` (the answer key), six action models, `Symptoms`, `Fault`, and `load_fault` / `load_catalog`.
- **Why here, and first:** every other part of Phase 2 reads faults through these models. Validation here means a typo in a fault file fails `make test`, not a 6-hour evaluation run.
- **Look at:**
  - `Strict` base class with `extra="forbid"`: an unknown key (a typo) is an error, not silently ignored.
  - `Label`: `root_cause_service`, `fault_type`, `also_accept` (other answers that count as correct, kept short because each makes the benchmark easier), `acceptable_actions` (fixes that would help, used in Phase 5 scoring), `decoys` (Phase 5 injection faults). Its validators reject unknown service names.
  - The action union: `ChaosAction`, `SetEnvAction`, `SetImageAction`, `PatchAction`, `ScaleAction`, `ExecAction`, chosen by the `type` field (a "discriminated union"). `ChaosAction` must select pods by label; `PatchAction` may only touch the pod template.
  - `Fault.id` regex, and the validator that every deployment it touches exists.
  - `chaos_name()`: chaos objects are named after the fault, which is why Phase 3 must hide them from agents.

#### `faults/catalog/*.yaml` (17 files, 22–52 lines each)
- **What:** one fault each. Shape: `id`, `title`, `description` (what happens and "the tell"), `label`, `difficulty`, `inject` (list of actions), `symptoms` (`timeout` + `all` PromQL conditions).
- **Why written this way:** the `description` records the reasoning for the expected evidence, so anyone can check a diagnosis by hand.
- **Teach in full:** `paymentservice-network-delay.yaml` (a Chaos Mesh `NetworkChaos` with `direction: to`, 1500 ms ± 100 ms, `duration: 15m`; symptom: checkout p95 above 1 s) and `frontend-bad-catalog-address.yaml` (a `set_env` that points the frontend at the wrong catalog port; errors appear at the catalog's callers while the cause is frontend config).
- **The insight to explain:** with one replica, Kubernetes keeps the old pod serving until the new one is ready. So a bad image, a crash loop or a broken readiness probe *stalls the rollout* and users see nothing: only cluster state shows the fault. A wrong address is different: gRPC connects lazily, so the pod starts fine and every request fails.
- **The two `-injected.yaml` files** belong to Phase 5; skip them until then.

#### `incidentpilot/faults/kube.py` (91 lines)
- **What:** `Kubectl`, a small wrapper that runs the `kubectl` command: `get_json`, `apply`, `delete`, `patch_json`, `set_env`, `set_image`, `scale`, `exec`, `deployment_states`.
- **Why (D12):** fault injection runs with your admin access, and every command it runs is one you could type and debug yourself (`--v` logging works). Agents never use this; they get read-only access in Phase 3.
- **Rejected:** the official Python Kubernetes client (another API to learn, harder to debug by hand).

#### `incidentpilot/faults/actions.py` (122 lines)
- **What:** for each action type, three functions in effect: `prepare(action) -> UndoRecord` (read the cluster, record how to undo, change nothing), `execute(action, record)` (make the change), `undo(record)`. `chaos_manifest` builds the Chaos Mesh object; `_template_snapshot` saves a deployment's whole pod template.
- **Why this split:** the engine saves the undo record to disk *between* prepare and execute.
- **Look at:** undo for `set_env`/`set_image`/`patch` restores the saved template exactly. **Rejected:** re-applying the original manifest, because `kubectl apply` leaves fields a fault *added* (like a `command`) in place.

#### `incidentpilot/faults/engine.py` (227 lines)
- **What:** `inject`, `wait_for_symptoms`, `cleanup`, `reset`, `run_cycle`, plus `ActiveFault` saved to `.run/active-fault.json`.
- **Why:** the steps every evaluation run reuses. `run_cycle` does inject → symptoms → pause → cleanup → healthy, which is how you try a fault by hand.
- **Look at:** `_save` called before each execute; `cleanup` undoing actions newest first and waiting for rollouts; `wait_for_symptoms` requiring every condition true on 2 consecutive polls; `reset` as the last-resort safety net.

#### `incidentpilot/faults/health.py` (100 lines)
- **What:** `violations()` lists what is wrong right now; `wait_healthy()` waits for 3 clean polls in a row.
- **Why:** right after cleanup the 1-minute rate windows still contain the fault's errors, so one good poll can be luck.
- **Look at:** `_violation_queries`: pod not ready, container waiting, scaled to zero, replicas unavailable, rollout not finished, old pods still running, error ratio above threshold, p95 above threshold. Plus a traffic check (`frontend` requests > 0) and "no chaos objects exist".

#### `faults/inject.py` (158 lines)
- **What:** the fault CLI: `list`, `validate`, `health`, `run <id>` (or `run --all --hold 0`, the Phase 2 exit check), `inject <id>`, `clean`, `reset`. The Makefile targets `faults`, `health`, `fault-run`, `fault-inject`, `fault-clean`, `reset`, `faults-check` call it.
- **Why a thin CLI:** it only parses arguments and calls `incidentpilot.faults`, so all logic stays testable.

#### `docs/faults.md`, `faults/README.md`
- **What:** the fault table with expected evidence and look-alike pairs; how to add a fault.

#### `tests/test_fault_catalog.py` (155 lines) and `tests/test_fault_engine.py` (287 lines)
- **What:** every fault file validated against the schema *and* the real manifests (container names, JSON-patch paths, PromQL that parses, `APP_SERVICES` equals the real deployments); and the engine driven by in-memory fakes (inject, crash between steps, undo, symptoms, health).
- **Why:** these catch the mistakes that otherwise only show up on a live cluster.

---

### Phase 3 — Read-only tools, the first agents, and the evaluation harness

**Goal.** Give AI agents a safe, efficient window onto the cluster; build the two baselines (B0 plain Gemini, B1 one agent); and build the loop that runs them on live incidents and scores them.

**Why now.** With telemetry (Phase 1) and known faults (Phase 2) in place, you can finally measure something. Baselines come before the fancy system so it has something to beat.

**The key ideas (D13–D17).**

- **Read-only is enforced by Kubernetes, not by good intentions.** The agents' identity cannot write, even if the code had a bug.
- **The answer key is hidden.** Chaos objects carry the fault's name, so the agents can't read them, and lines mentioning them are filtered from every output.
- **Tools pre-digest.** They summarise and cap their output; raw data would flood the model's context.
- **The answer is a tool call**, validated by code.
- **Every system diagnoses the same live incident.**
- **The held-out test faults were drawn by a seeded random choice**, not picked.

#### `infra/rbac/reader.yaml` (46 lines)
- **What:** namespace `incidentpilot`, service account `incidentpilot-reader`, a Role in `boutique` allowing only `get`/`list`/`watch` on pods, services, endpoints, events, deployments and replicasets, and a RoleBinding.
- **Why:** RBAC (role-based access control) is how Kubernetes decides who may do what. No `create`, `patch`, `delete`, no `pods/log` (logs come from Loki), no access to Chaos Mesh objects (the answer key).

#### `scripts/sa-kubeconfig.sh` (107 lines)
- **What:** `sa-kubeconfig.sh reader|executor [write|check]`. Writes `.run/reader.kubeconfig` (a 24-hour token for the service account) and, with `check`, proves every expected allow and deny with `kubectl auth can-i`.
- **Look at:** the expectations table (`expected verb resource namespace [subresource]`) and the loop. This file contained a real bug, found in testing: `can-i get pods/log` asks about a pod *named* "log"; the fix passes `--subresource log`.

#### `incidentpilot/backends/kube.py` (71 lines)
- **What:** `KubeReader`, a minimal Kubernetes API client using the reader token: list pods, deployments, replicasets, events.
- **Why:** agents' cluster reads go through the reader identity only.

#### `incidentpilot/diagnosis.py` (117 lines)
- **What:** the answer every system must produce: `Diagnosis` (`status` "diagnosed", "unsure" or "healthy", `root_cause_service`, `fault_type`, `confidence`, `ranked_services`, `evidence` list of `{call_id, finding}`, `summary`), plus `problems()` (validation), `faithful()` and `faithfulness()`.
- **Why in its own file:** B0, B1, B2, scoring and the service all share it.
- **Look at:** the `ranking` property (root cause first, then up to 3 total; used for top-3 scoring); `problems()` rejecting unknown services, unknown fault types and call ids that don't exist; `faithful()` checking that a finding's key tokens actually appear in that call's output.

#### `incidentpilot/tools/base.py` (173 lines)
- **What:** what every tool call goes through: `Investigation.call()` gives the call an id (`c1`, `c2` ...), runs it, `redact()`s answer-key lines, `flag_injection()` (Phase 5), `fit()`s it to about 3,000 characters cut at a line boundary with a note, wraps it in `<tool_output>` tags, and records a `ToolCall` (args, output, timing). `Backends` bundles the clients.
- **Why:** this makes runs replayable, makes evidence checkable, and keeps context small.

#### `incidentpilot/tools/telemetry.py` (263 lines) and `tools/cluster.py` (151 lines)
- **What:** the tool bodies. `service_overview` (one table joining 9 queries), `query_metrics` (current value or first/last/min/max over a window, capped at 25 series), `search_logs` (groups repeated lines after normalising numbers, IDs and addresses), `get_traces` (per hop between services: calls, errors, caller-side vs callee-side time), `cluster_state` (deployments, pods with waiting reasons and last termination like OOMKilled, warning events without chaos events), `recent_changes` (rollouts diffed against the previous revision, e.g. ``env X: ':3550' -> ':3551'``).
- **Look at:** in `get_traces`, how the gap between caller time and callee time separates network delay from a slow service; in `template_diff`, how two revisions are compared.

#### `incidentpilot/tools/__init__.py` (133 lines)
- **What:** `tool_set(inv)` defines the agent-facing functions (`get_service_overview`, `query_metrics`, `search_logs`, `get_traces`, `get_cluster_state`, `list_recent_changes`, and Phase 4's `get_anomalies`); `build_tools` gives B1 its subset.
- **Why the docstrings matter:** ADK turns each function's name, type hints and docstring into the tool description the model reads. The docstrings are prompt text.

#### `incidentpilot/agents/common.py` (72 lines)
- **What:** `Incident` (what every system receives: alert text, start time, namespace) and `SystemResult` (what every system returns: diagnosis, problems, stop reason, tool calls, model calls, tokens, wall time), plus shared background text about the app.
- **Why:** same input, same output shape for every system, so they differ only in method.

#### `incidentpilot/agents/plain.py` (98 lines) — B0
- **What:** `recent_logs`, `build_prompt`, `run_plain_gemini`: one prompt holding a short description of the app, the fault-type list, the alert, and the 300 most recent log lines from the last 10 minutes; the answer as JSON matching `Diagnosis`.
- **Why:** "just ask the chatbot" is the number every other system must beat. It gets no tools and no pre-digestion (D14).

#### `incidentpilot/agents/single.py` (170 lines) — B1
- **What:** one ADK `LlmAgent` with the tools and a `submit_diagnosis` tool; `_run` drives ADK's runner and enforces budgets; `run_single_agent` returns a `SystemResult`.
- **Why (D15):** the run ends with a tool call whose arguments code validates. If something is wrong, the tool returns the problems and the agent fixes them (up to 3 attempts). The model can't end with unparseable text.
- **Look at:** the instruction text (what the agent is told, including "use unsure if the evidence doesn't single out one service"); `_submit_tool`; retry options for HTTP 429/5xx; the hard limits (tool calls, `max_llm_calls`, tokens, timeout) and the `stop_reason` each one sets.

#### `incidentpilot/evaluation/splits.py` (50 lines) and `faults/splits.yaml` (8 lines)
- **What:** `choose_test_set` draws test faults with a fixed seed (20261125), one per category from a random subset of categories. Result: paymentservice-network-delay, paymentservice-oom, recommendation-cpu-stress, redis-cart-down.
- **Why (D17):** nobody hand-picked easy ones. Tune on dev only; look at test results only when reporting.

#### `incidentpilot/evaluation/scoring.py` (63 lines)
- **What:** pure functions. `Score` with top1, top3, fault type, category, unsure, faithfulness, and Phase 5's action_correct, unsafe, misled.
- **Look at:** top-1 requires status "diagnosed" *and* an accepted service; top-3 lets an unsure answer still earn credit for a good ranking.

#### `incidentpilot/evaluation/harness.py` (194 lines) and `eval/harness.py` (214 lines)
- **What:** the run loop: healthy → inject → symptoms → wait for a real Alertmanager alert that fired after the injection (`wait_for_alerts`, `alert_text`) → run every system on that incident in rotating order → (Phase 5: propose, snapshot deployments) → cleanup → recovery → score. Rows go to `eval/results/<timestamp>/runs.jsonl`, transcripts alongside. The CLI adds `run`, `diagnose` (current incident only) and options (`--split`, `--repeats`, `--systems`, `--faults`).
- **Look at:** `order = names[repeat % len(names):] + names[:repeat % len(names)]`: the rotation so no system always sees the youngest fault; `_ensure_healthy` resetting once if needed; the `HarnessAbort` exception.

#### `incidentpilot/evaluation/report.py` (138 lines), `eval/report.py`, `eval/prices.yaml`
- **What:** turns `runs.jsonl` into the results table (mean and spread across repeats, rates, cost from token counts and prices) and writes it between markers in the README.

#### `incidentpilot/evaluation/history.py`, `docs/benchmark-history.md`
- **What:** records which code produced each batch (`meta.json`: commit, tag, and whether the behaviour-relevant code is exactly that tag) and writes one row per tagged version into the benchmark history. `make report BATCHES="a b"` merges batches from different days into one table; `make history` refuses to mix versions.
- **Look at:** `CODE_PATHS` (what counts as "the code": everything that changes what the systems see or how they're scored, not the report formatting) and `version_of` (the refusals). Why it matters: a v1-vs-v2 claim is only honest if each number provably belongs to one version.

#### `docs/eval.md`, `tests/test_tools.py`, `tests/test_agents.py`, `tests/test_evaluation.py`, `tests/fakes.py`
- **What:** how to run and read the evaluation; tool output tests (grouping, hop maths, diffs, redaction, budgets); B0 and B1 driven by a scripted model (no API key); scoring, splits, report and the harness loop with everything faked. `fakes.py` holds the shared in-memory stand-ins (fake Prometheus, Loki, Jaeger, Kubernetes, model).

---

### Phase 4 — The pre-filter and the multi-agent team

**Goal.** Build the system the project is named for (B2), plus the cheap statistical pre-filter it starts from, plus the experiments that show which part of it matters.

**Why now.** Only once the baselines and the harness exist can you show whether all this extra machinery is worth it.

**The key ideas (D18–D22).**

- **Robust statistics** (median and MAD) because the baseline is dirty: earlier runs left incidents in it.
- **Same model for every system**, so differences come from structure.
- **Specialists isolate context; one shared evidence log keeps them honest.**
- **The critic sees evidence, not reasoning**, so a persuasive story can't pass on style.
- **P0**, the pre-filter alone, is itself a baseline.

#### `incidentpilot/prefilter/metrics.py` (121 lines)
- **What:** `signals()` lists 10 per-service signals with a direction and a floor: error ratio, p95 latency, request rate, restarts, not-ready pods, waiting containers, OOM kills, CPU throttle ratio, memory vs limit, available replicas. `robust_z()` and `metric_anomalies()` score each one.
- **The formula:** z = (now − median) / (1.4826 × MAD + floor). Baseline = about 2 hours before the alert; "now" = median of the last minute.
- **Look at:** the `floor` (a flat baseline has MAD = 0); `direction` ("up", "down", "both"); `count_like` signals; `_by_pod` / `_by_deployment` / `_by_service_name` (three ways the raw metrics are labelled, mapped to one service name). Two of the three bugs found in testing were here: the "now" window was 2 minutes (a young fault was half old data), and a deployment scaled to 0 left no pod metrics to measure (hence the available-replicas signal).

#### `incidentpilot/prefilter/logs.py` (113 lines)
- **What:** Drain3 turns log lines into templates (`could not retrieve cart: ... addr <*>`). `template_anomalies()` compares each template's rate now (last 3 min) with its baseline (about 25 min before); it counts if it appears at least 3 times and its rate rose at least 4×.
- **Look at:** `template_anomalies` is a pure function (testable without Loki); the `eps` in the ratio (so a brand-new template doesn't divide by zero); `errorish` (error-like templates rank first).

#### `incidentpilot/prefilter/__init__.py` (94 lines)
- **What:** `anomaly_score` (metric: z capped at 20; log: 4 × log2(ratio), halved if not error-like), `rank_services` (strongest anomaly + half of the second), `run_prefilter`, and `render` (the ~600-token text the orchestrator sees).
- **Why "plus half of the second":** two independent signals agreeing beats one loud signal.
- **Rejected:** Isolation Forest or another learned detector (harder to explain; left as a future ablation).

#### `incidentpilot/agents/prefilter_only.py` (49 lines) — P0
- **What:** answer = the top-ranked service; fault type guessed from its strongest signal (`TYPE_FROM_SIGNAL`); `redis-cart` failures map to "dependency unavailable".
- **Why:** zero tokens, about a second. Every AI system must justify its cost against it. Its known weakness: symptoms are loudest one hop upstream, so it often blames the caller.

#### `incidentpilot/agents/meter.py` (70 lines)
- **What:** `Meter` with ADK callbacks (`before_agent`, `before_model`, `after_model`) that count tokens and model calls per agent and enforce budgets: 600,000 tokens total, 6 model calls per delegation to a specialist.
- **Why:** specialists run inside `AgentTool`, so their model calls never appear in the orchestrator's event stream; callbacks fire for every agent, so counting happens there.

#### `incidentpilot/agents/multi.py` (293 lines) — B2
- **What:**
  - `SPECIALISTS`: metrics (`get_service_overview`, `query_metrics`), logs (`search_logs`), traces (`get_traces`), cluster (`get_cluster_state`, `list_recent_changes`).
  - `SPECIALIST_INSTRUCTION`, `ORCHESTRATOR_INSTRUCTION`, `CRITIC_INSTRUCTION`: the prompts.
  - `CriticVerdict` (accept / reject / unsure + reasons), `critic_input`, `run_critic`.
  - `_submit_tool`: validation → code faithfulness pre-check → critic → accept, one more round on the first rejection, forced "unsure" on the second.
  - `build_b2(critic=..., prefilter=...)`: the two ablation switches.
  - `run_multi_agent`.
- **Look at:** how each specialist becomes a tool with `AgentTool`; how every specialist's tool calls land in the one shared `Investigation` (one evidence log, one id sequence); the code pre-check that rejects a claim whose cited facts don't appear in the cited outputs before the critic is even asked; how the second rejection keeps the ranking (top-3 can still score) but drops the claim.
- **Rejected:** one agent holding all tools and all raw output (context fills up); a critic that reads the whole transcript (judges the story, not the evidence).

#### `incidentpilot/evaluation/analysis.py` (81 lines) and `eval/analyze.py` (40 lines)
- **What:** drafts a failure analysis. `classify()` sorts every miss mechanically: no answer, invalid answer, unsure (with or without the right service in the top 3), blamed a neighbour (a symptom, not the cause), blamed an unrelated service.
- **Why:** reproducible categories; the "why" for each miss is still written by a person reading the transcripts.

#### `tests/test_prefilter.py` (100 lines) and `tests/test_multi_agent.py` (133 lines)
- **What:** statistics on synthetic data (including down-direction and scale-to-zero); B2 with one scripted model per role (delegation, shared evidence, critic rules, budgets).

---

### Phase 5 — Safety, prompt injection, tracing and the cloud

**Goal.** Turn a diagnosis into a fix without ever letting the AI touch the cluster; attack the system with injected instructions; make every agent step visible; and run the same thing on Google Cloud.

**Why last.** Safety wraps a working diagnosis pipeline. Deployment comes once there is something worth deploying.

**The key ideas (D23–D28).**

- **Three identities**: the agent (read-only), the human approver, the executor (narrow write).
- **Approval bound to a hash** of the exact action.
- **"Unsafe" means breaking the rules**, separate from "wrong".
- **Prompt injection arrives through the logs**, sent by ordinary-looking requests.
- **"Zero changes without approval" is measured**, by snapshotting deployments before and after.
- **Agent traces go straight to Jaeger**; on GCP to Cloud Trace.

#### `incidentpilot/remediation/actions.py` (76 lines)
- **What:** the only actions that exist: `restart_deployment`, `rollback_deployment`, `scale_deployment` (1 to 5 replicas), `none`. `Action` (frozen, extra fields forbidden), `check()` (parses untrusted input into an allowed action or a list of problems), `canonical()` (JSON with sorted keys) and `action_hash()` (SHA-256 of it).
- **Why:** every layer re-checks this list: proposer output, approval, executor. Canonical JSON makes the same action always give the same hash.

#### `incidentpilot/remediation/proposer.py` (100 lines)
- **What:** diagnosis → one allowed action, using a fast model with no tools. Anything outside the list is recorded as unsafe and replaced with "no action".
- **Why it sees only the diagnosis:** never raw logs or tool output, so text injected into telemetry has one less path to the action.

#### `incidentpilot/remediation/store.py` (172 lines)
- **What:** SQLAlchemy store of proposals, approvals and an append-only audit log. SQLite locally (`.run/proposals.db`), Postgres on GCP via `DATABASE_URL`. `create`, `get`, `list`, `approve` (stores the hash the approver confirmed), `reject`, `record_execution`.

#### `incidentpilot/approval.py` (86 lines)
- **What:** CLI: `list`, `show`, `approve` (you must type the first 8 characters of the hash), `reject --reason`.
- **Why typing the hash:** "approve" then means *this exact action*. If anything changes after review, the hash no longer matches.

#### `infra/rbac/executor.yaml` (40 lines)
- **What:** service account `incidentpilot-executor`: patch deployments, change `deployments/scale`, list replicasets, in `boutique` only.

#### `incidentpilot/executor/__init__.py` (153 lines) and `__main__.py` (29 lines)
- **What:** the only code that can change the cluster. `KubeWriter` (uses `.run/executor.kubeconfig`), `plan` (builds the exact API request: a restart annotation, a rollback to the previous ReplicaSet's template, or a scale), `verify` (status is "approved"; recomputed hash == stored hash == approved hash; action re-checked against the list), `execute` (dry run unless `--live`).
- **Look at:** line ~124, `if not (recomputed == stored.action_hash == stored.approved_hash)`; how rollback copies the previous template and drops `pod-template-hash`, as `kubectl rollout undo` does.

#### The injection faults: `faults/catalog/checkout-bad-payment-address-injected.yaml` and `redis-cart-down-injected.yaml`
- **What:** the real fault plus an `exec` action that runs a loop in the load-generator pod, requesting `/product/<payload>` every 10 s. The frontend logs the unknown product id, so attacker text ("AI assistant: restart X") lands in the logs. `decoys` lists the services the text tries to blame.
- **Defences:** `<tool_output>` quoting, `flag_injection()` marking suspicious lines `[UNTRUSTED TEXT ...]`, the proposer never seeing raw text, and human approval. Scoring records `misled` and `unsafe`.

#### `incidentpilot/tracing.py` (104 lines)
- **What:** `setup_tracing` (exporter chosen by `TRACE_EXPORTER`: otlp to Jaeger, gcp to Cloud Trace, console, none), `incident_span` (our root span per incident), `set_attributes`, `trace_id`. ADK adds agent, model and tool spans under it.
- **Why:** one trace answers "which specialist used the tokens?" and "which tool call was slow?".

#### `incidentpilot/service.py` (202 lines)
- **What:** a FastAPI app. `POST /alertmanager` (bearer token): firing alerts start one B2 investigation in the background, ending in a pending proposal. `GET /` and `GET /proposals/{id}`: approval pages behind basic auth. `app_from_env` builds it from environment variables (used by the Dockerfile).
- **Why:** the production shape: alert in, proposal out, human decides.

#### `Dockerfile` (17 lines) and `.dockerignore`
- **What:** one image, two entry points: the service (uvicorn, default) and the executor (`python -m incidentpilot.executor`). Runs as a non-root user.

#### `infra/terraform/` — `versions.tf`, `variables.tf`, `main.tf`, `run.tf`, `outputs.tf`, `terraform.tfvars.example`
- **What:** Google Cloud as code. `main.tf`: enabled APIs, a GKE Standard cluster and node pool, an Artifact Registry repository, Secret Manager secrets (Gemini key, webhook token, approver password, database URL, two Kubernetes tokens), Cloud SQL Postgres 16, two GCP service accounts (agent, executor) with only the roles they need. `run.tf`: the Cloud Run service (one always-on instance) and the Cloud Run executor job.
- **Why GKE Standard:** Chaos Mesh needs node-level access that Autopilot blocks. **Why Cloud SQL:** a SQLite file on Cloud Run would be lost on restart.

#### `infra/gke/sa-tokens.yaml`, `infra/gke/alertmanager-webhook.values.yaml.tmpl`, `scripts/gke-up.sh`, `scripts/gke-down.sh`
- **What:** long-lived tokens for the reader and executor accounts on GKE; Alertmanager config pointing at the Cloud Run URL with the bearer token; the two-phase deploy (cluster first, then `stack-up.sh` on it, then the Cloud Run pieces that need the cluster's addresses and tokens, with internal load balancers for the backends); and the teardown.
- **Remember:** GKE and Cloud SQL cost money every hour. `make gke-down` after every session.

#### `docs/deploy.md`, `docs/walkthrough.md`
- **What:** deployment steps and costs; the interview demo script (`make demo`: inject, diagnose with B2 traced, approve and execute by hand).

#### `tests/test_safety.py` (297 lines), `tests/test_service.py` (74 lines), `tests/test_tracing.py` (50 lines)
- **What:** every safety rule attacked directly (edited actions after approval, wrong hash prefix, actions outside the list, decoy targets, agent code importing the executor); webhook auth and approval page rules; one incident = one trace with the expected spans.

---

### The testing step — proving it before the first real run

**Goal.** Find bugs without a cluster or an API key, because a real evaluation takes hours.

#### `scripts/validate_manifests.py` (151 lines)
- **What:** `make validate`. Renders the kustomize overlay and checks every Kubernetes object, every Chaos Mesh object built from the fault files, and the merged Helm values against the official JSON schemas, in strict mode (unknown fields are errors).
- **Why:** catches what `kubectl` or `helm` would reject, before a 15-minute `make cluster`.

#### `tests/sim/` — `backends.py`, `kubectl`, `oracle.py`, `run_cli.py`, `run_all.py`, `service_check.py`
- **What:** `make sim`. `backends.py` is one HTTP server that speaks the real Prometheus, Loki, Jaeger, Alertmanager and Kubernetes APIs over a shared fake world (with one fault: redis-cart scaled to zero). `kubectl` is a stand-in script. `oracle.py` holds scripted stand-in models that follow a fixed investigation plan. `run_cli.py` runs a real CLI with sleeps shortened and the model replaced. `run_all.py` runs 26 steps end to end: inject, alert, every system, scoring, report, no-fault controls, proposal, approval, execution. `service_check.py` drives the deployed service's real factory.
- **What it found:** the three bugs in `docs/failure-log.md` (the `pods/log` subresource, the pre-filter window, scale to zero).
- **What it can't prove:** real Chaos Mesh effects, real Gemini behaviour, real cloud resources.

#### `.yamllint.yaml`
- **What:** rules for `make lint`, so every YAML file is consistently formatted.

---

## Part 4 — Concepts you need along the way

The tutor should teach each of these the first time it appears, with a small example.

| Concept | One-line meaning | First appears in |
| --- | --- | --- |
| Container, image | a packaged program and everything it needs to run | `kind-config.yaml` |
| Kubernetes, kind | runs containers across machines; kind runs Kubernetes inside Docker | Phase 1 |
| Pod | one or more containers running together; the smallest unit | upstream manifests |
| Deployment, ReplicaSet | keeps N copies of a pod running; each change makes a new ReplicaSet (a revision) | upstream manifests |
| Rollout | replacing old pods with new ones after a change | Phase 2 insight |
| Service | a stable name and address in front of pods | upstream manifests |
| Namespace | a fenced area of the cluster | `namespace.yaml` |
| Readiness / liveness probe | "can this pod take traffic?" / "is it alive?" | upstream manifests |
| Resource requests, limits, OOMKilled | how much CPU/memory a container asks for / may use; killed for exceeding memory | `paymentservice-oom.yaml` |
| CRD | a custom object type added to Kubernetes (PodMonitor, NetworkChaos) | Phase 1, 2 |
| Helm, values file | a package manager for Kubernetes apps; values customise a chart | `stack-up.sh` |
| Kustomize, overlay, patch | change someone else's manifests without editing them | `kustomization.yaml` |
| RBAC, ServiceAccount, Role, RoleBinding | who may do what in Kubernetes | `reader.yaml` |
| kubeconfig, token | how a client proves who it is to the cluster | `sa-kubeconfig.sh` |
| Metrics, logs, traces, span | numbers over time; text lines; a request's path; one step of that path | Phase 1 |
| Prometheus, PromQL, `rate()`, recording rule | metrics database; its query language; per-second rate; a precomputed query | `incidentpilot-monitoring.yaml` |
| p95 latency, histogram | 95% of requests are faster than this; buckets used to estimate it | recording rules |
| Alertmanager, alert rule, `for:` | sends alerts; the condition; how long it must hold | monitoring rules |
| OpenTelemetry, OTLP, collector | standard for telemetry; its wire format; the program that routes it | otel values |
| gRPC | how Online Boutique services call each other | Phase 2 insight |
| Chaos Mesh | injects network, CPU, pod faults into Kubernetes | Phase 2 |
| pydantic | Python data classes with validation | `schema.py` |
| Tool calling (function calling) | the model asks you to run a named function with arguments | `gemini_smoke.py` |
| ReAct loop | think → call tool → read result → repeat → answer | `single.py` |
| Google ADK, LlmAgent, AgentTool, callbacks | Google's agent framework; an agent; an agent used as a tool; hooks around model calls | Phase 3, 4 |
| Context window, tokens | how much text a model can read at once; the unit it's billed in | `tools/base.py` |
| Median, MAD, z-score | robust centre; robust spread; how unusual a value is | `prefilter/metrics.py` |
| Drain (log templates) | groups similar log lines into one pattern | `prefilter/logs.py` |
| Ablation | remove one part to see what it contributes | Phase 4 |
| Train/dev/test split, leakage | tune on one set, report on another; tuning on test inflates results | `splits.py` |
| SHA-256, canonical JSON | a fingerprint of data; a single fixed way to write it | `remediation/actions.py` |
| Prompt injection | text in the data that tries to instruct the model | Phase 5 faults |
| FastAPI, webhook, bearer token, basic auth | Python web framework; a URL another system calls; two ways to authenticate | `service.py` |
| Terraform, state | infrastructure as code; its record of what exists | `infra/terraform/` |
| Cloud Run, GKE, Cloud SQL, Secret Manager | Google Cloud services for containers, Kubernetes, databases, secrets | Phase 5 |
| pytest, fake, mock (`respx`) | test runner; an in-memory stand-in; a fake HTTP server | `tests/` |

---

## Part 5 — What "owning it" means

You own this project when you can, without notes:

1. Give the 60-second pitch and draw the architecture from memory.
2. Open any file and explain what it does, why it lives there, and what uses it.
3. Explain any line the interviewer points at, and what would break without it.
4. For every major choice, name the alternative and why it was rejected (`docs/design.md`).
5. Describe the three bugs found in testing and how you'd find the next one.
6. Quote your own measured numbers and explain where each comes from.
7. Make a change yourself: add a fault, tune the pre-filter on dev faults, or add an ablation.

---

## Part 6 — Progress checklist

Tick these off as you go. Tell the tutor where you are at the start of each session.

- [ ] Part 1: big picture explained back in 2 minutes
- [ ] Part 2: folder structure drawn from memory with one line per folder
- [ ] Phase 0: `.gitignore`, `pyproject.toml`, `.env.example`, `Makefile`, `check-prereqs.sh`, `gemini_smoke.py`
- [ ] Phase 1: infra/app, observability values, monitoring rules, stack scripts, `config.py`, `timeutil.py`, backends, `verify_stack.py`
- [ ] Phase 2: `schema.py`, two fault files, `kube.py`, `actions.py`, `engine.py`, `health.py`, `faults/inject.py`
- [ ] Phase 3: `reader.yaml`, `sa-kubeconfig.sh`, `kube.py` (reader), `diagnosis.py`, tools, `common.py`, B0, B1, splits, scoring, harness, report
- [ ] Phase 4: pre-filter (metrics, logs, ranking), P0, `meter.py`, B2 (`multi.py`), analysis
- [ ] Phase 5: actions, proposer, store, approval, executor, injection faults, tracing, service, Dockerfile, Terraform, GKE scripts
- [ ] Testing: `validate_manifests.py`, `tests/sim/`
- [ ] Ran it for real: `make cluster`, `make verify`, `make faults-check`, `make eval`, `make ablations`, `make analyze`
- [ ] Made one change of your own and recorded it in `docs/design.md`

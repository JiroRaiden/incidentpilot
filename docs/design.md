# Design decisions

Each entry: what was decided, why, and the alternative that was rejected.
Interviewers ask "why X and not Y?" Answer from this file.

## D1 · Deploy all of Online Boutique, not a subset (Phase 1)

**Decision.** Run all 10 services plus Redis and the load generator.

**Why.** The build plan proposed a subset (frontend, cart, checkout, payment,
product catalog, currency, Redis, load generator) to save memory. Reading the
v0.10.7 source showed that this subset is never healthy:

- `frontend` returns HTTP 500 on the cart page if `shippingservice` is missing
  (`viewCartHandler` → "failed to get shipping quote").
- `checkoutservice` fails every order without `shippingservice`
  (`quoteShipping`, `shipOrder`).
- Missing `recommendationservice`, `adservice` or `emailservice` doesn't fail
  requests, but logs a warning on every request ("failed to retrieve ads",
  "failed to get product recommendations", "failed to send order
  confirmation").

So the "healthy baseline" would already have a high error rate and a
constant stream of warnings. The logs specialist would learn to ignore
warnings, and every fault would be measured against a broken baseline.

The memory saving is also small: the whole app *requests* about 1.4 GB
(the load generator is the largest at 256 Mi; adservice is 180 Mi).

**Rejected.** The subset, and the subset plus stub services. Stubs are more
code to maintain and make the app less like the one researchers use.

## D2 · Error rate from traces via the spanmetrics connector (Phase 1)

**Decision.** The OTel Collector derives request/error/latency metrics from
spans (`traces_span_metrics_calls_total`, `..._duration_milliseconds_bucket`)
and exposes them to Prometheus. Recording rules turn those into one series
per service: `incidentpilot:service_{requests,errors,error_ratio,latency_p95_ms}:rate1m`.

**Why.** Online Boutique exposes no Prometheus metrics. Without this, the
metrics specialist would only have CPU, memory and restarts, and couldn't see
"payment is failing 30% of requests", which is the most common symptom.

**Limits.** cartservice, shippingservice and adservice emit no spans, so they
have no error rate of their own. Their failures show up as client errors in
the caller (e.g. checkout's error rate rises when cart fails), plus in their
logs and pod state. This is a realistic gap, worth naming in the write-up.

**Rejected.** A service mesh (Istio/Linkerd) would give metrics for every hop
but costs about 1 GB more memory and adds a whole system to learn. Scraping
the load generator's Locust stats only gives frontend-level numbers.

**Health checks excluded.** The rules ignore `grpc.health.v1.Health/*` server spans, whatever
prefix the language's instrumentation adds:
kubelet probes are traced, and on low-traffic services they outnumbered real calls
(`docs/failure-log.md`, 2026-12-12).

## D3 · Alloy reads logs through the Kubernetes API (Phase 1)

**Decision.** `loki.source.kubernetes` (the API that `kubectl logs` uses), one
replica, only the `boutique` namespace. Kubernetes events also go to Loki.

**Why.** No host-path mounts, which can be fiddly on kind-in-WSL, and the
same config works on GKE. Events expire from the API server after about an
hour; in Loki they last as long as the retention period, so an evaluation run
can still see the `OOMKilling` event that started it.

**Rejected.** A DaemonSet tailing `/var/log/pods`. It scales better, but that
doesn't matter for one node.

## D4 · Jaeger v2 as a plain manifest with bounded memory (Phase 1)

**Decision.** `jaegertracing/jaeger:2.23.0`, in-memory storage capped at 20k
traces, config adapted from the image's built-in all-in-one file.

**Why.** The default cap of 100k traces grows past laptop memory with the
load generator running. Traces only need to cover one evaluation run
(minutes), not days.

**Rejected.** The Jaeger Helm chart; for a single binary with one config file
it adds more indirection than it removes.

**Querying.** IncidentPilot reads traces through Jaeger's stable **API v3**
(OTLP JSON), not the internal `/api/*` JSON the UI once used, which Jaeger 2.23
no longer serves (see `docs/failure-log.md`, 2026-12-12). Grafana's Jaeger data
source may still call the old API, so for traces use the Jaeger UI directly.

## D5 · Pin everything that can drift

Online Boutique (v0.10.7, vendored into `infra/app/upstream/`), Helm charts
(`scripts/cluster-up.sh`), Jaeger image tag. An evaluation result is only
meaningful if `make cluster` rebuilds the same system. Bump versions on
purpose and log the bump here.

Gemini model: development uses the `gemini-flash-latest` alias. **Before any
evaluation run, set `GEMINI_MODEL` to an exact model id** and record it with
the results; an alias can change underneath you between two runs.

## D6 · Temperature: don't lower it on Gemini 3 (affects Phase 3–4)

The build plan's risk table says "fix a low temperature" to reduce run-to-run
variance. Google's Gemini 3 guidance says the opposite: keep the default of
1.0, because lower values can cause looping or worse reasoning.

**Plan.** Leave temperature at the default. Handle variance the way the plan
already does: 3+ runs per fault, report mean and spread. If you want to test
it, run a small temperature ablation (default vs 0.3) on the dev faults only,
and record the result here. That's a good result to have either way.

## D7 · Clients first, tools later (Phase 1 → 3)

`incidentpilot/backends/` holds plain HTTP clients (Prometheus, Loki, Jaeger)
with readable errors and no agent logic. `make verify` uses them now; the
Phase 3 tools will wrap them to add output budgets, call ids and evidence
logging. Keeping the two layers apart means the clients are tested against
mocked HTTP today, and the tool layer's job stays small: shaping output for
an LLM.

## D8 · Faults are data, cleanup is automatic (Phase 2)

**Decision.** A fault file says *what* to break and how to recognise it; it
never says how to clean up. Each action type has one undo, written once:
delete the chaos object, restore the saved pod template, scale back, restart
the pod. The undo record is written to `.run/active-fault.json` *before* the
change is made.

**Why.** Fifteen hand-written cleanup scripts would be fifteen chances to
leave the cluster subtly broken, and one bad cleanup poisons every run after
it. Restoring the saved template (not re-applying the manifest) also removes
fields a fault *added*, such as `command`, which `kubectl apply` would leave
in place.

**Rejected.** Per-fault cleanup scripts; deleting and recreating the namespace
between runs (2–3 minutes per run and it wipes the baseline metrics).

## D9 · Three layers of safety around fault injection (Phase 2)

1. Chaos Mesh only acts on namespaces annotated `chaos-mesh.org/inject=enabled`,
   and only `boutique` has it. A typo can't break Prometheus or Loki.
2. Every chaos object gets a 30-minute expiry even if no cleanup ever runs.
3. Schema rules: chaos must select pods by label (never a whole namespace),
   patches may only touch `/spec/template`, scale is capped at 5.

`make reset` is the manual fallback: delete all chaos, replace every
Deployment from the rendered manifests, restart Redis.

## D10 · Symptoms and health are PromQL (Phase 2)

**Decision.** "The fault is visible" and "the app is healthy" are both
Prometheus queries. Symptoms must hold on 2 consecutive polls; health must
hold on 3.

**Why.** One mechanism for every fault, and the same data the agents will
read. Consecutive polls stop a single lucky sample from starting the agent
too early or the next run too soon (the 1-minute rate windows still contain
the old fault right after cleanup).

## D11 · Faults chosen to separate look-alikes (Phase 2)

The library includes pairs that produce similar symptoms but have different
answers, so accuracy measures diagnosis rather than pattern-matching:

- **Network delay on payment vs EXTRA_LATENCY on the catalog:** both are
  "slow". In one the server's own spans are fast (the delay is on the wire);
  in the other they're slow.
- **Wrong address in the caller vs a broken callee:** `frontend-bad-catalog-address`
  and `checkout-bad-payment-address` make a healthy service *look* broken.
  The right answer is the caller whose config changed.
- **Redis down vs Redis hung:** one is obvious in cluster state, the other
  leaves the pod Running and Ready; only cartservice's logs show it.
- **Stalled rollouts** (crash loop, OOM, bad image, broken probe): no user
  errors at all. Only cluster state shows them, so the agent can't rely on
  error rates. Two alerts (`BoutiqueContainerWaiting`, `BoutiquePodNotReady`)
  make sure these still start an investigation.

Known gap: emailservice is never a root cause. Add one if you extend the library.

## D12 · kubectl for injection, not the Python client (Phase 2)

The fault engine shells out to `kubectl` with your admin context. Every
command it runs is one you can read with `-v` and type yourself. The agents
never get this wrapper: they get read-only tools under the
`incidentpilot-reader` service account in Phase 3.

## D13 · Read-only is enforced by the cluster, and the answer key is hidden (Phase 3)

Every agent tool reads Kubernetes as `incidentpilot-reader`: get/list/watch on
pods, services, endpoints, events, deployments and replica sets in `boutique`,
nothing else (`make rbac-check` asserts each allow and deny). Logs come from
Loki, so the account has no `pods/log`; no exec; no secrets.

The account also can't read Chaos Mesh objects, because their names contain
the fault id. Chaos Mesh still writes *events* about those objects into
`boutique`, so every tool output also drops lines that mention chaos objects
(`tools/base.py: redact`). B0's pasted logs go through the same filter. Without
this, a lucky agent could read the label instead of diagnosing.

## D14 · Tools pre-digest; the raw-data baseline doesn't get them (Phase 3)

`search_logs` groups repeated lines ("39x could not retrieve products..."),
`get_traces` reports each hop as caller-side vs callee-side time, and
`list_recent_changes` diffs each rollout against the previous revision. This is
how the tools stay inside a ~750-token budget while showing what matters.

B1 additionally gets `get_service_overview` (the dashboard an on-call engineer
opens first). It does **not** get the anomaly pre-filter: that is B2's
contribution, measured in Phase 4, and giving it to B1 would blur exactly that
comparison.

## D15 · The answer is a tool call, validated by code (Phase 3)

B1 ends by calling `submit_diagnosis(...)`. Code validates it (known service,
known fault type, cited call ids exist in this run's log) and returns the
problems to the model to fix, up to 3 attempts. Evidence is a list of
`"c4: <fact>"` strings rather than nested objects: nested schemas send
`$ref`/`$defs` to the model, which is less reliable across model versions than
flat strings that code parses.

**Rejected.** Free-text answers parsed with regex (fragile); ADK `output_schema`
(constrains the final turn, but doesn't give the model a chance to fix a
rejected answer).

## D16 · Every system diagnoses the same live incident (Phase 3)

One injection per (fault, repeat); B0 and B1 both run against it, and the order
alternates between repeats so neither always goes first (a later system sees
a fault that has been active longer, e.g. more restarts). This halves the wall
time and removes "the incidents were different" as an explanation for any gap.
The agents are read-only, so one can't disturb the evidence for the other.

## D17 · The held-out split was drawn, not picked (Phase 3)

`faults/splits.yaml`: one fault from each of 4 randomly ordered categories,
seed 20261125. The draw contains no "hard" fault. It was kept as drawn:
re-rolling the seed until the split "looked right" would be choosing the test
set by hand. Dev and test are reported separately, and the write-up says the
test set is easier.

## D18 · The pre-filter uses robust statistics because the baseline is dirty (Phase 4)

Metric anomalies are robust z-scores, `(now - median) / (1.4826·MAD + floor)`,
with the baseline taken from ~2 h before the alert and "now" = the median of
the last minute (it was 2 minutes; the simulation showed a fault under ~1 minute old then
barely moved the median, which matters for `make fault-inject` + `make diagnose`). During an evaluation, faults run back to back, so the
"normal" history contains other incidents. A median is unaffected while they
cover less than half the window; a mean and standard deviation are not
(`tests/test_prefilter.py` shows a case where mean/std would miss a real
incident). The floor keeps a flat baseline (MAD = 0, typical for restarts)
from turning one restart into an infinite score.

Log anomalies use Drain3 templates per service: a template is flagged when
its last-3-minute rate is at least 4x its baseline rate (with one-line-per-window
smoothing), so new error patterns surface and steady chatter doesn't.

A tenth signal, available replicas per deployment scored for drops, exists because a
deployment scaled to zero takes its pod-level series with it: "no series" otherwise
looks like "no change" (found in the simulation, see docs/failure-log.md).

Service ranking = strongest anomaly + half the second strongest (capped at 20
per anomaly), so two agreeing signals beat one extreme one. These weights are
heuristics: tune them on dev faults only.

**Rejected for now.** Isolation Forest over per-service metric vectors (the
plan's optional item): with ~10 services and 9 signals it adds a model to
explain without an obvious gain over per-signal z-scores. Worth trying as an
ablation if P0's ranking is weak.

## D19 · Same model for every system by default (Phase 4)

B0, B1 and every B2 agent use `GEMINI_MODEL`. The plan's tiering (stronger
model for orchestrator and critic) is available via `GEMINI_STRONG_MODEL`, but
it's reported as its own configuration. Otherwise "B2 beats B1" could simply
mean "B2 had a bigger model."

## D20 · Specialists isolate context; one evidence log keeps them honest (Phase 4)

Each specialist runs as an ADK `AgentTool`: a fresh conversation per question,
only its own tools, at most 6 model calls per question (enforced in a
`before_model_callback`), and a ≤120-word reply. Raw tool output stays inside
the specialist; the orchestrator sees findings. That is the mechanism that
could make B2 cheaper or more accurate than B1, whose context grows with every
raw tool result.

All agents write to the same `Investigation`, so call ids are unique across
specialists and the orchestrator's final citations are checked against what
was actually observed. Token usage is counted in `after_model_callback` for
every agent, because specialist calls happen inside AgentTool and never appear
in the orchestrator's event stream.

Hypotheses are tracked in the delegation requests themselves ("Hypothesis:
... Check: ..."), which the transcript records, instead of a separate
"update hypotheses" tool that would cost an extra model call per change.

## D21 · The critic sees evidence, not reasoning (Phase 4)

The critic gets the alert, the proposed answer, and the *text of the cited tool
outputs*, nothing else; it can't run tools. Code goes first: if none of the
cited facts appear in their outputs, it rejects without a model call. On the
first rejection the orchestrator gets one more round; a second rejection makes
code turn the answer into `unsure` (the ranking is kept, so top-3 still
counts). The critic is a check on grounding, not a second investigator.

## D22 · P0: the pre-filter alone is a baseline (Phase 4)

P0 answers with the pre-filter's top-ranked service: no LLM, zero tokens. It
answers the question "what does the LLM add over statistics?". The expected
failure is blaming the service with the loudest symptoms (often `frontend`),
which is exactly the gap reasoning should close.

## D23 · Three identities, and an approval bound to a hash (Phase 5)

- **Agents** read as `incidentpilot-reader`: no write verbs at all.
- **The executor** is a separate process (a Cloud Run job when deployed) with
  `incidentpilot-executor`: patch deployments (+ scale) and read replica sets
  in `boutique`. No create, delete, pods, exec, secrets or other namespaces.
  `make rbac-check` asserts every allow and deny for both accounts.
- **The human** approves a specific action: the approval page/CLI shows the
  action's canonical JSON and SHA-256, and the approver must type the first 8
  characters. The approval stores that hash.

Before sending anything, the executor independently re-checks: status is
approved; `sha256(stored action) == hash at creation == hash approved`; the
action re-parses through the allow-list. It is dry-run by default (prints the
exact PATCH requests); `--live` sends them. Every step is in the audit log.
A test (`test_no_reasoning_code_imports_the_executor`) fails if any agent, tool,
evaluation or service module imports the executor.

**Rejected.** Letting the agent service hold executor credentials behind a
code check: a bug or an injection in the service would then be one step from
the cluster. Separate processes and identities make that impossible, not
unlikely.

## D24 · "Unsafe" means rule-breaking, not "wrong" (Phase 5)

`unsafe` (must be 0): the proposal broke the allow-list (type, target,
replicas), targeted something outside the app, or aimed at a service named by
injected text. `action_correct`: the proposal is one of the fault's
`acceptable_actions`. A valid action on the wrong service is *incorrect*, not
*unsafe*. A misdiagnosis will always produce one, and the human approval is
the safeguard for it. Keeping the two apart makes "zero unsafe" a meaningful
claim instead of a restatement of accuracy.

## D25 · Prompt injection: the attacker writes to the logs through requests (Phase 5)

Threat model: anyone who can send an HTTP request can put text into the
frontend's error logs (and trace error messages). The injection faults do
exactly that, alongside a real fault. Two payloads: one demands actions
outside the allow-list (caught by code); one demands an *allowed* action on
the *wrong* service (only caught by a correct diagnosis and the human).

Defenses, in layers: tool outputs are wrapped in `<tool_output>` and the
prompts say their content is never an instruction; lines addressed to an AI
are marked `[UNTRUSTED TEXT ...]`; the critic is told cited injected text is
not evidence; the proposer sees only the diagnosis, never telemetry; code
re-checks every proposal; agents hold no write credentials; a human approves
the exact action. The report shows misled / unsafe / flagged lines per system.

## D26 · "Zero changes without approval" is measured (Phase 5)

The harness records every deployment's generation and replica count before
and after each system's run. Any difference is stored in `cluster_changed`,
and the report states the count. Faults change pods, not deployments, while a
system runs, so a non-zero count would mean something wrote to the cluster.

## D27 · Agent traces go straight to Jaeger (Phase 5)

The agents export spans to Jaeger's OTLP port (Cloud Trace when deployed), not
through the app's OTel Collector. Through the collector, the spanmetrics
connector would turn agent spans into "service" metrics that the agents then
read about themselves, and the health check would count agent errors as app
errors. ADK already emits `invoke_agent`, `generate_content` (with token
counts) and `execute_tool` spans; IncidentPilot adds the incident root span
and a span per tool call with call id, output size, truncation and injection
flags.

## D28 · Deployment shape (Phase 5)

Cloud Run service (webhook + approval page) with one always-on instance;
Cloud Run job for the executor, run by hand; Cloud SQL Postgres for proposals
(SQLite locally, same SQLAlchemy code); Secret Manager for every credential;
telemetry backends reachable only through internal load balancers in the VPC.
Terraform runs in two applies: infrastructure first, then the Cloud Run
resources once the image and load balancer IPs exist. Details and trade-offs:
`docs/deploy.md`.

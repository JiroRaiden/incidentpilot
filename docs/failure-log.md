# Failure log

Everything that didn't work, and what you changed. Keep entries short and
honest; this file is where your best interview stories come from.

Template:

```
## YYYY-MM-DD · short title
**Expected:** what you thought would happen
**Happened:** what actually happened (paste the error)
**Cause:** why, once you knew
**Fix:** what you changed (commit or file)
**Lesson:** one line
```

---

## 2026-12-12 · `make rbac-check` would have failed on a real cluster

**Expected:** `kubectl auth can-i get pods/log` asks about the log subresource.
**Happened:** found while testing the script against an emulator of `kubectl auth can-i`:
kubectl reads `pods/log` as *the pod named "log"*. The reader may get pods, so the
"can't read logs" check would have answered yes and failed. `deployments.apps/scale`
passed for the wrong reason (a deployment named "scale").
**Cause:** `resource/name` syntax, not `resource/subresource`.
**Fix:** subresources moved to their own column and passed as `--subresource=...`
(`scripts/sa-kubeconfig.sh`).
**Lesson:** a check that passes for the wrong reason is worse than no check; test checks too.

## 2026-12-12 · The pre-filter couldn't see a fault younger than a minute

**Expected:** `make fault-inject` then `make diagnose` shows the fault in `get_anomalies`.
**Happened:** in the offline simulation, P0 found *no* anomalies right after injection.
**Cause:** "now" was the median of the last 2 minutes; until the fault is over a minute
old, most of that window is still healthy, so the median doesn't move.
**Fix:** "now" = median of the last minute (`prefilter/metrics.py`). A fault ~30 s old dominates it.
**Lesson:** robust statistics trade reaction time for stability; pick the window for how
soon after onset the agent actually runs.

## 2026-12-12 · The pre-filter was blind to a deployment scaled to zero

**Expected:** redis-cart scaled to 0 appears among the anomalies.
**Happened:** the anomalies showed only the symptoms (frontend, checkout, cart errors).
**Cause:** when pods disappear, their series disappear too, and "no series" looks like
"no change" to every pod-level signal.
**Fix:** a tenth signal, available replicas per deployment, scored for *drops*
(`direction="down"`). redis-cart now appears in the ranking; P0 still ranks the loud
symptoms first, which is the honest statistics-only baseline.
**Lesson:** absence of data is a signal; ask what a fault makes disappear, not only what it makes spike.

## 2026-12-12 · First real cluster: `make verify` couldn't query Jaeger

**Expected:** `make verify` lists the services sending traces and finds one end-to-end trace.
**Happened:** on the first real `make cluster` (kind, Kubernetes v1.37), every other check
passed but `jaeger query` failed: `HTTP 404 from /api/services: 404 page not found`.
Probing by hand: the UI answered 200, `/api/services` 404, `/api/v3/services` 200 with all
7 traced services.
**Cause:** the client used Jaeger's `/api/*` JSON, which the Jaeger UI used to call. Jaeger
documents it as internal and unofficial, subject to change, and 2.23 no longer serves it.
The offline tests and the simulator mocked that same old API, so they couldn't catch it.
**Fix:** `backends/jaeger.py` now uses the stable v3 API (`/api/v3/services`,
`/api/v3/traces`, `/api/v3/traces/{id}`): OTLP JSON parsed into the same `Span`/`Trace`
objects, so the tools didn't change. A search that matches nothing answers 404 and now
means "no traces". v3 GET has no tag filter, so `errors_only` filters in the client after
fetching more traces. Tests and the simulator speak v3.
**Lesson:** mocks encode your assumptions about an API; only the real thing tests them.
Build on documented, stable APIs, and pin versions so upgrades are deliberate.

## 2026-12-12 · `make faults-check`: three checkout→payment faults showed no symptoms

**Expected:** all 17 faults show their symptoms within 4 minutes and recover.
**Happened:** 14 passed; `checkout-bad-payment-address` (and its `-injected` twin) and
`checkout-payment-partition` timed out with `no_symptoms`. All 17 recovered cleanly.
**Investigation:** injected each by hand and queried the raw span counters.
The faults themselves worked: the frontend logged `failed to charge card ... dial tcp
...:50052: i/o timeout` (the Service has no port 50052, so connection attempts are dropped,
not refused), every `PlaceOrder` server span in 3 minutes had status ERROR, and Chaos Mesh
reported the partition `AllInjected`. Yet checkout's error ratio read **0.471**, and
payment's request rate stayed at **0.18/s** during the partition.
**Cause:** the recording rules counted every SERVER span, including
`grpc.health.v1.Health/Check`. The kubelet probes each gRPC service every few seconds and
those calls are traced. On checkout, 36 health checks against 32 failed orders in 3 minutes
pulled the error ratio under 50%; on payment, health checks alone kept it from ever looking
idle.
**Fix:** every recording rule drops `span_name=~".*grpc[.]health[.]v1[.]Health/.*"`; a test
enforces it. The first version matched only an optional "/" prefix (Python) and fixed the two
checkout faults, but the partition still failed: Node.js services (payment, currency) name
spans `grpc.<service>/<method>`, so payment's health checks were still counted. This also corrects what the agents see: error
ratios and request rates for quiet services were diluted everywhere, not just in these faults.
**Lesson:** a metric is only as good as its definition of "a request". Check what the
denominator counts before trusting a ratio.

## 2026-12-12 · First real diagnosis: the free Gemini tier ran out after 20 calls

**Expected:** `make diagnose` on `productcatalog-pod-failure` runs P0, B0, B1 and B2.
**Happened:** P0 and B0 answered (B0 named productcatalogservice correctly), then the whole
command crashed: `429 RESOURCE_EXHAUSTED ... GenerateRequestsPerDayPerProjectPerModel-FreeTier,
limit: 20`. The free tier allows 20 requests per day per model, and the smoke tests plus B0 and
the proposer had used them. B1 and B2 never ran.
**Cause:** two things. The quota is far below what an agent benchmark needs (one B2 run alone
makes dozens of model calls). And the code let one failed API call, in the proposer, crash the
command, losing the systems after it; in a 6-hour `make eval` the same error would also have
recorded every remaining run as a failure.
**Fix:** a proposer failure is now recorded (`proposer_error`) and the run continues with the
diagnosis intact. A per-day quota error stops `make eval` and `make diagnose` immediately with a
clear message, after cleaning up the fault and keeping the rows already written. Tests cover both.
The quota itself needs a paid tier (or a model with a larger free quota) for the benchmark.
**Lesson:** external limits are part of the design. Find a service's quotas before planning a
run that depends on it, and make long jobs fail fast and keep partial results.

## 2026-12-12 · Agents diagnosed an incident on a healthy cluster

**Expected:** with no fault active, every system says nothing is wrong.
**Happened:** a fault had expired 17 minutes before `make diagnose` (Chaos Mesh `duration: 15m`),
and a second run had no fault at all. P0 and B0 answered "unsure". B1 and B2 both diagnosed
"productcatalogservice readiness failure" with confidence 0.85-0.95; B2 proposed a rollback
and its critic accepted on the second attempt. Their own evidence said `ready 1/1`,
`last terminated ... 28m ago`. B2 also called get_cluster_state 7 times and
list_recent_changes 7 times: the cluster specialist kept asking for "the deployment YAML",
which no tool shows.
**Cause:** (1) with no alert, the prompt said "users report that the shop is misbehaving",
so the agents went looking for something to blame; (2) get_cluster_state listed 30-minute-old
probe failures next to current events, with the age in one narrow column; (3) nothing told the
agents to check that a problem is happening now; (4) the benchmark had no runs without a
fault, so this failure could never show up in the numbers.
**Fix:** neutral no-alert text ("No alert is firing. Health check requested ..."); events split
into "last 10 min" and "older, may have recovered"; every system's instructions say to judge
the system as it is now, and the critic rejects history-only evidence; an identical tool call
within 60 s returns the earlier result under its original id; specialists say when their tools
can't answer and the orchestrator doesn't re-ask; `make eval` starts with no-fault control
runs and the report shows each system's false-alarm rate.
**Lesson:** a benchmark made only of faults rewards always finding one. Measure the "nothing is
wrong" case, and check whether the prompt presupposes the answer.

## 2026-12-12 · The answer format couldn't say "nothing is wrong"

**Expected:** after the false-alarm fixes, every system answers a healthy-cluster control with
"nothing is wrong".
**Happened:** first control run (one sample each): B2 and B0 answered unsure, but B1 answered
`diagnosed frontend / misconfiguration, confidence 1.0` while its own summary said "The Online
Boutique shop is completely healthy right now" and every cited fact said 0% errors. P0 named
recommendationservice because of 3 new info-level log lines (`[Recv ListRecommendations] <*>`).
**Cause:** the Diagnosis status was "diagnosed" or "unsure", and "unsure" meant "something is
wrong but I can't pin it down", so a correct "healthy" verdict had no valid encoding. P0 had no
"nothing notable" rule: any anomaly, even a few info lines, named a service.
**Fix:** a third status, `healthy` (root cause and fault type must be empty), in every system's
answer format and instructions; controls now count `healthy` as right, `unsure` as a hedge and
`diagnosed` as a false alarm. P0 only names a service with a metric anomaly or an error-level log
surge, otherwise answers `healthy`. Also: `bad_image` now says it means a pull error
(ErrImagePull / ImagePullBackOff), after B1 and B2 twice read the pause image of a Chaos Mesh pod
failure as a bad deployment; and repeated calls are matched with windows compared by length
("1h" = "60m").
**Lesson:** the output schema is part of the prompt. If the right answer can't be expressed, the
model picks the closest wrong one.

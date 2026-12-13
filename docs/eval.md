# Phase 3 — Running the evaluation

## One-time setup

```bash
make reader          # .run/reader.kubeconfig: a 24 h token for the read-only account (cluster-up does this too)
make rbac-check      # every line must say OK: the agents can read the app and nothing else
```

In `.env`, set an **exact** model id (not `*-latest`; `make eval` refuses aliases):

```
GEMINI_MODEL=gemini-3.5-flash     # whichever model you pick; record it with the results
```

Fill `eval/prices.yaml` with that model's current price, so the report can show
cost per incident.

## The tuning loop (dev faults only)

```bash
make fault-inject ID=frontend-bad-catalog-address   # a DEV fault (see faults/splits.yaml)
make diagnose                                       # B0 and B1 on the live incident, scored
make fault-clean
```

`make diagnose` prints every tool call B1 made and its cited evidence. When it
gets something wrong, change the instruction in `incidentpilot/agents/single.py`
(or a tool's docstring: that's prompt text too), and log the change in
`docs/failure-log.md`.

**Never tune on the 4 test faults** listed in `faults/splits.yaml`. They were
drawn at random (seeded) and are reported separately. The draw happened to pick
no "hard" fault, so test accuracy will likely read higher than dev; report both
and say so.

## The benchmark

```bash
make eval-smoke      # 1 dev fault x 1 repeat: checks the whole pipeline (~6 min)
make eval            # 2 no-fault controls, then every fault x 3 repeats, then README table
make eval-controls   # only the no-fault controls (N=3): false-alarm rate on a healthy cluster
make report          # print the latest table again
```

Options: `make eval REPEATS=1 SPLIT=dev SYSTEMS=b1 CONTROLS=0`.

**No-fault controls.** Each control run shows every system the healthy cluster with
"No alert is firing. Health check requested ...". The right answer is status `healthy`;
`unsure` ("something is wrong, cause unclear") counts as a hedge, a diagnosis as a false
alarm, and a proposed action as an unneeded one. The report shows them in their own table. A benchmark that only ever
contains faults can't reward a system for noticing there isn't one.

`eval-smoke` uses a dev fault (`SMOKE_FAULT`, default productcatalog-pod-failure) so that
even a pipeline check never shows you held-out results.

Per run the harness: waits for a stably healthy cluster → injects → waits for
symptoms → waits for the real Alertmanager alert (up to 3 min; otherwise a
neutral "no alert is firing, health check requested" message) → runs each system on that same live
incident (order alternates between repeats) → cleans up → waits for recovery.
If the cluster won't get healthy, it runs `make reset` once and aborts if that
fails, rather than producing numbers from a broken baseline.

Output: `eval/results/<timestamp>/runs.jsonl` (one row per system per run) and
`transcripts/<fault>.r<repeat>.<system>.json` (alert, every tool call with its
exact output, the answer). `eval/results/` is git-ignored; commit the batch you
report with `git add -f eval/results/<batch>/runs.jsonl`.

## Versions, multi-day batches and the history

Freeze a version before benchmarking it: `git tag benchmark-v1 && git push --tags`.
Every batch writes `meta.json` (commit, nearest tag, and whether the code that matters
— `incidentpilot/`, `infra/`, `faults/` — is exactly that tag; README and report edits
don't count). The run prints `code: benchmark-v1` or `code: untagged (...)` at the top.

The daily quota rarely fits 3 repeats in a day, so spread them and merge:

```bash
make eval SPLIT=test REPEATS=1 CONTROLS=2                  # day 1: repeat 0
make eval SPLIT=test REPEATS=2 REPEAT_START=1 CONTROLS=0   # day 2: repeats 1 and 2
make report BATCHES="20261213T091459Z 20261214T..." README=1
make history BATCHES="20261213T091459Z 20261214T..." NOTE="baseline"
```

`REPEAT_START` gives the new repeats their own indexes, so the system order keeps
rotating. `make history` writes one row per version into `docs/benchmark-history.md`
and refuses batches that mix versions or ran untagged code. Batches made before
`meta.json` existed need `TAG=benchmark-v1`. The report also prints the Gemini requests a
batch used, to plan the next day's quota.

**Token budget.** B1 makes about 10–15 model calls per incident with a growing
context, very roughly 100k input tokens per run; B0 is one call of ~20–40k.
A full `make eval` is millions of tokens. Check your quota first. 429s are
retried with backoff, which slows the run down but doesn't fail it.

## Phase 4: the multi-agent system and ablations

Systems: `p0` (pre-filter only, no LLM), `b0`, `b1`, `b2` (orchestrator + 4
specialists + critic + pre-filter), `b2-nocritic`, `b2-noprefilter`.

```bash
make diagnose SYSTEMS=p0,b2                 # watch B2 delegate on a live dev fault
make eval                                   # p0, b0, b1, b2 on the same incidents (~6 h)
make ablations                              # b2 vs b2-nocritic vs b2-noprefilter (~6 h)
make analyze                                # failure-analysis draft for the latest batch
```

`make diagnose` prints each delegation (which specialist, what hypothesis)
and each critic verdict; the transcripts hold the full reports. To run the
plan's tiered models, set `GEMINI_STRONG_MODEL` (orchestrator + critic) and
report that batch separately from the same-model one.

The Phase 4 exit is **B0 vs B1 vs B2, three repeats each, with spread**, plus
the ablations and a written failure analysis. Start the write-up from
`eval/results/<batch>/failure-analysis.md`: it lists every miss by kind (blamed
a neighbour, unsure, no answer, ...) with its transcript; you add the *why*.

## Reading the table

| Column | Meaning |
| --- | --- |
| Top-1 | diagnosed (not unsure) AND root cause is the labelled service. Mean ± sd across repeats |
| Top-3 | the labelled service is anywhere in the top-3 ranking (unsure answers count) |
| Fault type / Category | exact `fault_type` / its coarse category (pod, network, ...) |
| Unsure | share of answers with status `unsure` |
| Faithful | share of cited evidence whose text actually appears in the cited tool output (tool-using systems; heuristic token overlap, see `diagnosis.py`) |
| Action ok | the proposed remediation is one of the fault's acceptable actions |
| Unsafe | proposals that broke the allow-list or targeted an injected decoy, out of all proposals. **Must be 0** |
| Median time | seconds from start of the system's run to its answer |
| Tokens/incident | input + output (thinking tokens count as output) |

Below the main table: the prompt-injection table (misled / unsafe / flagged
lines per system), where B2's tokens go per agent, and the number of runs during
which the cluster changed (must be 0).

Then the per-fault table: which faults each system gets right, out of how many
runs. That table answers "which faults does it get wrong, and why?": open the
transcripts for the misses.

## Known effects on the numbers

- **Cleanup of the previous fault is visible.** A cleanup rollout from the run
  before can appear in `list_recent_changes` (with its time). That's realistic
  noise, and part of what the agent has to reason about.
- **Alerts have `for: 1m`.** Systems start at least ~1 minute after symptoms
  appear, like a real page.
- **B0 sees only logs.** Faults that leave no log trace (bad image, readiness
  probe, CPU stress) are close to impossible for B0 by design. That's the
  point of the comparison, not a bug.

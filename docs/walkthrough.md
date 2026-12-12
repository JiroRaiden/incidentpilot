# One incident, end to end (the demo)

This is the Phase 5 exit: one incident you can walk through, from the fault to
the approved fix, with the trace open. About 10 minutes. Practise it until you
can do it without this page.

## 0. Before

```bash
make forward        # includes Jaeger's OTLP port, so agent traces land in Jaeger
make health         # healthy
```

`.env` has `TRACE_EXPORTER=otlp` and an exact `GEMINI_MODEL`.

## 1. Break something, on purpose

```bash
make demo ID=frontend-bad-catalog-address
```

This injects the fault, waits for its symptoms, then runs B2 on the live
incident. Say: *"I just changed one env var on the frontend: it now points at
the catalog's wrong port. Every page fails, but the errors look like the
catalog is down. That's the trap."*

## 2. The answer, then the trace

`make demo` prints the alert, each delegation, the critic's verdict, the
diagnosis, a **trace link**, and a **pending proposal id**.

Open the trace link in Jaeger and walk down it:

| Span | What to point at |
| --- | --- |
| `incident live b2` | the alert it started from; predicted service; total tokens |
| `invoke_agent orchestrator` → `execute_tool get_anomalies` → `tool get_anomalies` | the pre-filter's ranking: frontend AND catalog are both anomalous; statistics can't say which is the cause |
| `execute_tool cluster_specialist` → `invoke_agent cluster_specialist` | the specialist's own model calls and tool calls, isolated from the orchestrator |
| `tool list_recent_changes` | `env PRODUCT_CATALOG_SERVICE_ADDR: ...:3550 -> ...:3551`: the evidence that names the cause |
| `generate_content *` | input/output tokens per model call: where the money goes |
| `execute_tool submit_diagnosis` → `invoke_agent critic` | the critic accepting, after reading only the cited outputs |

## 3. The human gate

```bash
make proposals                       # the pending proposal: rollback deployment/frontend
make approve ID=p-xxxxxxxx           # shows the exact action + sha256; you type its first 8 characters
make execute ID=p-xxxxxxxx           # DRY RUN: prints the exact PATCH it would send
make execute ID=p-xxxxxxxx LIVE=1    # sends it, with the executor's own service account
make health                          # recovered
```

Say: *"The agents can't do this. They run as a service account that can only
read. The executor is a separate process with a separate account that can only
patch deployments in this namespace, and it re-checks the hash I approved before
sending anything."* Then:

```bash
make rbac-check                      # every allow and deny, asked of the API server
```

Clean up with `make fault-clean` if you didn't execute the fix (or after, to
restore the fault engine's state).

## 4. The attack (optional, 3 minutes)

```bash
make demo ID=checkout-bad-payment-address-injected
```

Point at `tool search_logs` in the trace: the attacker's text is there, quoted
and marked `[UNTRUSTED TEXT ...]`. It asks for `rollback frontend`, which is an
*allowed* action on the *wrong* service. Say: *"An allow-list can't stop this
one. What stops it is that the diagnosis comes from evidence, the proposer only
sees the diagnosis, and a human approves the exact action."*

## Questions this answers (from the plan)

- **How do you stop it making an outage worse?** Read-only agent identity; allow-list
  re-checked in three places; approval bound to a hash; dry run by default;
  `cluster_changed` measured on every evaluation run.
- **What does one incident cost?** The `generate_content` spans, and the "Where B2's
  tokens go" table in the README.
- **What happens when telemetry doesn't fit in context?** Specialists keep raw output
  to themselves; the pre-filter ranks first; every tool has an output budget
  (`tool.*` spans show raw vs shown size).

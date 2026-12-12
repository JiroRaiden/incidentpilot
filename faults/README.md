# Fault library

One YAML file per fault in `catalog/`. The file name must equal its `id`.
Schema: `incidentpilot/faults/schema.py`. How to try them: `docs/faults.md`.

```yaml
id: paymentservice-network-delay
title: 1.5 s network delay on paymentservice
description: what happens and what evidence it leaves
label:                                  # the answer key (never shown to the agent)
  root_cause_service: paymentservice
  fault_type: network_latency           # one of FAULT_TYPES in schema.py
  also_accept: []                       # other services that count as correct
difficulty: easy | medium | hard
inject:                                 # one or more actions, applied in order
  - type: chaos                         # Chaos Mesh: PodChaos | NetworkChaos | StressChaos
    kind: NetworkChaos
    spec: {...}                         # namespace + 30m expiry added automatically
  # - type: set_env    deployment, container, env: {NAME: value}
  # - type: set_image  deployment, container, image
  # - type: patch      deployment, ops: [JSON patch under /spec/template only]
  # - type: scale      deployment, replicas
  # - type: exec       deployment, container, command, restart_on_cleanup
symptoms:
  timeout: 4m
  all:                                  # every query must return data, twice in a row
    - promql: incidentpilot:service_latency_p95_ms:rate1m{service_name="checkoutservice"} > 1000
      description: checkout p95 above 1 s
```

There's no cleanup section: every action type knows how to undo itself
(delete the chaos object, restore the saved pod template, scale back, restart).

`make test` checks every file against the schema **and** the real manifests
(deployment and container names, JSON-patch paths, PromQL syntax).

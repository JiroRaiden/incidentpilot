#!/usr/bin/env bash
# Local environment: a kind cluster plus the full stack (scripts/stack-up.sh).
# Safe to re-run: every step is idempotent.
#
#   1. kind cluster "incidentpilot"
#   2. observability namespace: kube-prometheus-stack, Jaeger, Loki,
#      OTel Collector, Alloy, then IncidentPilot's PodMonitor + rules
#   3. chaos-mesh namespace: Chaos Mesh (fault injection, Phase 2)
#   4. boutique namespace: Online Boutique (kustomize overlay)
#
# First run downloads roughly 4 GB of images; expect 10-20 minutes.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=incidentpilot

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

step "Checking prerequisites"
scripts/check-prereqs.sh

step "kind cluster '$CLUSTER'"
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "already exists"
else
  kind create cluster --config infra/kind-config.yaml --wait 120s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

CONTEXT="kind-$CLUSTER" scripts/stack-up.sh

cat <<'EOF'

Next:
  make forward   # port-forward the UIs and APIs to localhost
  make verify    # wait ~2 minutes for metrics to accumulate, then check all signals

  Shop        http://localhost:8080
  Grafana     http://localhost:3000   (admin / incidentpilot)
  Prometheus  http://localhost:9090
  Jaeger      http://localhost:16686
EOF

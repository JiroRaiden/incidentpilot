#!/usr/bin/env bash
# Installs (or updates) the whole stack into an existing cluster:
#   observability (kube-prometheus-stack, Jaeger, Loki, OTel Collector, Alloy, our rules),
#   Chaos Mesh, Online Boutique, and the reader/executor identities.
# Used by cluster-up.sh (kind) and gke-up.sh (GKE). Idempotent.
#
#   CONTEXT=<kube context> scripts/stack-up.sh
set -euo pipefail
cd "$(dirname "$0")/.."

CONTEXT=${CONTEXT:?set CONTEXT to the kube context to install into}
OBS_NS=observability
APP_NS=boutique
TIMEOUT=${TIMEOUT:-15m}
export CONTEXT

# Chart versions are pinned so a rebuild next month gives the same stack.
# Bump deliberately, and note why in docs/design.md.
KPS_VERSION=${KPS_VERSION:-93.11.0}      # kube-prometheus-stack
LOKI_VERSION=${LOKI_VERSION:-7.7.0}
ALLOY_VERSION=${ALLOY_VERSION:-1.16.0}
OTEL_VERSION=${OTEL_VERSION:-0.183.2}    # opentelemetry-collector
CHAOS_MESH_VERSION=${CHAOS_MESH_VERSION:-2.8.0}
KPS_EXTRA_VALUES=${KPS_EXTRA_VALUES:-}   # e.g. the GKE Alertmanager webhook config

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
k() { kubectl --context "$CONTEXT" "$@"; }
h() { helm --kube-context "$CONTEXT" "$@"; }

step "Helm repositories"
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update >/dev/null
helm repo add grafana https://grafana.github.io/helm-charts --force-update >/dev/null
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts --force-update >/dev/null
helm repo add chaos-mesh https://charts.chaos-mesh.org --force-update >/dev/null
helm repo update >/dev/null

k create namespace "$OBS_NS" --dry-run=client -o yaml | k apply -f - >/dev/null

# Order matters: kube-prometheus-stack installs the CRDs (PodMonitor,
# PrometheusRule) that later manifests use; Jaeger must exist before the
# collector starts exporting to it; Loki before Alloy.
step "kube-prometheus-stack $KPS_VERSION (Prometheus, Alertmanager, kube-state-metrics, Grafana)"
h upgrade --install kps prometheus-community/kube-prometheus-stack \
  --version "$KPS_VERSION" -n "$OBS_NS" \
  -f infra/observability/kube-prometheus-stack.values.yaml ${KPS_EXTRA_VALUES:+-f "$KPS_EXTRA_VALUES"} \
  --wait --timeout "$TIMEOUT"

step "Jaeger"
config_hash=$(sha256sum infra/observability/jaeger.yaml | cut -c1-12)
sed "s/incidentpilot\/config-hash: \"unset\"/incidentpilot\/config-hash: \"$config_hash\"/" \
  infra/observability/jaeger.yaml | k apply -f -
k -n "$OBS_NS" rollout status deployment/jaeger --timeout "$TIMEOUT"

step "Loki $LOKI_VERSION"
h upgrade --install loki grafana/loki \
  --version "$LOKI_VERSION" -n "$OBS_NS" \
  -f infra/observability/loki.values.yaml --wait --timeout "$TIMEOUT"

step "OpenTelemetry Collector $OTEL_VERSION"
h upgrade --install otel-collector open-telemetry/opentelemetry-collector \
  --version "$OTEL_VERSION" -n "$OBS_NS" \
  -f infra/observability/otel-collector.values.yaml --wait --timeout "$TIMEOUT"

step "Alloy $ALLOY_VERSION"
h upgrade --install alloy grafana/alloy \
  --version "$ALLOY_VERSION" -n "$OBS_NS" \
  -f infra/observability/alloy.values.yaml --wait --timeout "$TIMEOUT"

step "IncidentPilot PodMonitor + recording rules + alerts"
k apply -f infra/observability/incidentpilot-monitoring.yaml

step "Chaos Mesh $CHAOS_MESH_VERSION"
h upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
  --version "$CHAOS_MESH_VERSION" -n chaos-mesh --create-namespace \
  -f infra/chaos-mesh.values.yaml --wait --timeout "$TIMEOUT"

step "Online Boutique"
k apply -k infra/app
for d in $(k -n "$APP_NS" get deployments -o name); do
  k -n "$APP_NS" rollout status "$d" --timeout "$TIMEOUT"
done

step "Identities: read-only agents (Phase 3), executor (Phase 5)"
scripts/sa-kubeconfig.sh reader
scripts/sa-kubeconfig.sh executor

step "Stack ready in $CONTEXT"
k -n "$APP_NS" get pods

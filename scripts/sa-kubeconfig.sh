#!/usr/bin/env bash
# Writes .run/<role>.kubeconfig: the cluster's API server + a short-lived token
# for one of IncidentPilot's service accounts. Each process loads only its own
# file; none of them sees your admin credentials.
#
#   scripts/sa-kubeconfig.sh reader            agent tools (read-only)
#   scripts/sa-kubeconfig.sh executor          the executor (patch deployments only)
#   scripts/sa-kubeconfig.sh reader check      prove what the account can and can't do
#
# CONTEXT=<kube context> to target another cluster (default kind-incidentpilot).
set -euo pipefail
cd "$(dirname "$0")/.."

CONTEXT=${CONTEXT:-kind-incidentpilot}
ROLE=${1:-reader}
ACTION=${2:-write}
case "$ROLE" in reader|executor) ;; *) echo "usage: $0 reader|executor [write|check]"; exit 2 ;; esac
OUT=.run/$ROLE.kubeconfig
SA=incidentpilot-$ROLE
SA_NS=incidentpilot
DURATION=${TOKEN_DURATION:-24h}

write_kubeconfig() {
  kubectl --context "$CONTEXT" apply -f infra/rbac/reader.yaml >/dev/null   # also creates the namespace
  kubectl --context "$CONTEXT" apply -f "infra/rbac/$ROLE.yaml" >/dev/null
  server=$(kubectl config view --minify --context "$CONTEXT" -o jsonpath='{.clusters[0].cluster.server}')
  ca=$(kubectl config view --raw --minify --context "$CONTEXT" -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
  token=$(kubectl --context "$CONTEXT" -n "$SA_NS" create token "$SA" --duration "$DURATION")
  mkdir -p .run
  umask 077
  cat > "$OUT" <<KUBECONFIG
apiVersion: v1
kind: Config
clusters:
  - name: incidentpilot
    cluster:
      server: $server
      certificate-authority-data: $ca
users:
  - name: $SA
    user:
      token: $token
contexts:
  - name: $ROLE
    context: {cluster: incidentpilot, user: $SA, namespace: boutique}
current-context: $ROLE
KUBECONFIG
  echo "wrote $OUT (token valid for $DURATION)"
}

expectations() {
  # expected verb resource namespace [subresource]
  # (kubectl reads "pods/log" as "the pod named log", so subresources go in their own column)
  if [[ $ROLE == reader ]]; then
    cat <<'RULES'
yes get    pods                         boutique
yes list   deployments.apps             boutique
yes list   replicasets.apps             boutique
yes list   events                       boutique
no  get    secrets                      boutique
no  get    pods                         boutique   log
no  create pods                         boutique   exec
no  patch  deployments.apps             boutique
no  delete pods                         boutique
no  list   podchaos.chaos-mesh.org      boutique
no  list   networkchaos.chaos-mesh.org  boutique
no  list   pods                         observability
no  list   pods                         kube-system
RULES
  else
    cat <<'RULES'
yes patch  deployments.apps             boutique
yes patch  deployments.apps             boutique   scale
yes list   replicasets.apps             boutique
no  create deployments.apps             boutique
no  delete deployments.apps             boutique
no  delete pods                         boutique
no  create pods                         boutique   exec
no  get    secrets                      boutique
no  delete namespaces                   boutique
no  list   podchaos.chaos-mesh.org      boutique
no  patch  deployments.apps             observability
no  patch  deployments.apps             kube-system
RULES
  fi
}

check() {
  [[ -f $OUT ]] || write_kubeconfig
  echo "$SA:"
  fail=0
  while read -r expected verb resource ns sub; do
    extra=()
    [[ -n "$sub" ]] && extra=(--subresource "$sub")
    actual=$(kubectl --kubeconfig "$OUT" auth can-i "$verb" "$resource" -n "$ns" "${extra[@]}" 2>/dev/null || true)
    if [[ "$actual" == "$expected" ]]; then mark="OK  "; else mark="FAIL"; fail=1; fi
    shown=$resource${sub:+/$sub}
    printf '  %s can-i %-6s %-28s -n %-14s -> %s\n' "$mark" "$verb" "$shown" "$ns" "$actual"
  done < <(expectations)
  return $fail
}

case "$ACTION" in
  write) write_kubeconfig ;;
  check) check ;;
  *) echo "usage: $0 reader|executor [write|check]"; exit 2 ;;
esac

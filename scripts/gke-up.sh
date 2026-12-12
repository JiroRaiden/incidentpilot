#!/usr/bin/env bash
# Deploy IncidentPilot to GCP (GKE + Cloud Run + Cloud SQL + Secret Manager).
#
#   PROJECT_ID=my-project scripts/gke-up.sh
#
# Needs: gcloud (logged in: `gcloud auth login` and `gcloud auth application-default login`),
# terraform >= 1.6, kubectl, helm; GEMINI_API_KEY and GEMINI_MODEL in .env.
# Costs money while it runs (GKE nodes, Cloud SQL, an always-on Cloud Run instance):
# tear down with scripts/gke-down.sh when the demo is done.
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT_ID=${PROJECT_ID:?set PROJECT_ID}
# shellcheck source=/dev/null
if [[ -f .env ]]; then set -a; . ./.env; set +a; fi
: "${GEMINI_API_KEY:?GEMINI_API_KEY missing (.env)}"
: "${GEMINI_MODEL:?GEMINI_MODEL missing (.env)}"
[[ "$GEMINI_MODEL" == *-latest ]] && { echo "pin an exact GEMINI_MODEL, not an alias"; exit 1; }

TF=(terraform -chdir=infra/terraform)
VARS=(-var "project_id=$PROJECT_ID" -var "gemini_model=$GEMINI_MODEL" -var "gemini_strong_model=${GEMINI_STRONG_MODEL:-}")
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

step "1/7 Terraform: cluster, registry, database, secrets, service accounts"
"${TF[@]}" init -input=false >/dev/null
"${TF[@]}" apply -input=false -auto-approve "${VARS[@]}"
ZONE=$("${TF[@]}" output -raw zone)
CLUSTER=$("${TF[@]}" output -raw cluster_name)
REPO=$("${TF[@]}" output -raw image_repo)
REGION=${ZONE%-*}

step "2/7 Cluster credentials + full stack"
gcloud container clusters get-credentials "$CLUSTER" --zone "$ZONE" --project "$PROJECT_ID"
CONTEXT="gke_${PROJECT_ID}_${ZONE}_${CLUSTER}"
CONTEXT=$CONTEXT scripts/stack-up.sh
k() { kubectl --context "$CONTEXT" "$@"; }

step "3/7 Internal load balancers for the telemetry backends (reachable from Cloud Run via the VPC)"
declare -A IPS
for spec in "kps-prometheus 9090 prometheus" "kps-alertmanager 9093 alertmanager" "loki 3100 loki" "jaeger 16686 jaeger"; do
  read -r svc port key <<<"$spec"
  k -n observability expose service "$svc" --name "$svc-internal" --type LoadBalancer --port "$port" \
      --target-port "$port" --dry-run=client -o yaml \
    | k annotate -f - --local networking.gke.io/load-balancer-type=Internal -o yaml \
    | k apply -f - >/dev/null
  for _ in $(seq 60); do
    ip=$(k -n observability get svc "$svc-internal" -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
    [[ -n "$ip" ]] && break
    sleep 5
  done
  [[ -n "$ip" ]] || { echo "no IP for $svc-internal"; exit 1; }
  IPS[$key]=$ip
  echo "  $key -> $ip"
done

step "4/7 Secrets: kubeconfigs for the two service accounts, Gemini key"
k apply -f infra/gke/sa-tokens.yaml >/dev/null
server=$(kubectl config view --minify --context "$CONTEXT" -o jsonpath='{.clusters[0].cluster.server}')
ca=$(kubectl config view --raw --minify --context "$CONTEXT" -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
for role in reader executor; do
  token=""
  for _ in $(seq 30); do
    token=$(k -n incidentpilot get secret "incidentpilot-$role-token" -o jsonpath='{.data.token}' | base64 -d)
    [[ -n "$token" ]] && break
    sleep 2
  done
  printf 'apiVersion: v1\nkind: Config\nclusters:\n  - name: gke\n    cluster: {server: %s, certificate-authority-data: %s}\nusers:\n  - name: %s\n    user: {token: %s}\ncontexts:\n  - name: %s\n    context: {cluster: gke, user: %s, namespace: boutique}\ncurrent-context: %s\n' \
    "$server" "$ca" "$role" "$token" "$role" "$role" "$role" \
    | gcloud secrets versions add "incidentpilot-$role-kubeconfig" --project "$PROJECT_ID" --data-file=- >/dev/null
  echo "  incidentpilot-$role-kubeconfig updated"
done
printf %s "$GEMINI_API_KEY" | gcloud secrets versions add incidentpilot-gemini-api-key --project "$PROJECT_ID" --data-file=- >/dev/null
echo "  incidentpilot-gemini-api-key updated"

step "5/7 Build and push the image (Cloud Build)"
TAG=$(date -u +%Y%m%d%H%M%S)
IMAGE="$REPO/incidentpilot:$TAG"
gcloud builds submit --project "$PROJECT_ID" --region "$REGION" --tag "$IMAGE" .

step "6/7 Terraform: Cloud Run service + executor job"
"${TF[@]}" apply -input=false -auto-approve "${VARS[@]}" -var deploy_run=true -var "image=$IMAGE" \
  -var "backend_ips={prometheus=\"${IPS[prometheus]}\",alertmanager=\"${IPS[alertmanager]}\",loki=\"${IPS[loki]}\",jaeger=\"${IPS[jaeger]}\"}"
URL=$("${TF[@]}" output -raw service_url)

step "7/7 Point Alertmanager at the service"
mkdir -p .run
umask 077
sed -e "s|__SERVICE_URL__|$URL|" -e "s|__WEBHOOK_TOKEN__|$("${TF[@]}" output -raw webhook_token)|" \
  infra/gke/alertmanager-webhook.values.yaml.tmpl > .run/alertmanager-webhook.values.yaml
CONTEXT=$CONTEXT KPS_EXTRA_VALUES=.run/alertmanager-webhook.values.yaml scripts/stack-up.sh >/dev/null

cat <<EOF

Deployed.
  Approval page:  $URL   (any user name; password: terraform -chdir=infra/terraform output -raw approver_password)
  Traces:         Cloud Trace in project $PROJECT_ID
  Execute an approved proposal:
    gcloud run jobs execute incidentpilot-executor --region $REGION --args=<proposal-id> --wait          # dry run
    gcloud run jobs execute incidentpilot-executor --region $REGION --args=<proposal-id>,--live --wait
  Inject a fault:  KUBE_CONTEXT=$CONTEXT make fault-inject ID=redis-cart-down
  Tear down:       PROJECT_ID=$PROJECT_ID scripts/gke-down.sh
EOF

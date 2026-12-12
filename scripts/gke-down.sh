#!/usr/bin/env bash
# Destroy everything scripts/gke-up.sh created (cluster, database, service, job, secrets).
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT_ID=${PROJECT_ID:?set PROJECT_ID}
# shellcheck source=/dev/null
if [[ -f .env ]]; then set -a; . ./.env; set +a; fi
terraform -chdir=infra/terraform destroy -input=false -auto-approve \
  -var "project_id=$PROJECT_ID" -var "gemini_model=${GEMINI_MODEL:-unused}"
rm -f .run/alertmanager-webhook.values.yaml

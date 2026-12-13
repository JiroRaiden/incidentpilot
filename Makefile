SHELL := /bin/bash
PY ?= .venv/bin/python
CLUSTER := incidentpilot

.DEFAULT_GOAL := help
.PHONY: help venv prereqs gemini-smoke cluster cluster-down app forward forward-stop status verify \
	validate sim faults health fault-run faults-check fault-inject fault-clean reset \
	reader executor-kubeconfig rbac-check proposals approve execute serve demo gke-up gke-down diagnose eval eval-smoke eval-controls report history ablations analyze test lint

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# --- Phase 0 ----------------------------------------------------------------

venv: ## Create .venv and install the project with dev tools
	python3 -m venv .venv
	.venv/bin/pip install -q --upgrade pip
	.venv/bin/pip install -q -e '.[dev]'

prereqs: ## Check docker/kind/kubectl/helm and kernel limits
	@scripts/check-prereqs.sh

gemini-smoke: ## One hand-written Gemini tool-calling round trip
	$(PY) scripts/gemini_smoke.py

# --- Phase 1 ----------------------------------------------------------------

cluster: ## Create kind cluster + observability stack + Online Boutique
	scripts/cluster-up.sh

cluster-down: ## Delete the kind cluster (everything in it is lost)
	kind delete cluster --name $(CLUSTER)
	@scripts/port-forward.sh stop >/dev/null

app: ## Re-apply only the Online Boutique overlay
	kubectl --context kind-$(CLUSTER) apply -k infra/app

forward: ## Port-forward shop, Grafana, Prometheus, Alertmanager, Loki, Jaeger
	@scripts/port-forward.sh start

forward-stop: ## Stop all port-forwards
	@scripts/port-forward.sh stop

status: ## Pods in the app and observability namespaces
	kubectl --context kind-$(CLUSTER) get pods -n boutique
	kubectl --context kind-$(CLUSTER) get pods -n observability

verify: ## Phase 1 exit check: error rate, logs and one trace all visible
	$(PY) scripts/verify_stack.py

# --- Phase 2 ----------------------------------------------------------------
FAULTS := $(PY) faults/inject.py
HOLD ?= 60

faults: ## List the fault library (and validate every file)
	@$(FAULTS) list

health: ## Is the app healthy right now? (needs `make forward`)
	@$(FAULTS) health

fault-run: ## One full cycle by hand: make fault-run ID=payment-network-delay [HOLD=120]
	@test -n "$(ID)" || (echo "usage: make fault-run ID=<fault id>  (see make faults)"; exit 1)
	$(FAULTS) run $(ID) --hold $(HOLD)

faults-check: ## Phase 2 exit check: every fault shows symptoms and recovers (~1 h)
	$(FAULTS) run --all --hold 0

fault-inject: ## Inject and leave running: make fault-inject ID=...
	@test -n "$(ID)" || (echo "usage: make fault-inject ID=<fault id>"; exit 1)
	$(FAULTS) inject $(ID)

fault-clean: ## Undo the active fault
	$(FAULTS) clean

reset: ## Safety net: delete all chaos, restore every deployment from infra/app
	$(FAULTS) reset

# --- Phase 3 ----------------------------------------------------------------
REPEATS ?= 3
SPLIT ?= all
SYSTEMS ?= p0,b0,b1,b2
CONTROLS ?= 2
REPEAT_START ?= 0
SMOKE_FAULT ?= productcatalog-pod-failure

reader: ## Refresh the read-only agent kubeconfig (token lasts 24 h)
	scripts/sa-kubeconfig.sh reader

executor-kubeconfig: ## Refresh the executor's kubeconfig (patch deployments only)
	scripts/sa-kubeconfig.sh executor

rbac-check: ## Prove what the reader and executor accounts can and cannot do
	scripts/sa-kubeconfig.sh reader check && scripts/sa-kubeconfig.sh executor check

diagnose: ## Run the systems against the current incident (after make fault-inject)
	$(PY) eval/harness.py diagnose --systems $(SYSTEMS)

eval: ## Full benchmark, P0+B0+B1+B2 (15 faults x REPEATS, ~6 h) + results table into README
	$(PY) eval/harness.py run --split $(SPLIT) --repeats $(REPEATS) --repeat-start $(REPEAT_START) \
		--systems $(SYSTEMS) --controls $(CONTROLS)
	$(PY) eval/report.py --readme

eval-smoke: ## One dev fault, one repeat, all SYSTEMS: checks the whole pipeline (~8 min)
	$(PY) eval/harness.py run --faults $(SMOKE_FAULT) --repeats 1 --systems $(SYSTEMS) --allow-model-alias
	$(PY) eval/report.py

eval-controls: ## No-fault controls only: does any system invent an incident on a healthy shop? (N=3)
	$(PY) eval/harness.py run --faults none --controls $(or $(N),3) --systems $(SYSTEMS)
	$(PY) eval/report.py

report: ## Table for the latest batch, or BATCHES="a b" merged; README=1 also writes it into README.md
	$(PY) eval/report.py $(if $(BATCHES),--batch $(BATCHES)) $(if $(README),--readme)

history: ## Add a version's row to docs/benchmark-history.md: make history BATCHES="a b" NOTE="what changed"
	@test -n "$(BATCHES)" || (echo 'set BATCHES="<batch> ..." (all batches of one version)'; exit 1)
	$(PY) eval/report.py --batch $(BATCHES) --history "$(NOTE)" $(if $(TAG),--tag $(TAG))

ablations: ## B2 vs B2 without critic vs B2 without pre-filter, same incidents (~6 h)
	$(PY) eval/harness.py run --split $(SPLIT) --repeats $(REPEATS) --systems b2,b2-nocritic,b2-noprefilter
	$(PY) eval/report.py

analyze: ## Draft a failure analysis for the latest batch
	$(PY) eval/analyze.py

# --- Phase 5 ----------------------------------------------------------------

proposals: ## List pending proposals
	$(PY) -m incidentpilot.approval list

approve: ## Approve a proposal (you type its hash prefix): make approve ID=p-...
	@test -n "$(ID)" || (echo "usage: make approve ID=<proposal id>"; exit 1)
	$(PY) -m incidentpilot.approval approve $(ID)

execute: ## Run an approved proposal: dry run, or LIVE=1 to really change the cluster
	@test -n "$(ID)" || (echo "usage: make execute ID=<proposal id> [LIVE=1]"; exit 1)
	$(PY) -m incidentpilot.executor $(ID) $(if $(LIVE),--live,)

serve: ## Run the webhook + approval page locally on :8000
	WEBHOOK_TOKEN=$${WEBHOOK_TOKEN:-local} APPROVER_PASSWORD=$${APPROVER_PASSWORD:-local} \
	  .venv/bin/uvicorn --factory incidentpilot.service:app_from_env --port 8000

demo: ## The interview walkthrough: inject, diagnose with B2 (traced), then approve/execute by hand
	@test -n "$(ID)" || (echo "usage: make demo ID=frontend-bad-catalog-address"; exit 1)
	$(FAULTS) inject $(ID)
	$(PY) eval/harness.py diagnose --systems b2

gke-up: ## Deploy to GCP: PROJECT_ID=... make gke-up (costs money; see docs/deploy.md)
	scripts/gke-up.sh

gke-down: ## Destroy the GCP deployment
	scripts/gke-down.sh

# --- Always -----------------------------------------------------------------

test: ## Unit tests (no cluster needed)
	$(PY) -m pytest

validate: ## Check manifests, chaos objects and Helm values against official schemas
	$(PY) scripts/validate_manifests.py

sim: ## Offline end-to-end run of every CLI against a simulated cluster (~30 s)
	$(PY) tests/sim/run_all.py

lint: ## Lint YAML
	.venv/bin/yamllint -c .yamllint.yaml infra faults

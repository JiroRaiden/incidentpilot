#!/usr/bin/env bash
# Port-forwards the services you and the agents talk to.
#   scripts/port-forward.sh start | stop | status
#
# kubectl port-forward dies when the target pod restarts (for example after a
# fault restarts the frontend). Re-run `make forward` if a port stops answering;
# `start` replaces any forwards that are already running.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

RUN_DIR=.run
PID_FILE=$RUN_DIR/port-forward.pids
CONTEXT=${KUBE_CONTEXT:-kind-incidentpilot}

# namespace  service              local:remote   label
FORWARDS=(
  "boutique       frontend         8080:80      shop"
  "observability  kps-grafana      3000:80      grafana"
  "observability  kps-prometheus   9090:9090    prometheus"
  "observability  kps-alertmanager 9093:9093    alertmanager"
  "observability  loki             3100:3100    loki"
  "observability  jaeger           16686:16686  jaeger"
  "observability  jaeger           4317:4317    agent-traces"
)

stop() {
  if [[ -f $PID_FILE ]]; then
    while read -r pid; do kill "$pid" 2>/dev/null || true; done < "$PID_FILE"
    rm -f "$PID_FILE"
  fi
}

start() {
  stop
  mkdir -p "$RUN_DIR"
  for f in "${FORWARDS[@]}"; do
    read -r ns svc ports label <<<"$f"
    kubectl --context "$CONTEXT" -n "$ns" port-forward "svc/$svc" "$ports" \
      >"$RUN_DIR/pf-$label.log" 2>&1 &
    echo $! >> "$PID_FILE"
  done
  sleep 2
  status
}

status() {
  for f in "${FORWARDS[@]}"; do
    read -r ns svc ports label <<<"$f"
    local_port=${ports%%:*}
    if (echo > "/dev/tcp/127.0.0.1/$local_port") 2>/dev/null; then
      printf '  %-13s http://localhost:%-6s up\n' "$label" "$local_port"
    else
      printf '  %-13s http://localhost:%-6s DOWN (see %s/pf-%s.log)\n' "$label" "$local_port" "$RUN_DIR" "$label"
    fi
  done
}

case "${1:-start}" in
  start) start ;;
  stop) stop; echo "stopped" ;;
  status) status ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac

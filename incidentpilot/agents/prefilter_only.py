"""P0: the pre-filter alone, no LLM. Answer = the top-ranked service with a metric anomaly or an
error-level log surge; "healthy" if there is none.

Zero tokens, about a second. Every LLM system has to justify its cost against this.
"""

from __future__ import annotations

import time

from ..diagnosis import Diagnosis
from ..tools import Investigation, prefilter_for, tool_set
from .common import Incident, SystemResult

# Strongest signal of the top service -> a guess at the fault type.
TYPE_FROM_SIGNAL = {
    "oom_killed": "memory_exhaustion",
    "memory_vs_limit": "memory_exhaustion",
    "cpu_throttle_ratio": "cpu_exhaustion",
    "waiting_containers": "crash_loop",
    "restarts": "crash_loop",
    "not_ready_pods": "pod_failure",
    "latency_p95_ms": "network_latency",
    "request_rate": "network_partition",
    "error_ratio": "pod_failure",
    "available_replicas": "pod_failure",
}
BACKING_STORES = {"redis-cart"}


def run_prefilter_only(incident: Incident, inv: Investigation) -> SystemResult:
    start = time.perf_counter()
    inv.incident_started_at = inv.incident_started_at or incident.started_at
    tool_set(inv)["get_anomalies"]()            # records the pre-filter output in the transcript
    p = prefilter_for(inv)
    result = SystemResult(system="p0", model="none", diagnosis=None, tool_calls=list(inv.calls))
    # Only metric anomalies and error-level log surges count as a problem. A handful of new
    # info-level lines (e.g. "[Recv ListRecommendations] <product ids>") once made P0 name a
    # service on a healthy cluster; on its own that's noise, not an incident.
    notable = {a.service for a in p.metrics} | {a.service for a in p.logs if a.errorish}
    ranking = [(s, score) for s, score in p.ranking if s in notable]
    if ranking:
        top = ranking[0][0]
        signal = next((a.signal for a in p.metrics if a.service == top), "")
        fault_type = TYPE_FROM_SIGNAL.get(signal, "")
        if top in BACKING_STORES and fault_type == "pod_failure":
            fault_type = "dependency_unavailable"
        result.diagnosis = Diagnosis(
            status="diagnosed", root_cause_service=top, fault_type=fault_type,
            confidence=0.0, ranked_services=[s for s, _ in ranking[:3]],
            summary=f"highest anomaly score; strongest signal {signal or 'error log templates'}")
    else:
        why = "only info-level log changes" if p.ranking else "no anomalies above threshold"
        result.diagnosis = Diagnosis(status="healthy", summary=f"nothing notable: {why}")
    result.wall_s = time.perf_counter() - start
    return result

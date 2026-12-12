"""scripts/verify_stack.py against mocked backends: healthy stack and dead stack."""

import importlib.util
import sys
from pathlib import Path

import httpx
import respx

from incidentpilot.config import Settings

spec = importlib.util.spec_from_file_location(
    "verify_stack", Path(__file__).resolve().parents[1] / "scripts" / "verify_stack.py"
)
verify = importlib.util.module_from_spec(spec)
sys.modules["verify_stack"] = verify
spec.loader.exec_module(verify)

S = Settings(prometheus_url="http://p", loki_url="http://l", jaeger_url="http://j")


def vector(*items):
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": labels, "value": [1.0, str(value)]} for labels, value in items]}})


PROM_ANSWERS = {
    'kube_pod_info{namespace="boutique"}': vector(({"pod": "frontend-1"}, 1), ({"pod": "cart-1"}, 1)),
    'kube_pod_status_ready{namespace="boutique", condition="true"} == 0': vector(),
    'sum by (pod) (container_memory_working_set_bytes{namespace="boutique", container!=""})':
        vector(({"pod": "frontend-1"}, 3e7)),
    "incidentpilot:service_requests:rate1m":
        vector(({"service_name": "frontend"}, 4.2), ({"service_name": "paymentservice"}, 0.3)),
    "incidentpilot:service_error_ratio:rate1m":
        vector(({"service_name": "frontend"}, 0.0), ({"service_name": "paymentservice"}, 0.2)),
    "incidentpilot:service_latency_p95_ms:rate1m":
        vector(({"service_name": "frontend"}, 48.0), ({"service_name": "paymentservice"}, float("nan"))),
    'ALERTS{alertstate="firing", source="incidentpilot"}': vector(),
}

def _span(service, span_id, parent, name, start_ns, end_ns):
    span = {"traceId": "a1" * 16, "spanId": span_id, "name": name, "kind": 2,
            "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(end_ns)}
    if parent:
        span["parentSpanId"] = parent
    return {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
            "scopeSpans": [{"spans": [span]}]}


# Jaeger API v3 (OTLP JSON): one trace, frontend calling cartservice.
TRACE = {"resourceSpans": [_span("frontend", "0a" * 8, None, "GET /cart", 1000, 9_001_000),
                           _span("cartservice", "0b" * 8, "0a" * 8, "GetCart", 2000, 4_002_000)]}


def mock_healthy_stack():
    respx.get("http://p/-/ready").mock(return_value=httpx.Response(200))
    respx.get("http://p/api/v1/query").mock(
        side_effect=lambda request: PROM_ANSWERS[request.url.params["query"]])
    respx.get("http://p/api/v1/rules").mock(return_value=httpx.Response(200, json={
        "status": "success", "data": {"groups": [
            {"name": "incidentpilot.red", "rules": []}, {"name": "incidentpilot.alerts", "rules": []}]}}))
    respx.get("http://l/ready").mock(return_value=httpx.Response(200))
    respx.get("http://l/loki/api/v1/query_range").mock(return_value=httpx.Response(200, json={
        "status": "success", "data": {"resultType": "streams", "result": [
            {"stream": {"app": "frontend"}, "values": [["5", "request complete"]]}]}}))
    respx.get("http://j/").mock(return_value=httpx.Response(200))
    respx.get("http://j/api/v3/services").mock(return_value=httpx.Response(200, json={
        "services": ["frontend", "jaeger"]}))
    respx.get("http://j/api/v3/traces").mock(return_value=httpx.Response(200, json={"result": TRACE}))


@respx.mock
def test_healthy_stack_passes_and_renders():
    mock_healthy_stack()
    report = verify.run(S)
    statuses = {c.name: c.status for c in report.checks}
    assert report.ok, report.checks
    # paymentservice at 20% errors is a warning, not a failure: verify reports, it doesn't judge faults.
    assert statuses["healthy baseline (error ratio < 1%)"] == "WARN"
    text = verify.render(report)
    assert "paymentservice" in text and "20.0%" in text
    assert "frontend: GET /cart  9.0 ms" in text and "  cartservice: GetCart  4.0 ms" in text
    assert "Phase 1 exit criterion met." in text


@respx.mock
def test_dead_stack_fails_with_hints_instead_of_crashing():
    respx.route(host__in=["p", "l", "j"]).mock(side_effect=httpx.ConnectError("refused"))
    report = verify.run(S)
    assert not report.ok
    assert [c.name for c in report.checks] == ["prometheus reachable", "loki reachable", "jaeger reachable"]
    assert all("make forward" in c.detail for c in report.checks)

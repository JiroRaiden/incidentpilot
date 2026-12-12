import httpx
import pytest
import respx

from incidentpilot.backends import BackendError, JaegerClient, LokiClient, PrometheusClient
from incidentpilot.backends.jaeger import parse_trace
from incidentpilot.timeutil import TimeRange, parse_window

PROM = "http://prom.test"
LOKI = "http://loki.test"
JAEGER = "http://jaeger.test"


def test_parse_window():
    assert parse_window("90s") == 90
    assert parse_window("5m") == 300
    assert parse_window("2h") == 7200
    for bad in ["5", "m", "-5m", "5 minutes", "0m"]:
        with pytest.raises(ValueError):
            parse_window(bad)


def test_time_range_units():
    r = TimeRange.last("1m", now=1000.0)
    assert (r.start, r.end) == (940.0, 1000.0)
    assert r.end_ns == 1_000_000_000_000 and r.end_us == 1_000_000_000


@respx.mock
def test_prometheus_instant_vector():
    respx.get(f"{PROM}/api/v1/query").mock(return_value=httpx.Response(200, json={
        "status": "success",
        "data": {"resultType": "vector", "result": [
            {"metric": {"service_name": "cartservice"}, "value": [1700000000.0, "0.25"]},
        ]},
    }))
    samples = PrometheusClient(PROM).instant("incidentpilot:service_requests:rate1m")
    assert samples[0].labels == {"service_name": "cartservice"}
    assert samples[0].value == 0.25


@respx.mock
def test_prometheus_query_error_is_readable():
    respx.get(f"{PROM}/api/v1/query").mock(return_value=httpx.Response(400, json={
        "status": "error", "errorType": "bad_data", "error": "parse error",
    }))
    with pytest.raises(BackendError, match="prometheus: HTTP 400"):
        PrometheusClient(PROM).instant("rate(")


@respx.mock
def test_unreachable_backend_says_what_to_do():
    respx.get(f"{PROM}/api/v1/query").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(BackendError, match="make forward"):
        PrometheusClient(PROM).instant("up")


@respx.mock
def test_prometheus_rule_groups():
    respx.get(f"{PROM}/api/v1/rules").mock(return_value=httpx.Response(200, json={
        "status": "success",
        "data": {"groups": [{"name": "incidentpilot.alerts", "rules": [
            {"name": "ServiceHighErrorRate", "type": "alerting"}]}]},
    }))
    assert PrometheusClient(PROM).rule_groups() == {"incidentpilot.alerts": ["ServiceHighErrorRate"]}


@respx.mock
def test_loki_merges_streams_newest_first_and_limits():
    route = respx.get(f"{LOKI}/loki/api/v1/query_range").mock(return_value=httpx.Response(200, json={
        "status": "success",
        "data": {"resultType": "streams", "result": [
            {"stream": {"app": "cartservice"}, "values": [["3", "c3"], ["1", "c1"]]},
            # structured metadata may arrive as a third element
            {"stream": {"app": "frontend"}, "values": [["2", "f2", {"detected_level": "error"}]]},
        ]},
    }))
    lines = LokiClient(LOKI).query_range('{namespace="boutique"}', TimeRange(1, 2), limit=2)
    assert [line.line for line in lines] == ["c3", "f2"]
    assert route.calls.last.request.url.params["direction"] == "backward"


@respx.mock
def test_loki_rejects_metric_queries():
    respx.get(f"{LOKI}/loki/api/v1/query_range").mock(return_value=httpx.Response(200, json={
        "status": "success", "data": {"resultType": "matrix", "result": []},
    }))
    with pytest.raises(BackendError, match="metric query"):
        LokiClient(LOKI).query_range('rate({app="x"}[1m])', TimeRange(1, 2))


RAW_TRACE = {
    "traceID": "abc123",
    "processes": {"p1": {"serviceName": "frontend"}, "p2": {"serviceName": "checkoutservice"},
                  "p3": {"serviceName": "paymentservice"}},
    "spans": [
        {"spanID": "s2", "operationName": "PlaceOrder", "processID": "p2", "startTime": 110, "duration": 40000,
         "references": [{"refType": "CHILD_OF", "spanID": "s1"}], "tags": []},
        {"spanID": "s1", "operationName": "POST /cart/checkout", "processID": "p1", "startTime": 100,
         "duration": 52000, "references": [], "tags": [{"key": "http.status_code", "value": 500}]},
        {"spanID": "s3", "operationName": "Charge", "processID": "p3", "startTime": 120, "duration": 30000,
         "references": [{"refType": "CHILD_OF", "spanID": "s2"}],
         "tags": [{"key": "otel.status_code", "value": "ERROR"}]},
    ],
}


def test_parse_trace_root_errors_and_tree():
    trace = parse_trace(RAW_TRACE)
    assert trace.root.service == "frontend"
    assert trace.services == ["checkoutservice", "frontend", "paymentservice"]
    assert trace.has_error and trace.duration_ms == 52.0
    assert trace.tree() == [
        "frontend: POST /cart/checkout  52.0 ms",
        "  checkoutservice: PlaceOrder  40.0 ms",
        "    paymentservice: Charge  30.0 ms  ERROR",
    ]


@respx.mock
def test_jaeger_find_traces_error_filter():
    route = respx.get(f"{JAEGER}/api/traces").mock(return_value=httpx.Response(200, json={"data": [RAW_TRACE]}))
    traces = JaegerClient(JAEGER).find_traces("frontend", TimeRange(1, 2), errors_only=True)
    assert traces[0].trace_id == "abc123"
    params = route.calls.last.request.url.params
    assert params["tags"] == '{"error": "true"}' and params["start"] == "1000000"

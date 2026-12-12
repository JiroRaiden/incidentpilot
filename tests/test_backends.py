import httpx
import pytest
import respx

from incidentpilot.backends import BackendError, JaegerClient, LokiClient, PrometheusClient
from incidentpilot.backends.jaeger import parse_traces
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


# Jaeger API v3 answers in OTLP JSON: spans grouped by service (resource), ids in hex,
# times in nanoseconds, kind and status as enum numbers. Times below are in nanoseconds.
T1, T2 = "0af7651916cd43dd8448eb211c80319c", "4bf92f3577b34da6a3ce929d0e0e4736"


def _svc(name, *spans):
    return {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": name}}]},
            "scopeSpans": [{"scope": {"name": "x"}, "spans": list(spans)}]}


def _sp(trace, span, parent, name, start_us, dur_us, kind=2, error=False, **attrs):
    out = {"traceId": trace, "spanId": span, "name": name, "kind": kind,
           "startTimeUnixNano": str(start_us * 1000), "endTimeUnixNano": str((start_us + dur_us) * 1000),
           "attributes": [{"key": k, "value": {"intValue": str(v)} if isinstance(v, int) else {"stringValue": v}}
                          for k, v in attrs.items()],
           "status": {"code": 2, "message": "card declined"} if error else {}}
    if parent:
        out["parentSpanId"] = parent
    return out


OTLP_RESULT = {"resourceSpans": [
    _svc("checkoutservice", _sp(T1, "00f067aa0ba902b2", "00f067aa0ba902b1", "PlaceOrder", 110, 40000)),
    _svc("frontend", _sp(T1, "00f067aa0ba902b1", None, "POST /cart/checkout", 100, 52000, **{"http.status_code": 500}),
         _sp(T2, "00f067aa0ba902c1", None, "GET /", 900, 5000)),
    _svc("paymentservice", _sp(T1, "00f067aa0ba902b3", "00f067aa0ba902b2", "Charge", 120, 30000, error=True)),
]}


def test_parse_traces_groups_by_trace_and_builds_the_tree():
    traces = parse_traces(OTLP_RESULT)
    assert [t.trace_id for t in traces] == [T1, T2]
    trace = traces[0]
    assert trace.root.service == "frontend"
    assert trace.services == ["checkoutservice", "frontend", "paymentservice"]
    assert trace.has_error and trace.duration_ms == 52.0
    assert trace.tree() == [
        "frontend: POST /cart/checkout  52.0 ms",
        "  checkoutservice: PlaceOrder  40.0 ms",
        "    paymentservice: Charge  30.0 ms  ERROR",
    ]
    charge = next(s for s in trace.spans if s.operation == "Charge")
    assert charge.tags["otel.status_description"] == "card declined" and charge.tags["span.kind"] == "server"
    assert next(s for s in trace.spans if s.service == "frontend").tags["http.status_code"] == 500


def test_parse_traces_accepts_base64_ids_and_enum_names():
    raw = {"resourceSpans": [_svc("frontend", {
        "traceId": "CvdlGRbNQ92ESOshHIAxnA==", "spanId": "APBnqgupArE=", "name": "GET /",
        "kind": "SPAN_KIND_CLIENT", "startTimeUnixNano": "1000", "endTimeUnixNano": "3001000",
        "status": {"code": "STATUS_CODE_ERROR"}})]}
    (trace,) = parse_traces(raw)
    assert trace.trace_id == T1 and trace.spans[0].span_id == "00f067aa0ba902b1"
    assert trace.spans[0].tags["span.kind"] == "client" and trace.has_error and trace.duration_ms == 3.0


@respx.mock
def test_jaeger_services_uses_v3():
    respx.get(f"{JAEGER}/api/v3/services").mock(return_value=httpx.Response(200, json={
        "services": ["jaeger", "frontend", "checkoutservice"]}))
    assert JaegerClient(JAEGER).services() == ["checkoutservice", "frontend", "jaeger"]


@respx.mock
def test_jaeger_find_traces_v3_params_and_error_filter():
    route = respx.get(f"{JAEGER}/api/v3/traces").mock(return_value=httpx.Response(200, json={"result": OTLP_RESULT}))
    traces = JaegerClient(JAEGER).find_traces("frontend", TimeRange(1, 2), limit=4, errors_only=True,
                                              min_duration_ms=250)
    assert [t.trace_id for t in traces] == [T1]          # T2 has no error span, filtered in the client
    params = route.calls.last.request.url.params
    assert params["query.serviceName"] == "frontend"
    assert params["query.startTimeMin"] == "1970-01-01T00:00:01.000000Z"
    assert params["query.startTimeMax"] == "1970-01-01T00:00:02.000000Z"
    assert params["query.searchDepth"] == "20" and params["query.durationMin"] == "0.250s"


@respx.mock
def test_jaeger_no_match_is_an_empty_list_not_an_error():
    # Jaeger v3 answers a search that matched nothing with 404 "No traces found".
    respx.get(f"{JAEGER}/api/v3/traces").mock(return_value=httpx.Response(404, json={
        "error": {"grpcCode": 5, "httpCode": 404, "message": "No traces found"}}))
    assert JaegerClient(JAEGER).find_traces("frontend", TimeRange(1, 2)) == []


@respx.mock
def test_jaeger_get_trace_v3_and_not_found():
    respx.get(f"{JAEGER}/api/v3/traces/{T1}").mock(return_value=httpx.Response(200, json={"result": OTLP_RESULT}))
    assert JaegerClient(JAEGER).get_trace(T1).trace_id == T1
    respx.get(f"{JAEGER}/api/v3/traces/{T2}").mock(return_value=httpx.Response(404, json={"error": {}}))
    with pytest.raises(BackendError, match="not found"):
        JaegerClient(JAEGER).get_trace(T2)

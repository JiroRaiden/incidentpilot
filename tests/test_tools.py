"""The tools' output, with fake backends: grouping, hop math, diffs, redaction, budgets."""

import httpx
import pytest
import respx

from incidentpilot.backends import KubeReader
from incidentpilot.backends.base import BackendError
from incidentpilot.backends.jaeger import Span, Trace
from incidentpilot.backends.loki import LogLine
from incidentpilot.tools import Investigation, build_tools, redact
from incidentpilot.tools.base import fit, service_of_pod
from incidentpilot.tools.cluster import cluster_state, recent_changes, template_diff
from incidentpilot.tools.telemetry import get_traces, search_logs, service_overview

from .fakes import NOW, FakeJaeger, FakeKube, FakeLoki, FakeProm, backends, iso


def test_redaction_removes_the_answer_key():
    text = ("pod frontend-1 Running\n"
            "Warning Failed NetworkChaos/ip-paymentservice-network-delay-0: applied\n"
            "chaos-daemon injected netem\n"
            "checkout p95 1500ms")
    assert redact(text) == "pod frontend-1 Running\ncheckout p95 1500ms"


def test_budget_cuts_at_line_boundary_and_says_so():
    text = "\n".join(f"line {i:03d} " + "x" * 50 for i in range(200))
    shown, truncated = fit(text, 1000)
    assert truncated and len(shown) <= 1000
    assert shown.splitlines()[-1].startswith("... [truncated:")
    assert all(line.startswith(("line", "...")) for line in shown.splitlines())


def test_investigation_assigns_ids_records_and_enforces_limit():
    inv = Investigation(backends=backends(), max_calls=2, now=lambda: NOW)
    first = inv.call("t", {"a": 1}, lambda: "hello")
    second = inv.call("t", {}, lambda: (_ for _ in ()).throw(BackendError("loki", "down")))
    third = inv.call("t", {}, lambda: "never")
    assert first == "[c1] t(a=1)\n<tool_output>\nhello\n</tool_output>"
    assert second.startswith("[c2] t()\n<tool_output>\nerror: loki: down") and not inv.calls[1].ok
    assert third.startswith("[budget]") and len(inv.calls) == 2
    assert inv.output_of("c1") == first and inv.output_of("c9") is None


def test_identical_call_within_a_minute_reuses_the_result():
    clock = {"t": NOW}
    inv = Investigation(backends=backends(), now=lambda: clock["t"])
    fetched = []

    def fetch():
        fetched.append(1)
        return "pods: all ready"

    first = inv.call("get_cluster_state", {"namespace": "boutique"}, fetch)
    clock["t"] += 20
    again = inv.call("get_cluster_state", {"namespace": "boutique"}, fetch)
    assert len(fetched) == 1 and len(inv.calls) == 1             # not fetched, no new call id
    assert again.startswith("(identical to [c1] from 20s ago") and again.endswith(first)
    assert inv.cache["repeated_calls"] == 1
    inv.call("get_cluster_state", {"namespace": "other"}, fetch)  # different arguments: a real call
    clock["t"] += 61
    inv.call("get_cluster_state", {"namespace": "boutique"}, fetch)  # older than a minute: fetched again
    assert len(fetched) == 3 and [c.call_id for c in inv.calls] == ["c1", "c2", "c3"]
    inv.call("list_recent_changes", {"window": "1h"}, fetch)
    reused = inv.call("list_recent_changes", {"window": "60m"}, fetch)    # same length of time
    assert len(fetched) == 4 and reused.startswith("(identical to [c4]")


def test_service_of_pod():
    assert service_of_pod("paymentservice-5d8f9c7b6d-x2x9z") == "paymentservice"
    assert service_of_pod("redis-cart-7667674fc7-4bbhq") == "redis-cart"
    assert service_of_pod("not-a-pod-name") == "not-a-pod-name"


def test_overview_joins_metrics_per_service():
    prom = FakeProm({
        "service_requests": [({"service_name": "frontend"}, 4.0)],
        "service_error_ratio": [({"service_name": "frontend"}, 0.25)],
        "kube_pod_status_ready": [({"pod": "frontend-5d8f9c7b6d-x2x9z"}, 1.0)],
        "kube_pod_info": [({"pod": "frontend-5d8f9c7b6d-x2x9z"}, 1.0)],
        "restarts_total": [({"pod": "paymentservice-5d8f9c7b6d-aaaaa"}, 3.0)],
        "ALERTS": [({"alertname": "ServiceHighErrorRate", "service_name": "frontend"}, 1.0)],
    })
    text = service_overview(backends(prom=prom))
    frontend = next(line for line in text.splitlines() if line.startswith("frontend"))
    assert "4.00" in frontend and "25.0" in frontend and "1/1/" in frontend
    payment = next(line for line in text.splitlines() if line.startswith("paymentservice"))
    assert payment.split()[-3] == "3"  # restarts column
    assert "nospan" in next(line for line in text.splitlines() if line.startswith("cartservice"))
    assert "ServiceHighErrorRate frontend" in text


def test_search_logs_groups_repeats_and_parses_json():
    lines = [LogLine(int((NOW - i) * 1e9), {"app": "frontend"},
                     '{"message":"could not retrieve products","severity":"error",'
                     f'"error":"dial tcp 10.96.0.{i}:3551: connect: connection refused"}}')
             for i in range(1, 40)]
    lines.append(LogLine(int((NOW - 2) * 1e9), {"app": "frontend"}, '{"message":"request complete","severity":"debug"}'))
    loki = FakeLoki(lines)
    text = search_logs(backends(loki=loki), "frontend", pattern="retrieve", errors_only=True, now=NOW)
    assert "40 lines" in text and "2 distinct messages" in text
    top = text.splitlines()[1]
    assert top.startswith("39x frontend [error] could not retrieve products | error: dial tcp")
    assert '|~ `(?i)retrieve`' in loki.queries[0] and 'app="frontend"' in loki.queries[0]


def test_search_logs_rejects_unknown_service_and_escapes_pattern():
    with pytest.raises(ValueError, match="unknown service"):
        search_logs(backends(), "payments", now=NOW)
    loki = FakeLoki()
    search_logs(backends(loki=loki), "all", pattern="a.b`(c", now=NOW)
    assert loki.queries[0] == '{namespace="boutique", app=~".+"} |~ `(?i)a\\.b\\(c`'


def span(sid, parent, svc, op, dur_ms, kind="server", error=False):
    return Span(sid, parent, svc, op, 0, int(dur_ms * 1000), error, {"span.kind": kind})


def test_traces_separate_network_time_from_server_time():
    # frontend -> checkout (server 1600 ms) -> payment: caller 1550 ms, callee 5 ms => network
    trace = Trace("t1", [
        span("a", None, "frontend", "POST /cart/checkout", 1700),
        span("b", "a", "frontend", "hipstershop.CheckoutService/PlaceOrder", 1650, "client"),
        span("c", "b", "checkoutservice", "hipstershop.CheckoutService/PlaceOrder", 1600),
        span("d", "c", "checkoutservice", "hipstershop.PaymentService/Charge", 1550, "client"),
        span("e", "d", "paymentservice", "hipstershop.PaymentService/Charge", 5),
        span("f", "c", "checkoutservice", "hipstershop.CartService/GetCart", 3, "client"),
    ])
    text = get_traces(backends(jaeger=FakeJaeger([trace])), "frontend", now=NOW)
    assert "checkoutservice -> paymentservice hipstershop.PaymentService/Charge: 1 calls, 0 err, " \
           "caller 1550/1550, callee 5/5" in text
    assert "checkoutservice -> ? hipstershop.CartService/GetCart: 1 calls" in text
    assert "cartservice emits no spans" in get_traces(backends(), "cartservice", now=NOW)


def pod(name, ready=True, restarts=0, waiting=None, last=None, image="registry/x/payment:v0.10.7"):
    status = {"name": "server", "ready": ready, "restartCount": restarts, "image": image, "state": {}}
    if waiting:
        status["state"] = {"waiting": {"reason": waiting, "message": "back-off pulling image"}}
    if last:
        status["lastState"] = {"terminated": {"reason": last, "exitCode": 137, "finishedAt": iso(NOW - 40)}}
    return {"metadata": {"name": name, "creationTimestamp": iso(NOW - 300)},
            "status": {"phase": "Running", "containerStatuses": [status]}}


def deployment(name, revision, changed_ago, replicas=1):
    return {"metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": str(revision)}},
            "spec": {"replicas": replicas},
            "status": {"readyReplicas": 1, "updatedReplicas": 1, "availableReplicas": 1, "conditions": [
                {"type": "Progressing", "status": "True", "lastUpdateTime": iso(NOW - changed_ago)},
                {"type": "Available", "status": "True"}]}}


def replicaset(owner, revision, env):
    return {"metadata": {"name": f"{owner}-{revision}", "annotations": {"deployment.kubernetes.io/revision": str(revision)},
                         "ownerReferences": [{"kind": "Deployment", "name": owner}]},
            "spec": {"template": {"spec": {"containers": [
                {"name": "server", "image": "x:v1", "env": [{"name": k, "value": v} for k, v in env.items()]}]}}}}


def test_cluster_state_shows_waiting_oom_and_hides_chaos_events():
    kube = FakeKube(
        pods=[pod("adservice-5d8f9c7b6d-x2x9z", ready=False, waiting="ImagePullBackOff"),
              pod("paymentservice-5d8f9c7b6d-aaaaa", restarts=4, last="OOMKilled"),
              pod("loadgenerator-5d8f9c7b6d-bbbbb")],
        deployments=[deployment("adservice", 2, 60)],
        events=[
            {"type": "Warning", "reason": "Failed", "message": "Failed to pull image adservice:v0.10.7-rc1",
             "involvedObject": {"kind": "Pod", "name": "adservice-x", "apiVersion": "v1"},
             "lastTimestamp": iso(NOW - 50)},
            {"type": "Normal", "reason": "Applied", "message": "Successfully apply chaos",
             "involvedObject": {"kind": "NetworkChaos", "name": "x", "apiVersion": "chaos-mesh.org/v1alpha1"},
             "lastTimestamp": iso(NOW - 10)},
        ])
    text = cluster_state(backends(kube=kube), "boutique", NOW)
    assert "waiting ImagePullBackOff" in text
    assert "last terminated OOMKilled (exit 137) 40s ago" in text
    assert "Failed to pull image adservice:v0.10.7-rc1" in text
    assert "loadgenerator" not in text and "NetworkChaos" not in text and "Successfully apply" not in text
    with pytest.raises(ValueError, match="only namespace"):
        cluster_state(backends(kube=kube), "observability", NOW)


def test_cluster_state_separates_old_events_from_current_ones():
    probe = {"type": "Warning", "reason": "Unhealthy", "message": "Readiness probe failed: timeout",
             "involvedObject": {"kind": "Pod", "name": "productcatalogservice-x", "apiVersion": "v1"}}
    kube = FakeKube(pods=[pod("productcatalogservice-5d8f9c7b6d-aaaaa", restarts=13)],
                    events=[{**probe, "lastTimestamp": iso(NOW - 35 * 60)}])
    text = cluster_state(backends(kube=kube), "boutique", NOW)
    current, _, older = text.partition("Older notable events")
    assert "in the last 10 min" in current and "  none" in current
    assert "Readiness probe failed" not in current
    assert "may have recovered" in older and "Readiness probe failed" in older

    kube._events = [{**probe, "lastTimestamp": iso(NOW - 30)}]
    text = cluster_state(backends(kube=kube), "boutique", NOW)
    assert "Older notable events" not in text and "Readiness probe failed" in text


def test_recent_changes_diffs_the_rollout():
    kube = FakeKube(
        deployments=[deployment("frontend", 3, 120), deployment("cartservice", 1, 7200)],
        replicasets=[
            replicaset("frontend", 2, {"PRODUCT_CATALOG_SERVICE_ADDR": "productcatalogservice:3550"}),
            replicaset("frontend", 3, {"PRODUCT_CATALOG_SERVICE_ADDR": "productcatalogservice:3551"}),
        ],
        events=[{"reason": "ScalingReplicaSet", "message": "Scaled down replica set redis-cart-abc to 0 from 1",
                 "involvedObject": {"kind": "Deployment", "apiVersion": "apps/v1"}, "lastTimestamp": iso(NOW - 30)}])
    text = recent_changes(backends(kube=kube), "30m", NOW)
    lines = text.splitlines()
    assert lines[1].strip() == "30s ago Scaled down replica set redis-cart-abc to 0 from 1"
    assert "deployment/frontend rollout activity, now at revision 3 (changes vs revision 2):" in text
    assert "env PRODUCT_CATALOG_SERVICE_ADDR: 'productcatalogservice:3550' -> 'productcatalogservice:3551'" in text
    assert "cartservice" not in text  # last change 2 h ago, outside the window


def test_template_diff_catches_added_command_and_limits():
    old = {"spec": {"containers": [{"name": "server", "resources": {"limits": {"memory": "128Mi"}}}]}}
    new = {"spec": {"containers": [{"name": "server", "command": ["/app/v2"],
                                    "resources": {"limits": {"memory": "24Mi"}}}]}}
    diff = template_diff(old, new)
    assert any(d.startswith("command: None -> ['/app/v2']") for d in diff)
    assert any("24Mi" in d for d in diff)


def test_tool_functions_have_docstrings_and_call_ids():
    inv = Investigation(backends=backends(), now=lambda: NOW)
    tools = build_tools(inv)
    assert all(t.__doc__ and "Args:" in t.__doc__ for t in tools)
    out = {t.__name__: t for t in tools}["list_recent_changes"]()
    assert out.startswith("[c1] list_recent_changes(window='30m')\n<tool_output>\nno rollouts")


@respx.mock
def test_kube_reader_sends_token_and_explains_403():
    respx.get("https://k8s.test/api/v1/namespaces/boutique/pods").mock(
        return_value=httpx.Response(200, json={"items": [{"metadata": {"name": "p"}}]}))
    respx.get("https://k8s.test/api/v1/namespaces/boutique/events").mock(return_value=httpx.Response(403))
    reader = KubeReader("https://k8s.test", "tok", None, client=httpx.Client(base_url="https://k8s.test"))
    assert reader.pods() == [{"metadata": {"name": "p"}}]
    assert respx.calls.last.request.headers["Authorization"] == "Bearer tok"
    with pytest.raises(BackendError, match="forbidden"):
        reader.events()


def test_kube_reader_from_kubeconfig(tmp_path):
    import base64

    cfg = tmp_path / "reader.kubeconfig"
    cfg.write_text(f"""
clusters: [{{name: c, cluster: {{server: "https://127.0.0.1:6443", certificate-authority-data: {base64.b64encode(b"x").decode()}}}}}]
users: [{{name: u, user: {{token: abc}}}}]
""")
    with pytest.raises(Exception):  # "x" is not a real CA; proves the CA is actually loaded
        KubeReader.from_kubeconfig(cfg)
    with pytest.raises(BackendError, match="make reader"):
        KubeReader.from_kubeconfig(tmp_path / "missing")

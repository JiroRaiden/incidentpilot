"""Cross-file checks for infra/.

The stack is wired together by names: a service name in one file must match a
Helm release or fullnameOverride in another. A typo doesn't fail at install
time; it fails later as "no traces" or "no metrics". These tests catch that
without a cluster.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra"
OBS = INFRA / "observability"


def load(path: Path):
    return yaml.safe_load(path.read_text())


def load_all(path: Path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


UPSTREAM = load_all(INFRA / "app" / "upstream" / "kubernetes-manifests.yaml")
KUSTOMIZATION = load(INFRA / "app" / "kustomization.yaml")
OTEL = load(OBS / "otel-collector.values.yaml")
KPS = load(OBS / "kube-prometheus-stack.values.yaml")
ALLOY = load(OBS / "alloy.values.yaml")
JAEGER = load_all(OBS / "jaeger.yaml")
MONITORING = load_all(OBS / "incidentpilot-monitoring.yaml")
CLUSTER_UP = (ROOT / "scripts" / "stack-up.sh").read_text()
PORT_FORWARD = (ROOT / "scripts" / "port-forward.sh").read_text()

RELEASES = dict(
    (chart.split("/")[-1], release)
    for release, chart in re.findall(r"upgrade --install (\S+) (\S+)", CLUSTER_UP)
)


def upstream(kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in UPSTREAM if d["kind"] == kind}


def patches() -> list[dict]:
    return [yaml.safe_load(p["patch"]) for p in KUSTOMIZATION["patches"]]


def otel_service_host() -> str:
    return f"{OTEL['fullnameOverride']}.observability.svc.cluster.local"


def test_releases_parsed():
    assert RELEASES == {
        "kube-prometheus-stack": "kps", "loki": "loki",
        "opentelemetry-collector": "otel-collector", "alloy": "alloy", "chaos-mesh": "chaos-mesh",
    }


def test_chaos_mesh_is_fenced_to_the_app_namespace():
    values = load(INFRA / "chaos-mesh.values.yaml")
    assert values["controllerManager"]["enableFilterNamespace"] is True
    namespaces = {d["metadata"]["name"]: d for d in [load(INFRA / "app" / "namespace.yaml")]}
    assert namespaces["boutique"]["metadata"]["annotations"]["chaos-mesh.org/inject"] == "enabled"
    assert values["chaosDaemon"]["runtime"] == "containerd"


def test_all_upstream_deployments_are_kept():
    deleted = {(p["kind"], p["metadata"]["name"]) for p in patches() if p.get("$patch") == "delete"}
    assert deleted == {("Service", "frontend-external")}
    assert "frontend-external" in upstream("Service")
    assert len(upstream("Deployment")) == 12  # 10 services + redis-cart + loadgenerator
    assert {"shippingservice", "recommendationservice", "emailservice", "adservice",
            "redis-cart", "loadgenerator"} <= upstream("Deployment").keys()


def test_tracing_patches_target_real_containers_and_our_collector():
    deployments = upstream("Deployment")
    traced = [p for p in patches() if p["kind"] == "Deployment"]
    assert {p["metadata"]["name"] for p in traced} == {
        "frontend", "checkoutservice", "currencyservice", "emailservice",
        "paymentservice", "productcatalogservice", "recommendationservice",
    }
    for p in traced:
        name = p["metadata"]["name"]
        container = p["spec"]["template"]["spec"]["containers"][0]
        upstream_containers = {c["name"] for c in deployments[name]["spec"]["template"]["spec"]["containers"]}
        assert container["name"] in upstream_containers, name
        env = {e["name"]: e["value"] for e in container["env"]}
        assert env["ENABLE_TRACING"] == "1"
        assert env["OTEL_SERVICE_NAME"] == name
        assert env["COLLECTOR_SERVICE_ADDR"] == f"{otel_service_host()}:4317"


def test_collector_release_matches_fullname_override():
    # fullnameOverride only renames resources; the instance label stays the release name.
    assert RELEASES["opentelemetry-collector"] == OTEL["fullnameOverride"]


def test_collector_exports_to_jaeger_service():
    jaeger_svc = next(d for d in JAEGER if d["kind"] == "Service")
    ports = {p["name"]: p["port"] for p in jaeger_svc["spec"]["ports"]}
    endpoint = OTEL["config"]["exporters"]["otlp_grpc/jaeger"]["endpoint"]
    assert endpoint == f"{jaeger_svc['metadata']['name']}.observability.svc.cluster.local:{ports['otlp-grpc']}"


def test_collector_uses_current_exporter_names():
    # Chart 0.183 renames otlp -> otlp_grpc and otlphttp -> otlp_http (with a warning).
    for name in OTEL["config"]["exporters"]:
        assert name.split("/")[0] not in ("otlp", "otlphttp"), name


def test_collector_pipelines_reference_defined_components():
    cfg = OTEL["config"]
    pipelines = cfg["service"]["pipelines"]
    assert pipelines["logs"] is None
    defined = {
        "receivers": {"otlp"} | {k for k, v in cfg["receivers"].items() if v is not None} | set(cfg["connectors"]),
        "exporters": set(cfg["exporters"]) | set(cfg["connectors"]),
        "processors": {"memory_limiter", "batch"},  # chart defaults
    }
    for name, pipeline in pipelines.items():
        if pipeline is None:
            continue
        for section in ("receivers", "processors", "exporters"):
            assert set(pipeline[section]) <= defined[section], (name, section)
    for removed in ("jaeger", "zipkin", "prometheus"):
        assert cfg["receivers"][removed] is None


def test_recording_rules_use_spanmetrics_names():
    connector = OTEL["config"]["connectors"]["spanmetrics"]
    prefix = connector["namespace"].replace(".", "_")
    unit = {"ms": "milliseconds", "s": "seconds"}[connector["histogram"]["unit"]]
    rule = next(d for d in MONITORING if d["kind"] == "PrometheusRule")
    exprs = " ".join(r["expr"] for g in rule["spec"]["groups"] for r in g["rules"])
    metrics = set(re.findall(r"\b(traces_span_metrics_\w+)", exprs))
    assert metrics == {f"{prefix}_calls_total", f"{prefix}_duration_{unit}_bucket"}


def test_recording_rules_ignore_grpc_health_checks():
    # Kubelet gRPC probes are traced; counted as traffic they diluted checkout's error ratio
    # to 47% while every order failed (docs/failure-log.md). Every raw selector must drop them.
    rule = next(d for d in MONITORING if d["kind"] == "PrometheusRule")
    exprs = " ".join(r["expr"] for g in rule["spec"]["groups"] for r in g["rules"])
    selectors = re.findall(r"traces_span_metrics_\w+\{([^}]*)\}", exprs)
    assert selectors
    pattern = re.compile(r'span_name!~"([^"]+)"')
    for sel in selectors:
        found = pattern.search(sel)
        assert found, sel
        health = re.compile(found.group(1))
        assert health.fullmatch("grpc.health.v1.Health/Check")
        assert health.fullmatch("/grpc.health.v1.Health/Check")       # Python services
        assert health.fullmatch("grpc.grpc.health.v1.Health/Check")   # Node.js services
        assert not health.fullmatch("hipstershop.CheckoutService/PlaceOrder")
        assert not health.fullmatch("grpc.hipstershop.PaymentService/Charge")


def test_podmonitor_matches_collector_pod_and_port():
    pm = next(d for d in MONITORING if d["kind"] == "PodMonitor")
    labels = pm["spec"]["selector"]["matchLabels"]
    assert labels["app.kubernetes.io/instance"] == RELEASES["opentelemetry-collector"]
    port = pm["spec"]["podMetricsEndpoints"][0]["port"]
    assert OTEL["ports"][port]["enabled"] is True
    host_port = OTEL["config"]["exporters"]["prometheus"]["endpoint"].rsplit(":", 1)[1]
    assert int(host_port) == OTEL["ports"][port]["containerPort"]


def test_loki_and_jaeger_urls_match_services():
    loki_url = f"http://{RELEASES['loki']}.observability.svc.cluster.local:3100"
    alloy_cfg = ALLOY["alloy"]["configMap"]["content"]
    assert f'url = "{loki_url}/loki/api/v1/push"' in alloy_cfg
    sources = {d["name"]: d["url"] for d in KPS["grafana"]["additionalDataSources"]}
    assert sources["Loki"] == loki_url
    assert sources["Jaeger"] == "http://jaeger.observability.svc.cluster.local:16686"


def test_alloy_config_braces_balance():
    cfg = ALLOY["alloy"]["configMap"]["content"]
    code = re.sub(r'"[^"]*"|//.*', "", cfg)
    assert code.count("{") == code.count("}")
    assert code.count("[") == code.count("]")


def test_jaeger_config_is_wired():
    cm = next(d for d in JAEGER if d["kind"] == "ConfigMap")
    cfg = yaml.safe_load(cm["data"]["config.yaml"])
    store = cfg["exporters"]["jaeger_storage_exporter"]["trace_storage"]
    assert store in cfg["extensions"]["jaeger_storage"]["backends"]
    assert cfg["extensions"]["jaeger_query"]["storage"]["traces"] == store
    assert set(cfg["service"]["extensions"]) <= set(cfg["extensions"])
    deploy = next(d for d in JAEGER if d["kind"] == "Deployment")
    assert 'config-hash: "unset"' in (OBS / "jaeger.yaml").read_text()  # cluster-up.sh replaces this
    assert deploy["spec"]["template"]["metadata"]["annotations"]["incidentpilot/config-hash"] == "unset"


def test_port_forward_targets_exist():
    kps = KPS["fullnameOverride"]
    expected = {
        "frontend": "frontend" in upstream("Service"),
        f"{kps}-prometheus": True,
        f"{kps}-alertmanager": True,
        f"{RELEASES['kube-prometheus-stack']}-grafana": True,  # grafana subchart uses the release name
        RELEASES["loki"]: True,
        "jaeger": True,
    }
    for svc, exists in expected.items():
        assert exists, svc
        assert re.search(rf"\s{re.escape(svc)}\s", PORT_FORWARD), svc

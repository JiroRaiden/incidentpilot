"""Validate manifests, Chaos Mesh objects and Helm values against official schemas.

  make validate      (needs internet once; schemas are cached in .run/schemas)

Catches what kubectl/helm would reject, before you spend 15 minutes on `make cluster`:
  * every rendered Kubernetes object against the Kubernetes JSON schemas (strict: unknown fields fail)
  * PodMonitor / PrometheusRule against the Prometheus Operator CRDs
  * every Chaos Mesh object the fault library creates, exactly as the engine builds it,
    against Chaos Mesh's own v2.8.0 CRDs (made strict, like `kubectl apply` field validation)
  * Helm values merged with each chart's defaults (null deletes, like Helm) against the chart's
    values.schema.json at the pinned version, where the chart ships one
"""
import copy, json, sys, urllib.request
from pathlib import Path
import yaml
from jsonschema import Draft7Validator

REPO = Path(__file__).resolve().parents[1]
S = REPO / ".run" / "schemas"
sys.path.insert(0, str(REPO))
problems, checked = [], 0

R = "https://raw.githubusercontent.com"
K8S_VERSION = "v1.34.0"
DOWNLOADS = {
    **{f"k8s/{n}.json": f"{R}/yannh/kubernetes-json-schema/master/{K8S_VERSION}-standalone-strict/{n}.json"
       for n in ["deployment-apps-v1", "service-v1", "configmap-v1", "serviceaccount-v1", "role-rbac-v1",
                 "rolebinding-rbac-v1", "namespace-v1", "secret-v1"]},
    "crd/podmonitor_v1.json": f"{R}/datreeio/CRDs-catalog/main/monitoring.coreos.com/podmonitor_v1.json",
    "crd/prometheusrule_v1.json": f"{R}/datreeio/CRDs-catalog/main/monitoring.coreos.com/prometheusrule_v1.json",
    "crd/chaos-crd.yaml": f"{R}/chaos-mesh/chaos-mesh/v2.8.0/manifests/crd.yaml",
    "charts/otel.json": f"{R}/open-telemetry/opentelemetry-helm-charts/opentelemetry-collector-0.183.2/charts/opentelemetry-collector/values.schema.json",
    "charts/otel.values.yaml": f"{R}/open-telemetry/opentelemetry-helm-charts/opentelemetry-collector-0.183.2/charts/opentelemetry-collector/values.yaml",
    "charts/loki.json": f"{R}/grafana/loki/helm-loki-7.7.0/production/helm/loki/values.schema.json",
    "charts/loki.values.yaml": f"{R}/grafana/loki/helm-loki-7.7.0/production/helm/loki/values.yaml",
    "charts/chaosmesh.json": f"{R}/chaos-mesh/chaos-mesh/v2.8.0/helm/chaos-mesh/values.schema.json",
    "charts/chaosmesh.values.yaml": f"{R}/chaos-mesh/chaos-mesh/v2.8.0/helm/chaos-mesh/values.yaml",
}


def fetch() -> None:
    for rel, url in DOWNLOADS.items():
        target = S / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            print(f"downloading {rel}")
            with urllib.request.urlopen(url, timeout=60) as r:
                target.write_bytes(r.read())
    for d in yaml.safe_load_all((S / "crd/chaos-crd.yaml").read_text()):
        if d and d["spec"]["names"]["kind"] in ("NetworkChaos", "PodChaos", "StressChaos"):
            v = next(v for v in d["spec"]["versions"] if v["name"] == "v1alpha1")
            (S / f"crd/{d['spec']['names']['kind'].lower()}_v1alpha1.json").write_text(
                json.dumps(v["schema"]["openAPIV3Schema"]))


fetch()

def strict(schema):
    """Mimic kubectl's strict field validation: unknown fields are errors."""
    if isinstance(schema, dict):
        schema = {k: strict(v) for k, v in schema.items()}
        if "properties" in schema and "additionalProperties" not in schema \
                and not schema.get("x-kubernetes-preserve-unknown-fields"):
            schema["additionalProperties"] = False
        return schema
    if isinstance(schema, list):
        return [strict(v) for v in schema]
    return schema

K8S = {"Deployment": "deployment-apps-v1", "Service": "service-v1", "ConfigMap": "configmap-v1",
       "ServiceAccount": "serviceaccount-v1", "Role": "role-rbac-v1", "RoleBinding": "rolebinding-rbac-v1",
       "Namespace": "namespace-v1", "Secret": "secret-v1"}
CRD = {"PodMonitor": "podmonitor_v1", "PrometheusRule": "prometheusrule_v1", "NetworkChaos": "networkchaos_v1alpha1",
       "PodChaos": "podchaos_v1alpha1", "StressChaos": "stresschaos_v1alpha1"}
cache = {}
def validator(kind):
    if kind not in cache:
        if kind in K8S:
            schema = json.load(open(S / "k8s" / f"{K8S[kind]}.json"))
        else:
            schema = strict(json.load(open(S / "crd" / f"{CRD[kind]}.json")))
        cache[kind] = Draft7Validator(schema)
    return cache[kind]

def check(doc, where):
    global checked
    checked += 1
    for e in validator(doc["kind"]).iter_errors(doc):
        problems.append(f"{where}: {doc['kind']}/{doc.get('metadata',{}).get('name')}: "
                        f"{'/'.join(map(str, e.absolute_path))}: {e.message[:200]}")

def load_all(p):
    return [d for d in yaml.safe_load_all(Path(p).read_text()) if d]

# --- 1. render infra/app the way kustomize would (namespace, delete patch, env merge by name) ---
app = REPO / "infra/app"
kust = yaml.safe_load((app / "kustomization.yaml").read_text())
docs = []
for r in kust["resources"]:
    docs += load_all(app / r)
for p in kust["patches"]:
    patch = yaml.safe_load(p["patch"])
    if patch.get("$patch") == "delete":
        docs = [d for d in docs if not (d["kind"] == patch["kind"] and d["metadata"]["name"] == patch["metadata"]["name"])]
        continue
    target = next(d for d in docs if d["kind"] == patch["kind"] and d["metadata"]["name"] == patch["metadata"]["name"])
    for pc in patch["spec"]["template"]["spec"]["containers"]:
        c = next(c for c in target["spec"]["template"]["spec"]["containers"] if c["name"] == pc["name"])
        env = c.setdefault("env", [])
        for e in pc["env"]:
            existing = next((x for x in env if x["name"] == e["name"]), None)
            if existing: existing.clear(); existing.update(e)
            else: env.append(e)
for d in docs:
    if d["kind"] != "Namespace":
        d["metadata"]["namespace"] = kust["namespace"]
    check(d, "infra/app (rendered)")

# --- 2. plain manifests ---
for f in ["infra/rbac/reader.yaml", "infra/rbac/executor.yaml", "infra/observability/jaeger.yaml",
          "infra/observability/incidentpilot-monitoring.yaml", "infra/gke/sa-tokens.yaml"]:
    for d in load_all(REPO / f):
        check(d, f)

# --- 3. every Chaos Mesh object the fault library creates, exactly as the engine builds it ---
from incidentpilot.faults import load_catalog
from incidentpilot.faults.actions import chaos_manifest
from incidentpilot.faults.schema import ChaosAction
for fault in load_catalog().values():
    for i, a in enumerate(fault.inject):
        if isinstance(a, ChaosAction):
            check(chaos_manifest(a, fault.id, i, "boutique"), f"faults/{fault.id}")

# --- 4. Helm values: merged with chart defaults (null deletes a key), then the chart's schema ---
def coalesce(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        if v is None: out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict): out[k] = coalesce(out[k], v)
        else: out[k] = v
    return out
for name, ours in [("otel", "infra/observability/otel-collector.values.yaml"),
                   ("loki", "infra/observability/loki.values.yaml"), ("chaosmesh", "infra/chaos-mesh.values.yaml")]:
    merged = coalesce(yaml.safe_load(open(S / "charts" / f"{name}.values.yaml")), yaml.safe_load(open(REPO / ours)))
    checked += 1
    for e in Draft7Validator(json.load(open(S / "charts" / f"{name}.json"))).iter_errors(merged):
        problems.append(f"{ours}: {'/'.join(map(str, e.absolute_path))}: {e.message[:200]}")

print(f"checked {checked} objects and values files")
print("\n".join(problems) if problems else "no problems")
sys.exit(1 if problems else 0)

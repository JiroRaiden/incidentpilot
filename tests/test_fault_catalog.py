"""Every fault file checked against the schema AND the real app manifests.

These catch the mistakes that otherwise only show up on the cluster: a typo
in a deployment or container name, a JSON-patch index pointing at the wrong
field, a PromQL query that doesn't parse.
"""

from pathlib import Path

import promql_parser
import pytest
import yaml
from pydantic import ValidationError

from incidentpilot.faults.actions import chaos_manifest
from incidentpilot.faults.schema import (
    APP_SERVICES,
    FAULT_TYPES,
    ChaosAction,
    ExecAction,
    Fault,
    PatchAction,
    SetEnvAction,
    SetImageAction,
    load_catalog,
    load_fault,
)

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = [d for d in yaml.safe_load_all((ROOT / "infra/app/upstream/kubernetes-manifests.yaml").read_text()) if d]
DEPLOYMENTS = {d["metadata"]["name"]: d for d in MANIFESTS if d["kind"] == "Deployment"}
CATALOG = load_catalog()


def containers(deployment: str) -> dict[str, dict]:
    return {c["name"]: c for c in DEPLOYMENTS[deployment]["spec"]["template"]["spec"]["containers"]}


def resolve(doc, pointer: str):
    """Follow an RFC 6901 JSON pointer; KeyError/IndexError if it doesn't exist."""
    for part in pointer.lstrip("/").split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


def test_service_list_matches_manifests():
    assert APP_SERVICES == set(DEPLOYMENTS) - {"loadgenerator"}


def test_catalog_shape():
    assert len(CATALOG) >= 15
    categories = {f.label.category for f in CATALOG.values()}
    assert categories == set(FAULT_TYPES.values())
    for category in categories:
        assert sum(f.label.category == category for f in CATALOG.values()) >= 2, category
    assert {f.difficulty for f in CATALOG.values()} == {"easy", "medium", "hard"}


@pytest.mark.parametrize("fault", CATALOG.values(), ids=list(CATALOG))
def test_symptom_queries_parse(fault: Fault):
    for condition in fault.symptoms.all:
        promql_parser.parse(condition.promql)


@pytest.mark.parametrize("fault", CATALOG.values(), ids=list(CATALOG))
def test_actions_match_the_real_manifests(fault: Fault):
    for action in fault.inject:
        if isinstance(action, ChaosAction):
            apps = {action.spec["selector"]["labelSelectors"]["app"]}
            if "target" in action.spec:
                apps.add(action.spec["target"]["selector"]["labelSelectors"]["app"])
            for app in apps:
                pod_labels = DEPLOYMENTS[app]["spec"]["template"]["metadata"]["labels"]
                assert pod_labels.get("app") == app
        elif isinstance(action, (SetEnvAction, SetImageAction, ExecAction)):
            assert action.container in containers(action.deployment), (action.deployment, action.container)
        elif isinstance(action, PatchAction):
            deployment = DEPLOYMENTS[action.deployment]
            for op in action.ops:
                if op["op"] == "test":
                    assert resolve(deployment, op["path"]) == op["value"], op
                elif op["op"] in ("replace", "remove"):
                    resolve(deployment, op["path"])
                elif op["op"] == "add":
                    parent, _, _ = op["path"].rpartition("/")
                    resolve(deployment, parent)


def test_set_env_targets_existing_vars_or_known_flags():
    known_new_flags = {"EXTRA_LATENCY"}  # read by productcatalogservice but not set upstream
    for fault in CATALOG.values():
        for action in fault.inject:
            if isinstance(action, SetEnvAction):
                existing = {e["name"] for e in containers(action.deployment)[action.container].get("env", [])}
                assert set(action.env) <= existing | known_new_flags, fault.id


def test_chaos_manifest_is_pinned_and_expires():
    fault = CATALOG["checkout-payment-partition"]
    manifest = chaos_manifest(fault.inject[0], fault.id, 0, "boutique")
    assert manifest["apiVersion"] == "chaos-mesh.org/v1alpha1"
    assert manifest["metadata"] == {
        "name": "ip-checkout-payment-partition-0", "namespace": "boutique",
        "labels": {"incidentpilot/fault": "checkout-payment-partition"},
    }
    assert manifest["spec"]["selector"]["namespaces"] == ["boutique"]
    assert manifest["spec"]["target"]["selector"]["namespaces"] == ["boutique"]
    assert manifest["spec"]["duration"] == "15m"
    assert "namespaces" not in fault.inject[0].spec["selector"]  # the original isn't mutated

    no_duration = ChaosAction(type="chaos", kind="PodChaos", spec={
        "action": "pod-kill", "mode": "one", "selector": {"labelSelectors": {"app": "frontend"}}})
    assert chaos_manifest(no_duration, "x", 0, "boutique")["spec"]["duration"] == "30m"


# --- the schema rejects bad files --------------------------------------------

def _fault(**overrides):
    base = {
        "id": "demo", "title": "t", "description": "d", "difficulty": "easy",
        "label": {"root_cause_service": "frontend", "fault_type": "pod_failure",
                  "acceptable_actions": [{"type": "restart_deployment", "target": "frontend"}]},
        "inject": [{"type": "scale", "deployment": "frontend", "replicas": 0}],
        "symptoms": {"all": [{"promql": "up", "description": "x"}]},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("overrides, message", [
    ({"label": {"root_cause_service": "paymentsvc", "fault_type": "pod_failure"}}, "unknown service"),
    ({"label": {"root_cause_service": "frontend", "fault_type": "disk_full"}}, "fault_type"),
    ({"inject": [{"type": "scale", "deployment": "nope", "replicas": 0}]}, "unknown deployments"),
    ({"inject": [{"type": "chaos", "kind": "PodChaos", "spec": {"action": "pod-kill", "mode": "all",
                                                                "selector": {}}}]}, "labelSelectors"),
    ({"inject": [{"type": "chaos", "kind": "PodChaos", "spec": {
        "action": "pod-kill", "mode": "all",
        "selector": {"labelSelectors": {"app": "x"}, "namespaces": ["observability"]}}}]}, "namespaces"),
    ({"inject": [{"type": "patch", "deployment": "frontend",
                  "ops": [{"op": "replace", "path": "/spec/replicas", "value": 0}]}]}, "/spec/template"),
    ({"inject": [{"type": "scale", "deployment": "frontend", "replicas": 50}]}, "less than or equal"),
    ({"symptoms": {"timeout": "soon", "all": [{"promql": "up", "description": "x"}]}}, "bad window"),
    ({"surprise": 1}, "Extra inputs"),
])
def test_schema_rejects(overrides, message):
    with pytest.raises(ValidationError, match=message):
        Fault.model_validate(_fault(**overrides))


def test_file_name_must_match_id(tmp_path):
    path = tmp_path / "other-name.yaml"
    path.write_text(yaml.safe_dump(_fault()))
    with pytest.raises(ValueError, match="must match the file name"):
        load_fault(path)

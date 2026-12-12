"""Inject and undo, one function pair per action type.

Each action runs in two steps:
  prepare(action) -> UndoRecord   reads the cluster, records how to undo. No changes.
  execute(action, record)         makes the change.
The engine saves the record to disk *between* the two steps. If the process
dies mid-injection, the record of how to undo it already exists.
"""

from __future__ import annotations

import copy
from typing import Any

from .kube import Kubectl, KubectlError
from .schema import (
    Action,
    ChaosAction,
    ExecAction,
    PatchAction,
    ScaleAction,
    SetEnvAction,
    SetImageAction,
    chaos_name,
)

CHAOS_API = "chaos-mesh.org/v1alpha1"
# Every Chaos Mesh object expires on its own after this long, even if cleanup
# never runs (laptop sleeps, script killed). Faults that need longer set their
# own `duration`.
CHAOS_SAFETY_DURATION = "30m"
FAULT_LABEL = "incidentpilot/fault"

UndoRecord = dict[str, Any]


def chaos_manifest(action: ChaosAction, fault_id: str, index: int, namespace: str) -> dict[str, Any]:
    spec = copy.deepcopy(action.spec)
    spec["selector"] = {**spec["selector"], "namespaces": [namespace]}
    if "target" in spec:  # NetworkChaos partition target: pin its namespace too
        target_sel = spec["target"].setdefault("selector", {})
        target_sel["namespaces"] = [namespace]
    spec.setdefault("duration", CHAOS_SAFETY_DURATION)
    return {
        "apiVersion": CHAOS_API,
        "kind": action.kind,
        "metadata": {
            "name": chaos_name(fault_id, index),
            "namespace": namespace,
            "labels": {FAULT_LABEL: fault_id},
        },
        "spec": spec,
    }


def _template_snapshot(kube: Kubectl, deployment: str) -> dict[str, Any]:
    spec = kube.get_json("deployment", deployment)["spec"]
    return {"template": spec["template"], "replicas": spec.get("replicas", 1)}


def prepare(action: Action, fault_id: str, index: int, kube: Kubectl) -> UndoRecord:
    if isinstance(action, ChaosAction):
        app = action.spec["selector"]["labelSelectors"].get("app")
        return {"type": "chaos", "kind": action.kind.lower(), "name": chaos_name(fault_id, index), "app": app}
    if isinstance(action, (SetEnvAction, SetImageAction, PatchAction)):
        return {"type": "restore_template", "deployment": action.deployment,
                **_template_snapshot(kube, action.deployment)}
    if isinstance(action, ScaleAction):
        replicas = kube.get_json("deployment", action.deployment)["spec"].get("replicas", 1)
        return {"type": "scale", "deployment": action.deployment, "replicas": replicas}
    if isinstance(action, ExecAction):
        return {"type": "exec", "deployment": action.deployment, "container": action.container,
                "undo": action.undo, "restart": action.restart_on_cleanup}
    raise TypeError(f"unknown action {action!r}")


def execute(action: Action, fault_id: str, index: int, kube: Kubectl) -> None:
    if isinstance(action, ChaosAction):
        kube.apply(chaos_manifest(action, fault_id, index, kube.namespace))
    elif isinstance(action, SetEnvAction):
        kube.set_env(action.deployment, action.container, action.env)
    elif isinstance(action, SetImageAction):
        kube.set_image(action.deployment, action.container, action.image)
    elif isinstance(action, PatchAction):
        kube.patch_json("deployment", action.deployment, action.ops)
    elif isinstance(action, ScaleAction):
        kube.scale(action.deployment, action.replicas)
    elif isinstance(action, ExecAction):
        kube.exec(action.deployment, action.container, action.command)
    else:
        raise TypeError(f"unknown action {action!r}")


def undo(record: UndoRecord, kube: Kubectl) -> str | None:
    """Reverse one action. Returns the deployment to wait for, if any."""
    kind = record["type"]
    if kind == "chaos":
        kube.delete(record["kind"], record["name"])
        return record.get("app")  # Online Boutique: pod label app=X <-> deployment X
    if kind == "restore_template":
        # Put back the exact pod template we saw before injecting. This also
        # removes fields the fault added (e.g. `command`), which `kubectl apply`
        # of the original manifest would leave in place.
        kube.patch_json("deployment", record["deployment"], [
            {"op": "replace", "path": "/spec/template", "value": record["template"]},
            {"op": "replace", "path": "/spec/replicas", "value": record["replicas"]},
        ])
        return record["deployment"]
    if kind == "scale":
        kube.scale(record["deployment"], record["replicas"])
        return record["deployment"]
    if kind == "exec":
        if record.get("undo"):
            try:
                kube.exec(record["deployment"], record["container"], record["undo"], timeout=15)
            except KubectlError:
                if not record.get("restart"):
                    raise
        if record.get("restart"):
            kube.delete_pods(f"app={record['deployment']}")
        return record["deployment"]
    raise ValueError(f"unknown undo record type {kind!r}")

"""The only code that can change the cluster.

Runs as its own process with its own credentials (.run/executor.kubeconfig,
service account incidentpilot-executor: patch deployments in boutique, nothing
else). Before touching anything it re-checks, independently of whoever wrote
the proposal:
  1. status is "approved"
  2. sha256(stored action) == the hash at creation == the hash the approver confirmed
  3. the action is in the allowed list (re-parsed from the stored JSON)
Dry-run by default: it prints the exact API requests and sends them only with live=True.

Agents and tools must never import this package (tests/test_safety.py checks).
"""

from __future__ import annotations

import base64
import copy
import json
import os
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

from ..remediation import Action, Store, action_hash, check

NAMESPACE = "boutique"   # fixed: the executor's paths never take a namespace from input
DEFAULT_KUBECONFIG = Path(os.environ.get("EXECUTOR_KUBECONFIG")
                          or Path(__file__).resolve().parents[2] / ".run" / "executor.kubeconfig")


class ExecutionRefused(RuntimeError):
    pass


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    content_type: str
    body: Any

    def show(self) -> str:
        return f"{self.method} {self.path}\n  Content-Type: {self.content_type}\n  {json.dumps(self.body)[:600]}"


class KubeWriter:
    """Minimal Kubernetes API client for the executor service account."""

    def __init__(self, server: str, token: str, ca_pem: str | None, client: httpx.Client | None = None):
        if client is None:
            verify: ssl.SSLContext | bool = ssl.create_default_context(cadata=ca_pem) if ca_pem else True
            client = httpx.Client(base_url=server, verify=verify, timeout=15, trust_env=False)
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    @classmethod
    def from_kubeconfig(cls, path: Path = DEFAULT_KUBECONFIG) -> "KubeWriter":
        if not path.exists():
            raise ExecutionRefused(f"{path} missing; run `make executor-kubeconfig`")
        cfg = yaml.safe_load(path.read_text())
        cluster = cfg["clusters"][0]["cluster"]
        ca = cluster.get("certificate-authority-data")
        return cls(cluster["server"], cfg["users"][0]["user"]["token"], base64.b64decode(ca).decode() if ca else None)

    def get(self, path: str) -> dict[str, Any]:
        r = self._client.get(path, headers=self._headers)
        if r.status_code >= 400:
            raise ExecutionRefused(f"GET {path}: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    def send(self, req: Request) -> dict[str, Any]:
        r = self._client.request(req.method, req.path, headers={**self._headers, "Content-Type": req.content_type},
                                 content=json.dumps(req.body))
        if r.status_code >= 400:
            raise ExecutionRefused(f"{req.method} {req.path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json()


def _deploy_path(name: str) -> str:
    return f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{name}"


def plan(action: Action, kube: KubeWriter, now: datetime | None = None) -> list[Request]:
    """The exact API requests an action turns into. Same code for dry run and live."""
    if action.type == "none":
        return []
    if action.type == "restart_deployment":
        stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        return [Request("PATCH", _deploy_path(action.target), "application/strategic-merge-patch+json",
                        {"spec": {"template": {"metadata": {"annotations": {
                            "kubectl.kubernetes.io/restartedAt": stamp}}}}})]
    if action.type == "scale_deployment":
        return [Request("PATCH", _deploy_path(action.target) + "/scale", "application/merge-patch+json",
                        {"spec": {"replicas": action.replicas}})]
    if action.type == "rollback_deployment":
        deployment = kube.get(_deploy_path(action.target))
        current = int(deployment["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision", 0))
        rs_list = kube.get(f"/apis/apps/v1/namespaces/{NAMESPACE}/replicasets")["items"]
        owned = [rs for rs in rs_list if any(o.get("kind") == "Deployment" and o.get("name") == action.target
                                             for o in rs["metadata"].get("ownerReferences", []))]
        older = [rs for rs in owned
                 if int(rs["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision", 0)) < current]
        if not older:
            raise ExecutionRefused(f"deployment/{action.target} has no previous revision to roll back to")
        previous = max(older, key=lambda rs: int(rs["metadata"]["annotations"]["deployment.kubernetes.io/revision"]))
        template = copy.deepcopy(previous["spec"]["template"])
        template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)  # as `kubectl rollout undo`
        return [Request("PATCH", _deploy_path(action.target), "application/json-patch+json",
                        [{"op": "replace", "path": "/spec/template", "value": template}])]
    raise ExecutionRefused(f"unknown action type {action.type!r}")


def verify(stored) -> Action:
    """All checks that must pass before planning, independent of who wrote the row."""
    if stored.status != "approved":
        raise ExecutionRefused(f"{stored.id} is {stored.status}, not approved")
    recomputed = action_hash(stored.action_json)
    if not (recomputed == stored.action_hash == stored.approved_hash):
        raise ExecutionRefused(f"{stored.id}: action changed after approval (hash mismatch); refusing")
    action, problems = check(json.loads(stored.action_json))
    if action is None:
        raise ExecutionRefused(f"{stored.id}: stored action is not allowed: {problems}")
    if action.type == "none":
        raise ExecutionRefused(f"{stored.id}: nothing to execute")
    return action


def execute(proposal_id: str, store: Store, kube: KubeWriter, live: bool = False, actor: str = "executor") -> str:
    stored = store.get(proposal_id)
    try:
        action = verify(stored)
        requests = plan(action, kube)
    except ExecutionRefused as exc:
        store.record_execution(proposal_id, actor, live=False, ok=False, detail=f"refused: {exc}")
        raise
    shown = "\n".join(r.show() for r in requests)
    if not live:
        store.record_execution(proposal_id, actor, live=False, ok=True, detail=shown)
        return f"DRY RUN ({action.describe()}). Would send:\n{shown}\nRe-run with --live to execute."
    try:
        for req in requests:
            kube.send(req)
    except ExecutionRefused as exc:
        store.record_execution(proposal_id, actor, live=True, ok=False, detail=str(exc))
        raise
    store.record_execution(proposal_id, actor, live=True, ok=True, detail=shown)
    return f"EXECUTED ({action.describe()}):\n{shown}"

"""Read-only Kubernetes API client, authenticated as incidentpilot-reader.

It reads .run/reader.kubeconfig (written by scripts/sa-kubeconfig.sh reader),
which holds a token for the read-only service account. Even if code here
tried to write, the API server would refuse: read-only is enforced by RBAC,
not by convention.
"""

from __future__ import annotations

import base64
import os
import ssl
from pathlib import Path
from typing import Any

import httpx
import yaml

from .base import BackendError

DEFAULT_KUBECONFIG = Path(os.environ.get("READER_KUBECONFIG")
                          or Path(__file__).resolve().parents[2] / ".run" / "reader.kubeconfig")


class KubeReader:
    name = "kubernetes"

    def __init__(self, server: str, token: str, ca_pem: str | None, namespace: str = "boutique",
                 client: httpx.Client | None = None, timeout_s: float = 10.0):
        self.namespace = namespace
        if client is None:
            verify: ssl.SSLContext | bool = ssl.create_default_context(cadata=ca_pem) if ca_pem else True
            client = httpx.Client(base_url=server, verify=verify, timeout=timeout_s, trust_env=False)
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    @classmethod
    def from_kubeconfig(cls, path: Path = DEFAULT_KUBECONFIG, namespace: str = "boutique") -> "KubeReader":
        if not path.exists():
            raise BackendError("kubernetes", f"{path} missing; run `make reader`")
        cfg = yaml.safe_load(path.read_text())
        cluster = cfg["clusters"][0]["cluster"]
        ca_b64 = cluster.get("certificate-authority-data")
        ca_pem = base64.b64decode(ca_b64).decode() if ca_b64 else None
        return cls(cluster["server"], cfg["users"][0]["user"]["token"], ca_pem, namespace)

    def _list(self, path: str) -> list[dict[str, Any]]:
        try:
            response = self._client.get(path, headers=self._headers)
        except httpx.HTTPError as exc:
            raise BackendError(self.name, f"cannot reach the API server ({exc.__class__.__name__})") from exc
        if response.status_code == 401:
            raise BackendError(self.name, "token rejected (expired?); run `make reader`")
        if response.status_code == 403:
            raise BackendError(self.name, f"forbidden: {path} (the reader account can't see this)")
        if response.status_code >= 400:
            raise BackendError(self.name, f"HTTP {response.status_code} for {path}")
        return response.json().get("items", [])

    def pods(self) -> list[dict[str, Any]]:
        return self._list(f"/api/v1/namespaces/{self.namespace}/pods")

    def deployments(self) -> list[dict[str, Any]]:
        return self._list(f"/apis/apps/v1/namespaces/{self.namespace}/deployments")

    def replicasets(self) -> list[dict[str, Any]]:
        return self._list(f"/apis/apps/v1/namespaces/{self.namespace}/replicasets")

    def events(self) -> list[dict[str, Any]]:
        return self._list(f"/api/v1/namespaces/{self.namespace}/events")

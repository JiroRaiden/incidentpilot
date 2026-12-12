from __future__ import annotations

from typing import Any

import httpx


class BackendError(RuntimeError):
    """A backend was unreachable or rejected the query.

    The message is written to be shown to a human or an agent as-is, so it
    says which backend failed and what to check.
    """

    def __init__(self, backend: str, message: str):
        super().__init__(f"{backend}: {message}")
        self.backend = backend


class HTTPBackend:
    name = "backend"

    def __init__(self, base_url: str, timeout_s: float = 10.0, client: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout_s)

    def _get_json(self, path: str, params: dict[str, Any] | None = None, none_on_404: bool = False) -> Any:
        """GET path and parse JSON. With none_on_404, a 404 returns None instead of raising
        (some APIs, like Jaeger's v3 search, answer 404 when nothing matched)."""
        url = f"{self.base_url}{path}"
        try:
            response = self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise BackendError(
                self.name, f"cannot reach {url} ({exc.__class__.__name__}); is `make forward` running?"
            ) from exc
        if response.status_code == 404 and none_on_404:
            return None
        if response.status_code >= 400:
            raise BackendError(self.name, f"HTTP {response.status_code} from {path}: {response.text[:300]}")
        try:
            return response.json()
        except ValueError as exc:
            raise BackendError(self.name, f"non-JSON response from {path}") from exc

    def ready(self) -> bool:
        """True if the backend answers its readiness endpoint."""
        try:
            return self._client.get(f"{self.base_url}{self.ready_path}").status_code == 200
        except httpx.HTTPError:
            return False

    ready_path = "/"

    def close(self) -> None:
        self._client.close()

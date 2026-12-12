"""Settings read from the environment (and .env, if present).

One place for endpoints so the verify script, the Phase 3 tools and the
evaluation harness all point at the same backends. Defaults match
`make forward`; on GKE you would set these to in-cluster URLs instead.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    prometheus_url: str = "http://localhost:9090"
    alertmanager_url: str = "http://localhost:9093"
    loki_url: str = "http://localhost:3100"
    jaeger_url: str = "http://localhost:16686"
    app_namespace: str = "boutique"
    http_timeout_s: float = 10.0


def load_settings(load_env_file: bool = True) -> Settings:
    if load_env_file:
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:  # python-dotenv is a dependency, but stay usable without it
            pass

    defaults = Settings()

    def get(name: str, default: str) -> str:
        return os.environ.get(name, "").strip() or default

    return Settings(
        prometheus_url=get("PROMETHEUS_URL", defaults.prometheus_url).rstrip("/"),
        alertmanager_url=get("ALERTMANAGER_URL", defaults.alertmanager_url).rstrip("/"),
        loki_url=get("LOKI_URL", defaults.loki_url).rstrip("/"),
        jaeger_url=get("JAEGER_URL", defaults.jaeger_url).rstrip("/"),
        app_namespace=get("APP_NAMESPACE", defaults.app_namespace),
        http_timeout_s=float(get("HTTP_TIMEOUT_S", str(defaults.http_timeout_s))),
    )

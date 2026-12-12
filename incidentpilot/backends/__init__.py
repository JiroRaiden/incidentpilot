"""Thin HTTP clients for the telemetry backends.

These return plain Python objects and know nothing about agents. The Phase 3
tools wrap them to add output budgets, call ids and the read-only guarantee.
"""

from .alertmanager import Alert, AlertmanagerClient
from .base import BackendError
from .jaeger import JaegerClient, Span, Trace
from .kube import KubeReader
from .loki import LogLine, LokiClient
from .prometheus import PrometheusClient, Sample

__all__ = [
    "Alert",
    "AlertmanagerClient",
    "KubeReader",
    "BackendError",
    "JaegerClient",
    "LogLine",
    "LokiClient",
    "PrometheusClient",
    "Sample",
    "Span",
    "Trace",
]

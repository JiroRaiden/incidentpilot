from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .base import HTTPBackend


@dataclass(frozen=True)
class Alert:
    name: str
    labels: dict[str, str]
    summary: str
    starts_at: datetime


class AlertmanagerClient(HTTPBackend):
    name = "alertmanager"
    ready_path = "/-/ready"

    def firing(self, source: str = "incidentpilot") -> list[Alert]:
        body = self._get_json("/api/v2/alerts", {
            "active": "true", "silenced": "false", "inhibited": "false",
            "filter": f'source="{source}"',
        })
        alerts = []
        for a in body or []:
            labels = a.get("labels", {})
            alerts.append(Alert(
                name=labels.get("alertname", "?"),
                labels={k: v for k, v in labels.items() if k not in ("alertname", "source", "prometheus")},
                summary=a.get("annotations", {}).get("summary", ""),
                starts_at=datetime.fromisoformat(a["startsAt"].replace("Z", "+00:00")),
            ))
        return sorted(alerts, key=lambda x: x.starts_at)

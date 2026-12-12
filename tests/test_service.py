"""The deployed service: webhook auth, one investigation at a time, approval page rules."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from incidentpilot.remediation import Action, Store
from incidentpilot.service import create_app

FIRING = {"alerts": [
    {"status": "firing", "labels": {"alertname": "ServiceHighErrorRate", "service_name": "frontend",
                                    "source": "incidentpilot"},
     "annotations": {"summary": "frontend error ratio 40%"}, "startsAt": "2026-11-26T10:00:00Z"},
    {"status": "firing", "labels": {"alertname": "Watchdog", "source": "kube-prometheus"},
     "annotations": {}, "startsAt": "2026-11-26T09:00:00Z"},
]}


@pytest.fixture
def setup(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 's.db'}")
    seen, gate = [], threading.Event()

    def investigate(incident):
        seen.append(incident)
        gate.wait(2)
        p = store.create("alert", {"status": "diagnosed", "root_cause_service": "redis-cart"},
                         Action(type="scale_deployment", target="redis-cart", replicas=1))
        return {"diagnosis": f"redis-cart -> {p.id}", "trace": "abc"}

    app = create_app(store, investigate, webhook_token="tok", approver_password="pw")
    return TestClient(app), store, seen, gate


def test_webhook_needs_the_token_and_ignores_other_alerts(setup):
    client, _, seen, gate = setup
    assert client.post("/alertmanager", json=FIRING).status_code == 401
    assert client.post("/alertmanager", json=FIRING, headers={"Authorization": "Bearer nope"}).status_code == 401
    only_other = {"alerts": [FIRING["alerts"][1]]}
    r = client.post("/alertmanager", json=only_other, headers={"Authorization": "Bearer tok"})
    assert r.json()["status"].startswith("ignored")
    gate.set()
    r = client.post("/alertmanager", json=FIRING, headers={"Authorization": "Bearer tok"})
    assert r.status_code == 202 and r.json()["status"] == "investigating"
    for _ in range(50):
        if seen:
            break
        time.sleep(0.02)
    assert "ServiceHighErrorRate" in seen[0].alert_text and "Watchdog" not in seen[0].alert_text


def test_pages_need_login_and_approval_needs_the_hash(setup):
    client, store, _, _ = setup
    p = store.create("x", {"status": "diagnosed", "root_cause_service": "frontend", "summary": "<script>x</script>"},
                     Action(type="rollback_deployment", target="frontend"))
    assert client.get("/").status_code == 401
    assert client.get("/", auth=("bishal", "wrong")).status_code == 401
    page = client.get(f"/proposals/{p.id}", auth=("bishal", "pw")).text
    assert p.action_hash in page and "<script>x</script>" not in page        # escaped
    bad = client.post(f"/proposals/{p.id}/approve", data={"hash_prefix": "00000000"}, auth=("bishal", "pw"))
    assert bad.status_code == 400 and store.get(p.id).status == "pending"
    ok = client.post(f"/proposals/{p.id}/approve", data={"hash_prefix": p.action_hash[:8]}, auth=("bishal", "pw"),
                     follow_redirects=False)
    assert ok.status_code == 303
    approved = store.get(p.id)
    assert approved.status == "approved" and approved.approved_by == "bishal"
    assert "executed" not in [e["event"] for e in store.audit_log(p.id)]   # approving never executes


def test_service_refuses_to_start_without_secrets(tmp_path):
    with pytest.raises(ValueError):
        create_app(Store(f"sqlite:///{tmp_path / 'x.db'}"), lambda i: {}, webhook_token="", approver_password="pw")

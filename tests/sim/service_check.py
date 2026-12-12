"""The deployed service's real factory (app_from_env), driven like Alertmanager and a human would."""

import re
import sys
import time

from fastapi.testclient import TestClient

from incidentpilot.service import app_from_env

client = TestClient(app_from_env())
alert = {"alerts": [{"status": "firing", "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "labels": {"alertname": "ServiceHighErrorRate", "service_name": "frontend",
                                "source": "incidentpilot"},
                     "annotations": {"summary": "frontend error ratio 45%"}}]}
r = client.post("/alertmanager", json=alert, headers={"Authorization": "Bearer sim-webhook"})
assert r.status_code == 202 and r.json()["status"] == "investigating", r.text
page = client.get("/", auth=("sim-approver", "sim-password")).text   # background task finished by now
m = re.search(r"/proposals/(p-[0-9a-f]+)'>.*?class='pending'", page, re.S)
assert m, page[-1500:]
detail = client.get(f"/proposals/{m.group(1)}", auth=("sim-approver", "sim-password")).text
assert "scale deployment/redis-cart to 1 replicas" in detail, detail[-1000:]
print("SERVICE OK", m.group(1))
sys.exit(0)

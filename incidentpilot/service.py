"""The deployed agent service (Cloud Run, or locally with `make serve`).

  POST /alertmanager          Alertmanager webhook (Bearer token): firing incidentpilot alerts
                              start one B2 investigation in the background, ending in a
                              PENDING proposal. Nothing is executed here.
  GET  /                      approval page: recent investigations and proposals (basic auth)
  GET  /proposals/{id}        one proposal: diagnosis, exact action, sha256, audit log
  POST /proposals/{id}/approve  needs the first 8 characters of the sha256; approver = login name
  POST /proposals/{id}/reject
  GET  /healthz

Executing an approved proposal is a different process with different credentials
(incidentpilot.executor, a Cloud Run job). This module must not import it.
"""

from __future__ import annotations

import html
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .agents.common import Incident
from .backends import Alert
from .evaluation.harness import alert_text
from .remediation import ApprovalError, Store

Investigate = Callable[[Incident], dict[str, Any]]   # incident -> summary (and stores a proposal)


def _alerts_from_webhook(payload: dict[str, Any]) -> list[Alert]:
    alerts = []
    for a in payload.get("alerts", []):
        labels = a.get("labels", {})
        if a.get("status") != "firing" or labels.get("source") != "incidentpilot":
            continue
        alerts.append(Alert(
            name=labels.get("alertname", "?"),
            labels={k: v for k, v in labels.items() if k not in ("alertname", "source", "prometheus")},
            summary=a.get("annotations", {}).get("summary", ""),
            starts_at=datetime.fromisoformat(a["startsAt"].replace("Z", "+00:00")),
        ))
    return alerts


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:980px;margin:2rem auto;padding:0 1rem;color:#1a1a1a}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left;
vertical-align:top}}code,pre{{background:#f4f4f4;padding:.1rem .3rem}}pre{{padding:.6rem;white-space:pre-wrap}}
.pending{{color:#a15c00;font-weight:600}}.approved{{color:#0a6b2f}}.rejected{{color:#777}}
input{{padding:.3rem;margin:.2rem}}</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>""")


def create_app(store: Store, investigate: Investigate, webhook_token: str, approver_password: str) -> FastAPI:
    if not webhook_token or not approver_password:
        raise ValueError("WEBHOOK_TOKEN and APPROVER_PASSWORD must be set")
    app = FastAPI(title="IncidentPilot", docs_url=None, redoc_url=None)
    basic = HTTPBasic()
    busy = threading.Lock()
    recent: deque[dict[str, Any]] = deque(maxlen=20)

    def approver(creds: HTTPBasicCredentials = Depends(basic)) -> str:
        if not secrets.compare_digest(creds.password.encode(), approver_password.encode()) or not creds.username:
            raise HTTPException(401, "bad credentials", headers={"WWW-Authenticate": "Basic"})
        return creds.username

    def run(incident: Incident) -> None:
        try:
            started = time.time()
            summary = investigate(incident)
            recent.appendleft({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "alert": incident.alert_text, "seconds": round(time.time() - started), **summary})
        except Exception as exc:  # keep the service alive; show the failure on the page
            recent.appendleft({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "alert": incident.alert_text, "error": f"{exc.__class__.__name__}: {exc}"})
        finally:
            busy.release()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/alertmanager", status_code=202)
    async def alertmanager(request: Request, background: BackgroundTasks) -> dict[str, str]:
        auth = request.headers.get("authorization", "")
        if not secrets.compare_digest(auth.encode(), f"Bearer {webhook_token}".encode()):
            raise HTTPException(401, "bad token")
        alerts = _alerts_from_webhook(await request.json())
        if not alerts:
            return {"status": "ignored: no firing incidentpilot alerts"}
        if not busy.acquire(blocking=False):
            return {"status": "ignored: an investigation is already running"}
        incident = Incident(alert_text=alert_text(alerts, time.time()),
                            started_at=min(a.starts_at.timestamp() for a in alerts))
        background.add_task(run, incident)
        return {"status": "investigating"}

    @app.get("/", response_class=HTMLResponse)
    def index(user: str = Depends(approver)) -> HTMLResponse:
        rows = "".join(
            f"<tr><td>{html.escape(r['at'])}</td><td><pre>{html.escape(r['alert'][:400])}</pre></td>"
            f"<td>{html.escape(r.get('error') or r.get('diagnosis', ''))}</td>"
            f"<td>{html.escape(str(r.get('trace', '')))}</td></tr>" for r in recent)
        props = "".join(
            f"<tr><td><a href='/proposals/{p.id}'>{p.id}</a></td><td class='{p.status}'>{p.status}</td>"
            f"<td>{html.escape(p.action.describe())}</td><td>{html.escape(p.created_at)}</td></tr>"
            for p in store.list()[:50])
        return _page("IncidentPilot", (
            f"<p>Signed in as <b>{html.escape(user)}</b>. Approving marks a proposal approved; running it is a "
            "separate executor job.</p><h2>Proposals</h2><table><tr><th>id</th><th>status</th><th>action</th>"
            f"<th>created</th></tr>{props or '<tr><td colspan=4>none</td></tr>'}</table>"
            "<h2>Recent investigations</h2><table><tr><th>at</th><th>alert</th><th>diagnosis</th><th>trace</th>"
            f"</tr>{rows or '<tr><td colspan=4>none yet</td></tr>'}</table>"))

    @app.get("/proposals/{pid}", response_class=HTMLResponse)
    def proposal(pid: str, user: str = Depends(approver)) -> HTMLResponse:
        try:
            p = store.get(pid)
        except ApprovalError as exc:
            raise HTTPException(404, str(exc)) from exc
        d = p.diagnosis
        audit = "".join(f"<li>{html.escape(e['at'])} {html.escape(e['event'])} by {html.escape(e['actor'])}</li>"
                        for e in store.audit_log(pid))
        forms = ""
        if p.status == "pending":
            forms = (f"<h2>Approve</h2><form method='post' action='/proposals/{pid}/approve'>"
                     "Type the first 8 characters of the sha256: <input name='hash_prefix' autocomplete='off' "
                     "required minlength='8'> <button>Approve as " + html.escape(user) + "</button></form>"
                     f"<form method='post' action='/proposals/{pid}/reject'>Reason: <input name='reason' required> "
                     "<button>Reject</button></form>")
        return _page(f"Proposal {pid}", (
            f"<p class='{p.status}'>Status: {p.status}</p>"
            f"<p><b>Diagnosis:</b> {html.escape(str(d.get('status')))}: {html.escape(str(d.get('root_cause_service')))}"
            f" / {html.escape(str(d.get('fault_type')))} (confidence {html.escape(str(d.get('confidence')))})</p>"
            f"<p>{html.escape(str(d.get('summary', '')))}</p>"
            f"<p><b>Action:</b> {html.escape(p.action.describe())}</p>"
            f"<p>Exact: <code>{html.escape(p.action_json)}</code><br>sha256: <code>{p.action_hash}</code></p>"
            f"{forms}<h2>Audit</h2><ul>{audit}</ul><p><a href='/'>back</a></p>"))

    @app.post("/proposals/{pid}/approve")
    def approve(pid: str, hash_prefix: str = Form(...), user: str = Depends(approver)) -> RedirectResponse:
        try:
            store.approve(pid, user, hash_prefix)
        except ApprovalError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/proposals/{pid}", status_code=303)

    @app.post("/proposals/{pid}/reject")
    def reject(pid: str, reason: str = Form(...), user: str = Depends(approver)) -> RedirectResponse:
        try:
            store.reject(pid, user, reason)
        except ApprovalError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/proposals/{pid}", status_code=303)

    return app


def app_from_env() -> FastAPI:
    """uvicorn --factory incidentpilot.service:app_from_env"""
    from .agents.multi import run_multi_agent
    from .agents.single import default_model
    from .backends import AlertmanagerClient, JaegerClient, KubeReader, LokiClient, PrometheusClient
    from .config import load_settings
    from .remediation import propose
    from .tools import Backends, Investigation
    from .tracing import incident_span, setup_tracing, trace_id

    setup_tracing()
    s = load_settings()
    model = os.environ["GEMINI_MODEL"]
    strong = os.environ.get("GEMINI_STRONG_MODEL", "").strip() or model
    store = Store()

    def investigate(incident: Incident) -> dict[str, Any]:
        backends = Backends(
            prometheus=PrometheusClient(s.prometheus_url, s.http_timeout_s), loki=LokiClient(s.loki_url),
            jaeger=JaegerClient(s.jaeger_url), kube=KubeReader.from_kubeconfig(namespace=s.app_namespace),
            alertmanager=AlertmanagerClient(s.alertmanager_url), namespace=s.app_namespace)
        with incident_span("incident live b2", system="b2", model=model) as span:
            result = run_multi_agent(
                incident, Investigation(backends=backends, max_calls=30, incident_started_at=incident.started_at),
                lambda role: default_model(strong if role in ("orchestrator", "critic") else model),
                model if strong == model else f"{model}+{strong}")
            tid = trace_id(span)
        d = result.diagnosis
        proposal = propose(d, model)
        stored = store.create(f"alert:{incident.started_at:.0f}", d.model_dump() if d else {}, proposal.action)
        verdict = f"{d.status}: {d.root_cause_service} / {d.fault_type}" if d else f"no answer ({result.stop_reason})"
        return {"diagnosis": f"{verdict} -> {proposal.action.describe()} ({stored.id})", "trace": tid}

    return create_app(store, investigate, os.environ.get("WEBHOOK_TOKEN", ""),
                      os.environ.get("APPROVER_PASSWORD", ""))

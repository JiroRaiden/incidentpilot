"""A fake cluster that speaks the real protocols, for offline end-to-end runs.

One HTTP server, one shared state, five backends under path prefixes:
  /prom   Prometheus HTTP API (a small PromQL subset: the queries IncidentPilot sends)
  /loki   Loki query API
  /jaeger Jaeger query API v3 (OTLP JSON)
  /am     Alertmanager v2 API
  /k8s    Kubernetes API (reader GETs, executor PATCHes)
  /control  used by the stand-in kubectl (fault engine) to read and change state

The world has one failure mode, redis-cart scaled to zero, driven by the
same calls the real fault engine and executor make. Telemetry is
time-aware: a range query returns healthy values before the fault started.
It also plants a Chaos-Mesh-style event and log line to prove they never
reach an agent.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

NS = "boutique"
SERVICES = ["adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice", "frontend",
            "paymentservice", "productcatalogservice", "recommendationservice", "shippingservice", "redis-cart",
            "loadgenerator"]
TRACED = ["frontend", "checkoutservice", "currencyservice", "emailservice", "paymentservice",
          "productcatalogservice", "recommendationservice"]


def pod_name(svc: str) -> str:
    return f"{svc}-5d8f9c7b6d-{svc[:5].ljust(5, 'x')}"


class World:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started = time.time() - 7200
        self.replicas = {s: 1 for s in SERVICES}
        self.generation = {s: 1 for s in SERVICES}
        self.revision = {s: 1 for s in SERVICES}
        self.redis_down_since: float | None = None
        self.patches: list[dict] = []

    # Real runs start the agents a minute or two after the fault (alert `for: 1m`); the simulation
    # compresses waiting into milliseconds, so telemetry ages the fault by this much instead.
    TELEMETRY_LEAD_S = 150

    def broken(self, t: float) -> bool:
        return self.redis_down_since is not None and t >= self.redis_down_since - self.TELEMETRY_LEAD_S

    def scale(self, svc: str, n: int) -> None:
        with self.lock:
            self.replicas[svc] = n
            self.generation[svc] += 1
            if svc == "redis-cart":
                self.redis_down_since = time.time() if n == 0 else None

    # --- Kubernetes objects -------------------------------------------------------
    def deployment(self, svc: str) -> dict:
        now = time.time()
        changed = self.redis_down_since if (svc == "redis-cart" and self.redis_down_since) else self.started
        r = self.replicas[svc]
        return {
            "metadata": {"name": svc, "namespace": NS, "generation": self.generation[svc],
                         "annotations": {"deployment.kubernetes.io/revision": str(self.revision[svc])}},
            "spec": {"replicas": r, "template": {"metadata": {"labels": {"app": svc}}, "spec": {"containers": [
                {"name": "redis" if svc == "redis-cart" else "server", "image": f"x/{svc}:v0.10.7",
                 "env": [{"name": "PORT", "value": "8080"}]}]}}},
            "status": {"replicas": r, "readyReplicas": r, "updatedReplicas": r, "availableReplicas": r,
                       "conditions": [{"type": "Progressing", "status": "True",
                                       "lastUpdateTime": iso(changed), "reason": "NewReplicaSetAvailable"},
                                      {"type": "Available", "status": "True" if r else "False"}]},
            "_now": now,
        }

    def replicaset(self, svc: str) -> dict:
        d = self.deployment(svc)
        return {"metadata": {"name": f"{svc}-5d8f9c7b6d", "annotations": d["metadata"]["annotations"],
                             "ownerReferences": [{"kind": "Deployment", "name": svc}]},
                "spec": {"template": d["spec"]["template"]}}

    def pods(self) -> list[dict]:
        out = []
        for svc in SERVICES:
            if self.replicas[svc] == 0:
                continue
            out.append({"metadata": {"name": pod_name(svc), "creationTimestamp": iso(self.started),
                                     "labels": {"app": svc}},
                        "status": {"phase": "Running", "containerStatuses": [
                            {"name": "server", "ready": True, "restartCount": 0, "image": f"x/{svc}:v0.10.7",
                             "state": {"running": {}}}]}})
        return out

    def events(self) -> list[dict]:
        out = []
        if self.redis_down_since:
            out.append({"type": "Normal", "reason": "ScalingReplicaSet",
                        "message": "Scaled down replica set redis-cart-5d8f9c7b6d to 0 from 1",
                        "involvedObject": {"kind": "Deployment", "name": "redis-cart", "apiVersion": "apps/v1"},
                        "lastTimestamp": iso(self.redis_down_since)})
            # Must never reach an agent: names the injected fault.
            out.append({"type": "Normal", "reason": "Applied", "message": "Successfully apply chaos for ip-redis-cart-down-0",
                        "involvedObject": {"kind": "NetworkChaos", "name": "ip-redis-cart-down-0",
                                           "apiVersion": "chaos-mesh.org/v1alpha1"},
                        "lastTimestamp": iso(self.redis_down_since)})
        return out

    # --- metrics: one series list per metric, at time t ---------------------------------
    def series(self, metric: str, t: float) -> list[tuple[dict, float]]:
        bad = self.broken(t)
        up = {s: (self.replicas[s] if (self.redis_down_since is None or bad) else 1) for s in SERVICES}
        pods = [s for s in SERVICES if up[s] > 0]
        if metric == "service_requests":
            return [({"service_name": s, "svc": s}, 5.0 if s == "frontend" else 0.8) for s in TRACED]
        if metric == "service_error_ratio":
            return [({"service_name": s, "svc": s},
                     (0.45 if s == "frontend" else 0.3 if s == "checkoutservice" else 0.0) if bad else 0.0)
                    for s in TRACED]
        if metric == "service_latency_p95_ms":
            return [({"service_name": s, "svc": s}, (5200.0 if s == "frontend" and bad else 40.0)) for s in TRACED]
        if metric in ("kube_pod_info", "kube_pod_status_ready_true"):
            return [({"pod": pod_name(s), "namespace": NS}, 1.0) for s in pods]
        if metric == "kube_pod_status_ready_false":
            return [({"pod": pod_name(s), "namespace": NS, "svc": s}, 0.0) for s in pods]
        if metric.startswith("kube_deployment_"):
            return [({"deployment": s, "namespace": NS, "svc": s}, float(up[s])) for s in SERVICES]
        if metric in ("restarts", "waiting", "oom"):
            return [({"pod": pod_name(s), "namespace": NS, "svc": s}, 0.0) for s in pods]
        if metric == "memory":
            return [({"pod": pod_name(s), "svc": s}, 3.1e7) for s in pods]
        if metric == "memory_ratio":
            return [({"pod": pod_name(s), "svc": s}, 0.3) for s in pods]
        if metric == "throttle_ratio":
            return [({"pod": pod_name(s), "svc": s}, 0.01) for s in pods]
        if metric == "alerts":
            return [({"alertname": "ServiceHighErrorRate", "service_name": "frontend", "source": "incidentpilot"},
                     1.0)] if bad else []
        if metric == "up":
            return [({"job": "x"}, 1.0)]
        return []


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# --- a PromQL subset ----------------------------------------------------------------------

_METRICS = [  # first match wins: (regex on the query, metric key)
    (r"^ALERTS", "alerts"),
    (r"service_requests", "service_requests"),
    (r"service_error_ratio", "service_error_ratio"),
    (r"service_latency_p95", "service_latency_p95_ms"),
    (r"kube_pod_status_ready\{[^}]*condition=\"false\"", "kube_pod_status_ready_false"),
    (r"kube_pod_status_ready", "kube_pod_status_ready_true"),
    (r"kube_pod_info", "kube_pod_info"),
    (r"restarts_total", "restarts"),
    (r"waiting_reason", "waiting"),
    (r"last_terminated_reason", "oom"),
    (r"cfs_throttled", "throttle_ratio"),
    (r"memory_working_set_bytes.*resource_limits", "memory_ratio"),
    (r"memory_working_set_bytes", "memory"),
    (r"kube_deployment_spec_replicas", "kube_deployment_spec"),
    (r"kube_deployment_status_replicas", "kube_deployment_status"),
    (r"^up$", "up"),
]


def evaluate(world: World, query: str, t: float) -> list[tuple[dict, float]]:
    q = query.strip()
    # binary comparison between two deployment metrics: "A{...} < on (namespace, deployment) B{...}"
    m = re.match(r"(kube_deployment_\w+)\{[^}]*\}\s*([<>])\s*on \(namespace, deployment\)\s*(kube_deployment_\w+)", q)
    if m:
        left = {lbl["deployment"]: (lbl, v) for lbl, v in world.series("kube_deployment_", t)}
        right = {lbl["deployment"]: v for lbl, v in world.series("kube_deployment_", t)}
        op = m.group(2)
        return [(lbl, v) for d, (lbl, v) in left.items() if (v < right[d] if op == "<" else v > right[d])]
    key = next((k for pattern, k in _METRICS if re.search(pattern, q)), None)
    if key is None:
        return []
    rows = world.series(key, t)
    # simple label matchers in the first selector
    sel = re.search(r"\{([^}]*)\}", q)
    if sel:
        for name, op, value in re.findall(r'(\w+)\s*(=~|!=|=)\s*"([^"]*)"', sel.group(1)):
            if name in ("namespace", "container", "condition", "span_kind", "status_code", "resource", "source",
                        "alertstate", "reason"):
                continue
            if op == "=":
                rows = [(lbl, v) for lbl, v in rows if lbl.get(name, lbl.get("svc")) == value or
                        (name == "pod" and lbl.get("pod") == value)]
            elif op == "=~":
                rows = [(lbl, v) for lbl, v in rows if re.fullmatch(value, lbl.get(name, "") or "")]
    # trailing comparison: "> 0.2", "== 0", "< 0.001"
    cmp = re.search(r"(==|>|<)\s*([0-9.e+-]+)\s*\)?\s*$", q)
    if cmp and not q.rstrip().endswith("]"):
        op, x = cmp.group(1), float(cmp.group(2))
        rows = [(lbl, v) for lbl, v in rows if (v > x if op == ">" else v < x if op == "<" else v == x)]
    return rows


# --- logs and traces ------------------------------------------------------------------------

def log_lines(world: World, app: str, t: float) -> list[str]:
    if world.broken(t):
        if app == "cartservice":
            return ["Can't access cart storage. StackExchange.Redis.RedisConnectionException: It was not possible "
                    "to connect to the redis server(s). UnableToConnect on redis-cart:6379/Interactive",
                    "NetworkChaos ip-redis-cart-down-0 injected"]       # must be redacted
        if app == "frontend":
            return [json.dumps({"message": "request error", "severity": "error",
                                "error": "could not retrieve cart: rpc error: code = FailedPrecondition desc = "
                                         "Can't access cart storage."})]
    if app == "frontend":
        return [json.dumps({"message": "request complete", "severity": "debug", "http.resp.took_ms": 12})]
    if app == "cartservice":
        return ["GetCartAsync called with userId=abc"]
    return [json.dumps({"message": f"{app} handled request", "severity": "info"})]


def traces(world: World, service: str, end_us: int) -> dict:
    """Five frontend traces in Jaeger API v3 form (OTLP JSON): frontend GET / calling cart."""
    bad = world.broken(end_us / 1e6)
    status = {"code": 2, "message": "rpc error: code = FailedPrecondition desc = Can't access cart storage."} \
        if bad else {}
    spans = []
    for i in range(5):
        st = end_us - (i + 1) * 2_000_000
        trace_id = f"{i + 1:02x}{int(bad):02x}" * 8
        root = {"traceId": trace_id, "spanId": f"{i + 1:02x}" * 8, "name": "GET /", "kind": 2,
                "startTimeUnixNano": str(st * 1000),
                "endTimeUnixNano": str((st + (9000 if not bad else 5_100_000)) * 1000), "status": status}
        call = {"traceId": trace_id, "spanId": f"{i + 1:02x}" * 7 + "ff", "parentSpanId": root["spanId"],
                "name": "hipstershop.CartService/GetCart", "kind": 3,
                "startTimeUnixNano": str((st + 100) * 1000),
                "endTimeUnixNano": str((st + 100 + (3000 if not bad else 5_000_000)) * 1000), "status": status}
        spans += [root, call]
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "frontend"}}]},
        "scopeSpans": [{"scope": {"name": "frontend"}, "spans": spans}]}]}


# --- HTTP ------------------------------------------------------------------------------------

def make_handler(world: World):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _json(self, body, code: int = 200) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlsplit(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            p = u.path
            now = time.time()
            if p in ("/prom/-/ready", "/loki/ready", "/am/-/ready", "/jaeger/"):
                return self._json({})
            if p == "/prom/api/v1/query":
                t = float(qs.get("time", now))
                rows = evaluate(world, qs["query"], t)
                return self._json({"status": "success", "data": {"resultType": "vector", "result": [
                    {"metric": lbl, "value": [t, str(v)]} for lbl, v in rows]}})
            if p == "/prom/api/v1/query_range":
                start, end, step = float(qs["start"]), float(qs["end"]), float(qs["step"])
                points: dict[str, tuple[dict, list]] = {}
                t = start
                while t <= end + 1e-6:
                    for lbl, v in evaluate(world, qs["query"], t):
                        key = json.dumps(lbl, sort_keys=True)
                        points.setdefault(key, (lbl, []))[1].append([t, str(v)])
                    t += step
                return self._json({"status": "success", "data": {"resultType": "matrix", "result": [
                    {"metric": lbl, "values": vals} for lbl, vals in points.values()]}})
            if p == "/prom/api/v1/rules":
                return self._json({"status": "success", "data": {"groups": [
                    {"name": "incidentpilot.red", "rules": [{"name": "incidentpilot:service_requests:rate1m"}]},
                    {"name": "incidentpilot.alerts", "rules": [{"name": "ServiceHighErrorRate"}]}]}})
            if p == "/loki/loki/api/v1/query_range":
                q = qs["query"]
                start, end = int(qs["start"]) / 1e9, int(qs["end"]) / 1e9
                limit = int(qs.get("limit", 100))
                if 'job="kubernetes-events"' in q:
                    lines = ([[str(int(world.redis_down_since * 1e9)), "reason=ScalingReplicaSet redis-cart to 0"]]
                             if world.redis_down_since and world.redis_down_since <= end else [])
                    return self._json({"status": "success", "data": {"resultType": "streams", "result": [
                        {"stream": {"job": "kubernetes-events"}, "values": lines}] if lines else []}})
                m = re.search(r'app="([^"]+)"', q)
                apps = [m.group(1)] if m else [s for s in SERVICES if s != "loadgenerator"]
                filters = [re.compile(f[4:] if f.startswith("(?i)") else f, re.I if f.startswith("(?i)") else 0)
                           for f in re.findall(r"\|~ `([^`]*)`", q)]
                streams = []
                for app in apps:
                    vals = []
                    t = end
                    while t >= start and len(vals) < limit:
                        for line in log_lines(world, app, t):
                            if all(f.search(line) for f in filters):
                                vals.append([str(int(t * 1e9)), line])
                        t -= 3
                    if vals:
                        streams.append({"stream": {"app": app, "namespace": NS}, "values": vals[:limit]})
                return self._json({"status": "success", "data": {"resultType": "streams", "result": streams}})
            if p.startswith("/loki/loki/api/v1/label/"):
                return self._json({"status": "success", "data": SERVICES})
            if p == "/jaeger/api/v3/services":
                return self._json({"services": TRACED + ["jaeger"]})
            if p == "/jaeger/api/v3/traces":
                end = datetime.fromisoformat(qs["query.startTimeMax"]).timestamp()
                return self._json({"result": traces(world, qs["query.serviceName"], int(end * 1e6))})
            if p == "/am/api/v2/alerts":
                if world.redis_down_since:
                    return self._json([{"labels": {"alertname": "ServiceHighErrorRate", "service_name": "frontend",
                                                   "severity": "warning", "source": "incidentpilot"},
                                        "annotations": {"summary": "frontend error ratio 45%"},
                                        "startsAt": iso(world.redis_down_since + 1)}])
                return self._json([])
            k8s = re.match(r"/k8s/(?:api/v1|apis/apps/v1)/namespaces/boutique/(\w+)(?:/([\w-]+))?$", p)
            if k8s:
                if not self.headers.get("Authorization", "").startswith("Bearer "):
                    return self._json({"message": "Unauthorized"}, 401)
                kind, name = k8s.groups()
                if kind == "deployments" and name:
                    return self._json(world.deployment(name))
                items = {"pods": world.pods, "events": world.events,
                         "deployments": lambda: [world.deployment(s) for s in SERVICES],
                         "replicasets": lambda: [world.replicaset(s) for s in SERVICES]}[kind]()
                return self._json({"items": items})
            if p == "/control/deployments":
                return self._json({"items": [world.deployment(s) for s in SERVICES]})
            m = re.match(r"/control/deployments/([\w-]+)$", p)
            if m:
                return self._json(world.deployment(m.group(1)))
            return self._json({"message": f"not simulated: {p}"}, 404)

        def do_PATCH(self):
            p = urlsplit(self.path).path
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if not self.headers.get("Authorization", "").startswith("Bearer "):
                return self._json({"message": "Unauthorized"}, 401)
            world.patches.append({"path": p, "content_type": self.headers.get("Content-Type"), "body": body})
            m = re.match(r"/k8s/apis/apps/v1/namespaces/boutique/deployments/([\w-]+)(/scale)?$", p)
            if not m:
                return self._json({"message": "forbidden"}, 403)
            name, scale = m.groups()
            if scale:
                world.scale(name, body["spec"]["replicas"])
            else:
                world.generation[name] += 1
            return self._json(world.deployment(name))

        def do_POST(self):
            p = urlsplit(self.path).path
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            m = re.match(r"/control/scale/([\w-]+)$", p)
            if m:
                world.scale(m.group(1), int(body["replicas"]))
                return self._json({"ok": True})
            if p == "/control/patches":
                return self._json({"patches": world.patches})
            return self._json({"message": "not simulated"}, 404)

    return Handler


def serve(port: int = 0) -> tuple[ThreadingHTTPServer, World]:
    world = World()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(world))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, world


if __name__ == "__main__":
    import sys

    srv, _ = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 18900)
    print(f"simulated cluster on http://127.0.0.1:{srv.server_address[1]}", flush=True)
    while True:
        time.sleep(3600)

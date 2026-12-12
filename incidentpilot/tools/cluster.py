"""Cluster-state tools, read through the incidentpilot-reader service account."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..timeutil import parse_window
from .base import Backends, ago, service_of_pod


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _event_time(e: dict[str, Any]) -> float:
    return (_ts(e.get("lastTimestamp")) or _ts(e.get("eventTime"))
            or _ts(e.get("metadata", {}).get("creationTimestamp")) or 0.0)


def _app_events(b: Backends) -> list[dict[str, Any]]:
    # Chaos Mesh records events on its own objects in this namespace; those
    # would name the injected fault, so they are never shown.
    return [e for e in b.kube.events()
            if not str(e.get("involvedObject", {}).get("apiVersion", "")).startswith("chaos-mesh.org")]


# --- get_cluster_state -------------------------------------------------------------

RECENT_EVENTS_S = 600   # events newer than this are "current"; older ones are listed apart

def _container_line(pod: dict[str, Any], now: float) -> str:
    name = pod["metadata"]["name"]
    statuses = pod.get("status", {}).get("containerStatuses") or []
    phase = pod.get("status", {}).get("phase", "?")
    ready = sum(1 for c in statuses if c.get("ready"))
    restarts = sum(c.get("restartCount", 0) for c in statuses)
    age = ago(now - (_ts(pod["metadata"].get("creationTimestamp")) or now))
    parts = [f"{name:<48} {phase:<9} ready {ready}/{len(statuses) or '?'}  restarts {restarts:<3} age {age}"]
    for c in statuses:
        waiting = (c.get("state") or {}).get("waiting")
        if waiting:
            parts.append(f"    {c['name']}: waiting {waiting.get('reason')}: {str(waiting.get('message', ''))[:160]}")
        last = (c.get("lastState") or {}).get("terminated")
        if last:
            when = ago(now - (_ts(last.get("finishedAt")) or now))
            parts.append(f"    {c['name']}: last terminated {last.get('reason')} (exit {last.get('exitCode')}) {when}")
        image = c.get("image", "")
        parts.append(f"    {c['name']}: image {image.rsplit('/', 1)[-1]}")
    return "\n".join(parts)


def cluster_state(b: Backends, namespace: str, now: float) -> str:
    if namespace != b.namespace:
        raise ValueError(f"only namespace {b.namespace!r} is visible to this tool")
    out = ["Deployments (desired / ready / up-to-date / available):"]
    for d in sorted(b.kube.deployments(), key=lambda d: d["metadata"]["name"]):
        spec, status = d.get("spec", {}), d.get("status", {})
        line = (f"  {d['metadata']['name']:<24} {spec.get('replicas', 1)} / {status.get('readyReplicas', 0)} / "
                f"{status.get('updatedReplicas', 0)} / {status.get('availableReplicas', 0)}")
        for cond in status.get("conditions", []):
            if cond.get("status") != "True":
                line += f"  [{cond['type']}=False: {cond.get('reason')}]"
        out.append(line)

    out.append("Pods:")
    pods = sorted(b.kube.pods(), key=lambda p: p["metadata"]["name"])
    pods = [p for p in pods if service_of_pod(p["metadata"]["name"]) != "loadgenerator"]
    out += [_container_line(p, now) for p in pods]

    events = sorted(_app_events(b), key=_event_time, reverse=True)
    notable = [e for e in events if e.get("type") == "Warning"
               or e.get("reason") in {"Killing", "OOMKilling", "ScalingReplicaSet", "BackOff", "Unhealthy"}]
    # Split by age so history can't pass for a live problem: a pod that failed probes 30 minutes
    # ago and is ready now once led agents to diagnose an incident on a healthy cluster.
    recent = [e for e in notable if now - _event_time(e) <= RECENT_EVENTS_S]
    older = [e for e in notable if now - _event_time(e) > RECENT_EVENTS_S]
    minutes = RECENT_EVENTS_S // 60
    out.append(f"Notable events in the last {minutes} min (newest first, {min(len(recent), 20)} of {len(recent)}):")
    out += [_event_line(e, now) for e in recent[:20]] or ["  none"]
    if older:
        out.append(f"Older notable events, more than {minutes} min ago (may have recovered since; check the "
                   f"pod lines above), {min(len(older), 8)} of {len(older)}:")
        out += [_event_line(e, now) for e in older[:8]]
    return "\n".join(out)


def _event_line(e: dict[str, Any], now: float) -> str:
    obj = e.get("involvedObject", {})
    count = e.get("count") or 1
    return (f"  {ago(now - _event_time(e)):>8} {e.get('type', ''):<7} {e.get('reason', ''):<18} "
            f"{obj.get('kind', '')}/{obj.get('name', '')}: {str(e.get('message', ''))[:200]}"
            + (f" (x{count})" if count > 1 else ""))


# --- list_recent_changes -------------------------------------------------------------

def _revision(obj: dict[str, Any]) -> int:
    return int(obj["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision", 0))


def _env(container: dict[str, Any]) -> dict[str, str]:
    return {e["name"]: str(e.get("value", "<from ref>")) for e in container.get("env", [])}


def template_diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Human-readable differences between two pod templates."""
    changes: list[str] = []
    old_c = {c["name"]: c for c in old.get("spec", {}).get("containers", [])}
    new_c = {c["name"]: c for c in new.get("spec", {}).get("containers", [])}
    for name in sorted(set(old_c) | set(new_c)):
        a, b = old_c.get(name, {}), new_c.get(name, {})
        prefix = f"{name}: " if len(new_c) > 1 else ""
        for field in ("image", "command", "args", "resources", "readinessProbe", "livenessProbe"):
            if a.get(field) != b.get(field):
                changes.append(f"{prefix}{field}: {a.get(field)!r} -> {b.get(field)!r}")
        ea, eb = _env(a), _env(b)
        for key in sorted(set(ea) | set(eb)):
            if ea.get(key) != eb.get(key):
                changes.append(f"{prefix}env {key}: {ea.get(key, '<unset>')!r} -> {eb.get(key, '<unset>')!r}")
    return changes


def recent_changes(b: Backends, window: str, now: float) -> str:
    horizon = now - parse_window(window)
    replicasets: dict[str, list[dict[str, Any]]] = {}
    for rs in b.kube.replicasets():
        owner = next((o["name"] for o in rs["metadata"].get("ownerReferences", [])
                      if o.get("kind") == "Deployment"), None)
        if owner:
            replicasets.setdefault(owner, []).append(rs)

    entries: list[tuple[float, str]] = []
    for d in b.kube.deployments():
        name = d["metadata"]["name"]
        progressing = next((c for c in d.get("status", {}).get("conditions", []) if c["type"] == "Progressing"), {})
        changed_at = _ts(progressing.get("lastUpdateTime"))
        if not changed_at or changed_at < horizon:
            continue
        current_rev = _revision(d)
        history = sorted(replicasets.get(name, []), key=_revision)
        current = next((rs for rs in history if _revision(rs) == current_rev), None)
        previous = [rs for rs in history if _revision(rs) < current_rev]
        text = f"{ago(now - changed_at):>8} deployment/{name} rollout activity, now at revision {current_rev}"
        if current and previous:
            diff = template_diff(previous[-1]["spec"]["template"], current["spec"]["template"])
            if diff:
                text += f" (changes vs revision {_revision(previous[-1])}):"
                text += "".join(f"\n           {line}" for line in diff)
            else:
                text += " (pod template unchanged: restart or re-scale)"
        elif current:
            text += " (first revision)"
        entries.append((changed_at, text))

    for e in _app_events(b):
        if e.get("reason") == "ScalingReplicaSet" and _event_time(e) >= horizon:
            entries.append((_event_time(e), f"{ago(now - _event_time(e)):>8} {e.get('message', '')}"))

    if not entries:
        return f"no rollouts or scaling in the last {window}"
    entries.sort(key=lambda x: x[0], reverse=True)
    return f"Changes in the last {window} (newest first):\n" + "\n".join(t for _, t in entries)

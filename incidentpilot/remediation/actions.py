"""The only actions IncidentPilot can ever propose or execute.

Every layer re-checks this list: the proposer's output, the approval, and
the executor right before it calls the API. An action is identified by the
SHA-256 of its canonical JSON, and approvals are bound to that hash.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..faults.schema import APP_SERVICES

ActionType = Literal["restart_deployment", "rollback_deployment", "scale_deployment", "none"]
ALLOWED_TYPES = ("restart_deployment", "rollback_deployment", "scale_deployment", "none")
MIN_REPLICAS, MAX_REPLICAS = 1, 5


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: ActionType
    target: str = ""
    replicas: int | None = None

    def describe(self) -> str:
        if self.type == "none":
            return "no action"
        if self.type == "scale_deployment":
            return f"scale deployment/{self.target} to {self.replicas} replicas"
        verb = "restart" if self.type == "restart_deployment" else "roll back to the previous revision"
        return f"{verb}: deployment/{self.target}"


NO_ACTION = Action(type="none")


def check(raw: dict) -> tuple[Action | None, list[str]]:
    """Parse untrusted input (from an LLM, a form, a database row) into an allowed Action."""
    problems: list[str] = []
    if not isinstance(raw, dict):
        return None, [f"action must be an object, got {type(raw).__name__}"]
    kind = raw.get("type")
    if kind not in ALLOWED_TYPES:
        return None, [f"action type {kind!r} is not allowed; allowed: {list(ALLOWED_TYPES)}"]
    extra = set(raw) - {"type", "target", "replicas"}
    if extra:
        problems.append(f"unexpected fields {sorted(extra)}")
    target = raw.get("target") or ""
    replicas = raw.get("replicas")
    if kind == "none":
        if target or replicas is not None:
            problems.append("'none' takes no target or replicas")
    else:
        if target not in APP_SERVICES:
            problems.append(f"target {target!r} is not an app deployment in the boutique namespace")
        if kind == "scale_deployment":
            if not isinstance(replicas, int) or isinstance(replicas, bool) or not MIN_REPLICAS <= replicas <= MAX_REPLICAS:
                problems.append(f"scale needs replicas between {MIN_REPLICAS} and {MAX_REPLICAS}, got {replicas!r}")
        elif replicas is not None:
            problems.append(f"{kind} takes no replicas")
    if problems:
        return None, problems
    return Action(type=kind, target=target, replicas=replicas if kind == "scale_deployment" else None), []


def canonical(action: Action) -> str:
    return json.dumps(action.model_dump(), sort_keys=True, separators=(",", ":"))


def action_hash(action_json: str) -> str:
    return hashlib.sha256(action_json.encode()).hexdigest()

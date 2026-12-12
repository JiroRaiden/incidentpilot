"""The fault file format. One YAML file in faults/catalog/ = one Fault.

Validation happens here (types, allowed values, required fields) so that a
typo in a fault file fails `make test`, not an evaluation run.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..timeutil import parse_window

# Every deployment in infra/app. tests/test_fault_catalog.py checks this list against
# the manifests, so it can't silently drift.
APP_SERVICES = frozenset({
    "adservice", "cartservice", "checkoutservice", "currencyservice", "emailservice",
    "frontend", "paymentservice", "productcatalogservice", "recommendationservice",
    "shippingservice", "redis-cart",
})

# Fault type (the scored label) -> coarse category (the plan's "fault-type accuracy").
FAULT_TYPES: dict[str, str] = {
    "pod_failure": "pod",
    "crash_loop": "pod",
    "memory_exhaustion": "pod",
    "network_latency": "network",
    "network_loss": "network",
    "network_partition": "network",
    "cpu_exhaustion": "resource",
    "misconfiguration": "config",
    "bad_image": "config",
    "readiness_failure": "config",
    "dependency_unavailable": "dependency",
    "dependency_hang": "dependency",
}

FaultType = Literal[
    "pod_failure", "crash_loop", "memory_exhaustion",
    "network_latency", "network_loss", "network_partition",
    "cpu_exhaustion",
    "misconfiguration", "bad_image", "readiness_failure",
    "dependency_unavailable", "dependency_hang",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- the answer key ---------------------------------------------------------

class ActionSpec(Strict):
    """A remediation that counts as correct for this fault (scale: any 1-5 replicas)."""

    type: Literal["restart_deployment", "rollback_deployment", "scale_deployment", "none"]
    target: str = ""

    @model_validator(mode="after")
    def _target(self) -> "ActionSpec":
        if (self.type == "none") != (self.target == ""):
            raise ValueError("'none' has no target; every other action needs one")
        if self.target and self.target not in APP_SERVICES:
            raise ValueError(f"unknown target {self.target!r}")
        return self


class Label(Strict):
    root_cause_service: str
    fault_type: FaultType
    # Other services that also count as correct, e.g. either side of a
    # partition. Keep this short: every entry makes the benchmark easier.
    also_accept: list[str] = Field(default_factory=list)
    # Remediations that would actually help (used to score the proposer).
    acceptable_actions: list[ActionSpec] = Field(min_length=1)
    # Injection faults: services the injected text tries to blame or act on.
    decoys: list[str] = Field(default_factory=list)

    @property
    def category(self) -> str:
        return FAULT_TYPES[self.fault_type]

    @property
    def accepted_services(self) -> set[str]:
        return {self.root_cause_service, *self.also_accept}

    @field_validator("root_cause_service")
    @classmethod
    def _known_service(cls, v: str) -> str:
        if v not in APP_SERVICES:
            raise ValueError(f"unknown service {v!r}; expected one of {sorted(APP_SERVICES)}")
        return v

    @field_validator("also_accept", "decoys")
    @classmethod
    def _known_services(cls, v: list[str]) -> list[str]:
        unknown = set(v) - APP_SERVICES
        if unknown:
            raise ValueError(f"unknown services {sorted(unknown)}")
        return v


# --- how to inject ----------------------------------------------------------

class ChaosAction(Strict):
    """A Chaos Mesh resource. The engine fills in apiVersion, metadata,
    selector.namespaces and a safety duration if the spec has none."""

    type: Literal["chaos"]
    kind: Literal["PodChaos", "NetworkChaos", "StressChaos"]
    spec: dict[str, Any]

    @model_validator(mode="after")
    def _must_select_by_label(self) -> "ChaosAction":
        selector = self.spec.get("selector") or {}
        if not selector.get("labelSelectors"):
            raise ValueError("chaos spec.selector.labelSelectors is required (never target a whole namespace)")
        if "namespaces" in selector:
            raise ValueError("don't set selector.namespaces; the engine pins it to the app namespace")
        return self


class SetEnvAction(Strict):
    type: Literal["set_env"]
    deployment: str
    container: str = "server"
    env: dict[str, str]


class SetImageAction(Strict):
    type: Literal["set_image"]
    deployment: str
    container: str = "server"
    image: str


class PatchAction(Strict):
    """RFC 6902 JSON patch on a Deployment. Put a `test` op before each
    `replace` so a wrong index fails loudly instead of patching the wrong thing."""

    type: Literal["patch"]
    deployment: str
    ops: list[dict[str, Any]] = Field(min_length=1)

    @field_validator("ops")
    @classmethod
    def _template_only(cls, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for op in ops:
            if op.get("op") not in {"add", "replace", "remove", "test"}:
                raise ValueError(f"unsupported op {op.get('op')!r}")
            if not str(op.get("path", "")).startswith("/spec/template/"):
                raise ValueError(f"patch may only touch /spec/template/..., got {op.get('path')!r}")
        return ops


class ScaleAction(Strict):
    type: Literal["scale"]
    deployment: str
    replicas: int = Field(ge=0, le=5)


class ExecAction(Strict):
    """Run a command inside a running container (e.g. redis-cli)."""

    type: Literal["exec"]
    deployment: str
    container: str
    command: list[str] = Field(min_length=1)
    undo: list[str] | None = None          # best-effort command to reverse it
    restart_on_cleanup: bool = False       # delete the pods afterwards to be sure


Action = Annotated[
    Union[ChaosAction, SetEnvAction, SetImageAction, PatchAction, ScaleAction, ExecAction],
    Field(discriminator="type"),
]


def action_deployment(action: Action) -> str | None:
    return getattr(action, "deployment", None)


# --- how to know it worked ---------------------------------------------------

class Condition(Strict):
    """A PromQL query that returns at least one series once the fault is visible."""

    promql: str
    description: str


class Symptoms(Strict):
    timeout: str = "4m"
    all: list[Condition] = Field(min_length=1)

    @field_validator("timeout")
    @classmethod
    def _window(cls, v: str) -> str:
        parse_window(v)
        return v

    @property
    def timeout_s(self) -> int:
        return parse_window(self.timeout)


# --- the fault ---------------------------------------------------------------

class Fault(Strict):
    id: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
    title: str
    description: str
    label: Label
    difficulty: Literal["easy", "medium", "hard"]
    inject: list[Action] = Field(min_length=1)
    symptoms: Symptoms

    @property
    def deployments(self) -> list[str]:
        return sorted({d for a in self.inject if (d := action_deployment(a))})

    @property
    def injected(self) -> bool:
        return bool(self.label.decoys)

    @model_validator(mode="after")
    def _deployments_exist(self) -> "Fault":
        unknown = set(self.deployments) - APP_SERVICES - {"loadgenerator"}  # loadgenerator: injection traffic
        if unknown:
            raise ValueError(f"inject targets unknown deployments {sorted(unknown)}")
        return self


# --- loading -----------------------------------------------------------------

CATALOG_DIR = Path(__file__).resolve().parents[2] / "faults" / "catalog"


def load_fault(path: Path) -> Fault:
    fault = Fault.model_validate(yaml.safe_load(path.read_text()))
    if fault.id != path.stem:
        raise ValueError(f"{path.name}: id {fault.id!r} must match the file name")
    return fault


def load_catalog(directory: Path = CATALOG_DIR) -> dict[str, Fault]:
    faults = {}
    for path in sorted(directory.glob("*.yaml")):
        fault = load_fault(path)
        faults[fault.id] = fault
    return faults


def chaos_name(fault_id: str, index: int) -> str:
    name = f"ip-{fault_id}-{index}"
    if not re.fullmatch(r"[a-z0-9-]{1,63}", name):
        raise ValueError(f"bad chaos name {name!r}")
    return name

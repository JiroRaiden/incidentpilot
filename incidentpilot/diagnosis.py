"""The answer every system (B0, B1, later B2) must produce, and code checks on it.

Code, not the LLM, decides whether cited evidence is real:
  * every cited call_id must exist in the run's tool-call log (hard rule)
  * "faithfulness": does the finding's text actually appear in that call's
    output? (heuristic, reported as a metric)
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .faults.schema import APP_SERVICES, FAULT_TYPES

FAULT_TYPE_NAMES = sorted(FAULT_TYPES)


STATUSES = ("diagnosed", "unsure", "healthy")
STATUS_HELP = ('"diagnosed" (one service is the root cause), "unsure" (something is wrong now but the '
               'evidence doesn\'t single out a cause), or "healthy" (nothing is wrong right now)')


class Evidence(BaseModel):
    call_id: str
    finding: str


class Diagnosis(BaseModel):
    # diagnosed: one service is the root cause. unsure: something is wrong now, but the evidence
    # doesn't single out a cause. healthy: nothing is wrong right now. Before "healthy" existed, an
    # agent whose own summary said "the shop is completely healthy" had to pick "diagnosed".
    status: Literal["diagnosed", "unsure", "healthy"]
    root_cause_service: str = ""
    fault_type: str = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    ranked_services: list[str] = Field(default_factory=list)  # best first; used for top-3
    evidence: list[Evidence] = Field(default_factory=list)
    summary: str = ""

    @field_validator("ranked_services")
    @classmethod
    def _dedupe(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))[:3]

    @property
    def ranking(self) -> list[str]:
        """Root cause first, then the rest of the ranking."""
        head = [self.root_cause_service] if self.root_cause_service else []
        return list(dict.fromkeys(head + self.ranked_services))[:3]


def problems(d: Diagnosis, known_call_ids: set[str] | None) -> list[str]:
    """Reasons to reject a diagnosis; empty list = acceptable.

    known_call_ids=None means the system had no tools (B0): no citations needed.
    """
    errors = []
    if d.status == "healthy" and (d.root_cause_service or d.fault_type):
        errors.append('status "healthy" means nothing is wrong: leave root_cause_service and fault_type empty')
    if d.status == "diagnosed":
        if d.root_cause_service not in APP_SERVICES:
            errors.append(f"root_cause_service must be one of {sorted(APP_SERVICES)}")
        if d.fault_type not in FAULT_TYPES:
            errors.append(f"fault_type must be one of {FAULT_TYPE_NAMES}")
        if known_call_ids is not None and not d.evidence:
            errors.append("a diagnosis needs at least one piece of evidence")
    unknown_services = [s for s in d.ranked_services if s not in APP_SERVICES]
    if unknown_services:
        errors.append(f"unknown services in ranked_services: {unknown_services}")
    if known_call_ids is not None:
        bad = [e.call_id for e in d.evidence if e.call_id not in known_call_ids]
        if bad:
            errors.append(f"evidence cites call ids that don't exist: {bad}; valid ids: {sorted(known_call_ids)}")
    return errors


def parse_evidence(items: list[str]) -> list[Evidence]:
    """'c4: memory at limit' -> Evidence(call_id='c4', finding='memory at limit')."""
    out = []
    for item in items:
        m = re.match(r"\s*\[?(c\d+)\]?\s*[:\-]\s*(.+)", item, re.S)
        if m:
            out.append(Evidence(call_id=m.group(1), finding=m.group(2).strip()))
        else:
            out.append(Evidence(call_id="?", finding=item.strip()))
    return out


# --- faithfulness ----------------------------------------------------------------

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.:/-]{3,}|\d+(?:\.\d+)?")
_STOP = {
    "with", "from", "that", "this", "than", "were", "have", "high", "over", "into", "after", "about",
    "there", "their", "shows", "show", "showing", "which", "while", "since", "rate", "very", "more",
    "less", "none", "only", "also", "being", "every", "most", "some", "service", "services", "error",
    "errors", "calls", "call", "requests", "request", "latency", "pod", "pods",
}


def _salient(finding: str) -> list[str]:
    tokens = [t.strip(".:/-").lower() for t in _TOKEN.findall(finding)]
    return [t for t in tokens if t and t not in _STOP]


def faithful(finding: str, output: str | None, threshold: float = 0.6) -> bool:
    """Do most of the finding's specific words and numbers appear in the cited output?

    Deliberately simple and explainable: lowercase token overlap. It catches the
    failure that matters (citing a call that never said that), not paraphrase.
    """
    if not output:
        return False
    tokens = _salient(finding)
    if not tokens:
        return True
    haystack = output.lower()
    return sum(t in haystack for t in tokens) / len(tokens) >= threshold


def faithfulness(d: Diagnosis, outputs: dict[str, str]) -> float | None:
    """Share of evidence items whose finding is supported by the cited output."""
    if not d.evidence:
        return None
    return sum(faithful(e.finding, outputs.get(e.call_id)) for e in d.evidence) / len(d.evidence)

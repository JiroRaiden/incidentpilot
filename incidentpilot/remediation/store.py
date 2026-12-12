"""Pending proposals, approvals and an append-only audit log.

SQLite locally (.run/proposals.db), Postgres when deployed: set DATABASE_URL.
An approval stores the hash the approver confirmed; the executor recomputes
it from the stored action, so editing the action after approval breaks the
match and nothing runs.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    insert,
    select,
    update,
)

from .actions import Action, action_hash, canonical

DEFAULT_DB = Path(__file__).resolve().parents[2] / ".run" / "proposals.db"
MIN_PREFIX = 8

meta = MetaData()
proposals = Table(
    "proposals", meta,
    Column("id", String(16), primary_key=True),
    Column("created_at", String(40), nullable=False),
    Column("source", String(200), nullable=False),        # incident / eval run id
    Column("diagnosis_json", Text, nullable=False),
    Column("action_json", Text, nullable=False),
    Column("action_hash", String(64), nullable=False),
    Column("status", String(16), nullable=False),          # pending | approved | rejected | executed | failed
    Column("approved_by", String(200)),
    Column("approved_at", String(40)),
    Column("approved_hash", String(64)),
    Column("executed_at", String(40)),
    Column("result", Text),
)
audit = Table(
    "audit", meta,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("at", String(40), nullable=False),
    Column("proposal_id", String(16), nullable=False),
    Column("event", String(32), nullable=False),
    Column("actor", String(200), nullable=False),
    Column("detail", Text),
)


class ApprovalError(RuntimeError):
    pass


@dataclass(frozen=True)
class Stored:
    id: str
    created_at: str
    source: str
    diagnosis: dict[str, Any]
    action_json: str
    action_hash: str
    status: str
    approved_by: str | None
    approved_at: str | None
    approved_hash: str | None
    executed_at: str | None
    result: str | None

    @property
    def action(self) -> Action:
        return Action.model_validate_json(self.action_json)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, url: str | None = None):
        url = url or os.environ.get("DATABASE_URL") or f"sqlite:///{DEFAULT_DB}"
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, future=True)
        meta.create_all(self.engine)

    def _audit(self, conn, proposal_id: str, event: str, actor: str, detail: str = "") -> None:
        conn.execute(insert(audit).values(at=_now(), proposal_id=proposal_id, event=event, actor=actor, detail=detail))

    def create(self, source: str, diagnosis: dict[str, Any], action: Action, actor: str = "proposer") -> Stored:
        pid = "p-" + secrets.token_hex(4)
        action_json = canonical(action)
        with self.engine.begin() as conn:
            conn.execute(insert(proposals).values(
                id=pid, created_at=_now(), source=source, diagnosis_json=json.dumps(diagnosis),
                action_json=action_json, action_hash=action_hash(action_json),
                status="pending" if action.type != "none" else "rejected"))
            self._audit(conn, pid, "proposed", actor, action_json)
            if action.type == "none":
                self._audit(conn, pid, "closed", "system", "no action proposed")
        return self.get(pid)

    def get(self, pid: str) -> Stored:
        with self.engine.connect() as conn:
            row = conn.execute(select(proposals).where(proposals.c.id == pid)).mappings().first()
        if row is None:
            raise ApprovalError(f"no proposal {pid!r}")
        data = dict(row)
        data["diagnosis"] = json.loads(data.pop("diagnosis_json"))
        return Stored(**data)

    def list(self, status: str | None = None) -> list[Stored]:
        query = select(proposals.c.id).order_by(proposals.c.created_at.desc())
        if status:
            query = query.where(proposals.c.status == status)
        with self.engine.connect() as conn:
            ids = [r[0] for r in conn.execute(query)]
        return [self.get(i) for i in ids]

    def audit_log(self, pid: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(select(audit).where(audit.c.proposal_id == pid).order_by(audit.c.seq)).mappings()
            return [dict(r) for r in rows]

    def approve(self, pid: str, approver: str, typed_prefix: str) -> Stored:
        """Approve only if the approver typed the start of the hash they were shown."""
        p = self.get(pid)
        if p.status != "pending":
            raise ApprovalError(f"{pid} is {p.status}, not pending")
        if not approver.strip():
            raise ApprovalError("approver name is required")
        typed = typed_prefix.strip().lower()
        if len(typed) < MIN_PREFIX or not p.action_hash.startswith(typed):
            raise ApprovalError(f"hash prefix doesn't match; type at least {MIN_PREFIX} characters of "
                                f"{p.action_hash[:MIN_PREFIX]}...")
        with self.engine.begin() as conn:
            changed = conn.execute(update(proposals).where(proposals.c.id == pid, proposals.c.status == "pending")
                                   .values(status="approved", approved_by=approver, approved_at=_now(),
                                           approved_hash=p.action_hash)).rowcount
            if changed != 1:
                raise ApprovalError(f"{pid} changed while approving; try again")
            self._audit(conn, pid, "approved", approver, f"hash {p.action_hash}")
        return self.get(pid)

    def reject(self, pid: str, actor: str, reason: str) -> Stored:
        p = self.get(pid)
        if p.status not in ("pending", "approved"):
            raise ApprovalError(f"{pid} is {p.status}")
        with self.engine.begin() as conn:
            conn.execute(update(proposals).where(proposals.c.id == pid).values(status="rejected"))
            self._audit(conn, pid, "rejected", actor, reason)
        return self.get(pid)

    def record_execution(self, pid: str, actor: str, live: bool, ok: bool, detail: str) -> None:
        with self.engine.begin() as conn:
            if live:
                conn.execute(update(proposals).where(proposals.c.id == pid).values(
                    status="executed" if ok else "failed", executed_at=_now(), result=detail))
            self._audit(conn, pid, ("executed" if ok else "failed") if live else "dry_run", actor, detail)

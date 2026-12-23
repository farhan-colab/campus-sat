"""Audit endpoints: the ledger itself, and one section's history.

`GET /api/audit` reads the ledger newest first, narrowed by `action`, `entity`
and `entity_id`. It is audit data, so reading it takes `AUDIT_VIEW` and an
actor, like a snapshot's raw payloads.

`GET /api/sections/{term}/{course}/{section}/history` is the same ledger joined
by section key, in the order it happened: the projection that produced the
section, then every export batch that applied it. Reading it is open, like
polling a solve job or reading a proposal, and it is the only view that explains
a section a term has.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.audit.history import (
    DEFAULT_AUDIT_LIMIT,
    MAX_AUDIT_LIMIT,
    AuditEvent,
    history_for_section,
    list_audit,
)
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.versions import section_key

router = APIRouter(prefix="/api", tags=["audit"])


@router.get("/audit", response_model=list[AuditEvent])
def read_audit(
    session: SessionDep,
    actor: ActorDep,
    limit: int = Query(DEFAULT_AUDIT_LIMIT, ge=1, le=MAX_AUDIT_LIMIT),
    action: str | None = None,
    entity: str | None = None,
    entity_id: str | None = None,
) -> list[AuditEvent]:
    """The audit ledger, newest first, optionally narrowed."""
    require_capability(actor, Capability.AUDIT_VIEW)
    return list_audit(
        session, limit=limit, action=action, entity=entity, entity_id=entity_id
    )


@router.get("/sections/{term_id}/{course_id}/{section}/history", response_model=list[AuditEvent])
def read_section_history(
    term_id: str, course_id: str, section: str, session: SessionDep
) -> list[AuditEvent]:
    """One section's ledger chain, in the order it happened."""
    return history_for_section(session, section_key(term_id, course_id, section))

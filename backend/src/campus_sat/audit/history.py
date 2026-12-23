"""Section history and the audit ledger read: the ledger joined by section key.

The audit ledger is append-only and keyed by entity. A *section's* history is
every ledger row written against that section's canonical reference
(`T1|CHEM-101|001`), in the order they happened, so one section's whole life -
what the projection said it needed, what was exported to PeopleSoft, and when -
is one chain with no lookup outside the ledger:

- `PROJECTED` / `PROJECTION_OVERRIDDEN`: the projection version that produced
  (or overrode) the section's place in the term's projected sections;
- `PROVISIONAL_EXPORTED`: the export batch that applied the section while the
  term's provisional schedule was in force;
- `FINAL_EXPORTED`: the export batch that applied it after an approved
  re-optimisation or rollback superseded that schedule;
- `SECTION_REMOVED`: the export batch that removed it from PeopleSoft.

`record_section_event` is the one writer. `history_for_section` reads one
section's chain; `list_audit` reads the ledger itself, newest first.
"""

from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import AuditEntry
from campus_sat.ib.contracts import SectionKey
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.versions import parse_section_ref, section_ref
from campus_sat.timeutil import iso_utc

#: The ledger's entity name for a per-section row; `entity_id` is its
#: canonical reference, so the join to a section is an exact match.
SECTION_ENTITY = "section"

#: The action an export batch records for a section the version omits and
#: PeopleSoft no longer holds: the section was removed, not exported.
SECTION_REMOVED_ACTION = "SECTION_REMOVED"

#: Most ledger rows one `GET /api/audit` page returns, and its ceiling.
DEFAULT_AUDIT_LIMIT = 100
MAX_AUDIT_LIMIT = 500


class AuditEvent(BaseModel):
    """One ledger row as the API returns it."""

    audit_id: int
    occurred_at: str
    actor_id: str
    action: str
    entity: str
    entity_id: str
    before: dict | None = None
    after: dict | None = None
    detail: str | None = None


def to_audit_event(entry: AuditEntry) -> AuditEvent:
    return AuditEvent(
        audit_id=entry.id,
        occurred_at=iso_utc(entry.occurred_at),
        actor_id=entry.actor_id,
        action=entry.action,
        entity=entry.entity,
        entity_id=entry.entity_id,
        before=entry.before,
        after=entry.after,
        detail=entry.detail,
    )


def record_section_event(
    session: Session,
    *,
    actor: Actor,
    action: str,
    key: SectionKey,
    before: dict | None = None,
    after: dict | None = None,
) -> None:
    """Record one ledger row against a section's canonical reference."""
    append_audit(
        session,
        actor=actor,
        action=action,
        entity=SECTION_ENTITY,
        entity_id=section_ref(key),
        before=before,
        after=after,
    )


def history_for_section(session: Session, key: SectionKey | str) -> list[AuditEvent]:
    """One section's ledger chain in the order it happened.

    `key` is the section's identity or its canonical reference (`T1|CHEM-101|001`).
    A section no projection or export ever touched has an empty chain: nothing is
    invented for it.
    """
    section = parse_section_ref(key) if isinstance(key, str) else key
    entries = session.scalars(
        select(AuditEntry)
        .where(AuditEntry.entity == SECTION_ENTITY, AuditEntry.entity_id == section_ref(section))
        .order_by(AuditEntry.id)
    )
    return [to_audit_event(entry) for entry in entries]


def list_audit(
    session: Session,
    *,
    limit: int = DEFAULT_AUDIT_LIMIT,
    action: str | None = None,
    entity: str | None = None,
    entity_id: str | None = None,
) -> list[AuditEvent]:
    """The ledger, newest first, narrowed by any of action/entity/entity id."""
    query = select(AuditEntry)
    if action is not None:
        query = query.where(AuditEntry.action == action)
    if entity is not None:
        query = query.where(AuditEntry.entity == entity)
    if entity_id is not None:
        query = query.where(AuditEntry.entity_id == entity_id)
    entries = session.scalars(query.order_by(AuditEntry.id.desc()).limit(limit))
    return [to_audit_event(entry) for entry in entries]

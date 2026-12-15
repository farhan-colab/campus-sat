"""Append-only audit ledger."""

from __future__ import annotations

from sqlalchemy.orm import Session

from campus_sat.db.models import AuditEntry
from campus_sat.rbac.capabilities import Actor


def append_audit(
    session: Session,
    actor: Actor,
    action: str,
    entity: str,
    entity_id: str,
    before: dict | None,
    after: dict | None,
) -> None:
    """Record one ledger row. The ledger has no update or delete path."""
    session.add(
        AuditEntry(
            actor_id=actor.actor_id,
            action=action,
            entity=entity,
            entity_id=entity_id,
            before=before,
            after=after,
        )
    )

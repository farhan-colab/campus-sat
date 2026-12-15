"""Snapshot ingestion: pull a term from IB once and freeze it."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import Snapshot
from campus_sat.ib.adapter import IBAdapter, SourceGapReporting
from campus_sat.rbac.capabilities import Actor


class SnapshotNotFound(LookupError):
    pass


class SnapshotView(BaseModel):
    """The snapshot as the API returns it; `contents` holds per-dataset row counts."""

    snapshot_id: uuid.UUID
    term_id: str
    pulled_at: str
    pulled_by: str
    contents: dict[str, int]
    source_gaps: list[str]


def _collect(ib: IBAdapter, term_id: str) -> tuple[dict, dict[str, int]]:
    """Call each IB fetch exactly once; return raw payloads and row counts."""
    term = ib.fetch_term(term_id)
    students = ib.fetch_students(term_id)
    programs = ib.fetch_programs(term_id)
    course_offerings = ib.fetch_course_offerings(term_id)
    rooms = ib.fetch_rooms(term_id)
    enrollments = ib.fetch_enrollments(term_id)
    faculty = ib.fetch_faculty(term_id)
    requirement_progress = ib.fetch_requirement_progress(term_id)

    raw = {
        "term": term.model_dump(mode="json"),
        "students": [row.model_dump(mode="json") for row in students],
        "programs": [row.model_dump(mode="json") for row in programs],
        "course_offerings": [row.model_dump(mode="json") for row in course_offerings],
        "rooms": [row.model_dump(mode="json") for row in rooms],
        "enrollments": [row.model_dump(mode="json") for row in enrollments],
        "faculty": [row.model_dump(mode="json") for row in faculty],
        "requirement_progress": [row.model_dump(mode="json") for row in requirement_progress],
    }
    counts = {
        "students": len(students),
        "programs": len(programs),
        "course_offerings": len(course_offerings),
        "rooms": len(rooms),
        "enrollments": len(enrollments),
        "faculty": len(faculty),
        "requirement_progress": len(requirement_progress),
    }
    return raw, counts


def create_snapshot(session: Session, ib: IBAdapter, term_id: str, actor: Actor) -> Snapshot:
    """Pull `term_id` from IB and persist an immutable snapshot + audit row."""
    raw_payloads, counts = _collect(ib, term_id)

    source_gaps: list[str] = []
    if isinstance(ib, SourceGapReporting):
        source_gaps = list(ib.source_gaps(term_id))

    snapshot = Snapshot(
        id=uuid.uuid4(),
        term_id=term_id,
        pulled_by=actor.actor_id,
        contents=counts,
        raw_payloads=raw_payloads,
        source_gaps=source_gaps,
    )
    session.add(snapshot)
    session.flush()

    append_audit(
        session,
        actor=actor,
        action="SNAPSHOT_CREATED",
        entity="snapshot",
        entity_id=str(snapshot.id),
        before=None,
        after={"term_id": term_id, "contents": counts, "source_gaps": source_gaps},
    )
    session.commit()
    return snapshot


def get_snapshot(session: Session, snapshot_id: uuid.UUID) -> Snapshot:
    snapshot = session.scalar(select(Snapshot).where(Snapshot.id == snapshot_id))
    if snapshot is None:
        raise SnapshotNotFound(str(snapshot_id))
    return snapshot


def list_snapshots(session: Session) -> list[Snapshot]:
    return list(session.scalars(select(Snapshot).order_by(Snapshot.pulled_at.desc())))


def _iso_utc(value: datetime) -> str:
    """ISO-8601 in UTC. SQLite drops tzinfo, so naive values are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def to_view(snapshot: Snapshot) -> SnapshotView:
    return SnapshotView(
        snapshot_id=snapshot.id,
        term_id=snapshot.term_id,
        pulled_at=_iso_utc(snapshot.pulled_at),
        pulled_by=snapshot.pulled_by,
        contents=snapshot.contents,
        source_gaps=snapshot.source_gaps,
    )

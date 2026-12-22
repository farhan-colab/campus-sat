"""Snapshot ingestion: pull a term from IB once and freeze it.

A snapshot is the only thing later phases (projection, solve, impact) read:
ingestion normalises every IB dataset into `SnapshotRow`s keyed to the
snapshot id, and nothing reads live IB afterwards.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from enum import StrEnum

from pydantic import BaseModel, model_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import Snapshot, SnapshotRow
from campus_sat.ib.adapter import IBAdapter, SectionKeyReporting, SourceGapReporting
from campus_sat.rbac.capabilities import Actor
from campus_sat.timeutil import iso_utc


class SnapshotPhase(StrEnum):
    """Where in the term's workflow a pull was taken.

    `PROVISIONAL` is Snapshot 1: the term as IB holds it before teaching, which
    the projection reads. `ENROLLMENT` is Snapshot 2: a fresh pull after
    Add/Drop closes, carrying the term's actual enrollments (with the
    Registrar's override flags) that re-optimisation reads.
    """

    PROVISIONAL = "provisional"
    ENROLLMENT = "enrollment"


#: Datasets held in a snapshot, in ingestion order: the term record, the row
#: lists, then the term's sections.
DATASETS: tuple[str, ...] = (
    "term",
    "students",
    "programs",
    "course_offerings",
    "rooms",
    "enrollments",
    "faculty",
    "requirement_progress",
    "sections",
)


class SnapshotNotFound(LookupError):
    pass


class SnapshotContents(BaseModel):
    """The snapshot's normalised payload, as the API returns it.

    `contents["students"]` (and every other dataset) is a row count, so the
    original count contract still holds; `rows` carries the normalised rows
    themselves, per dataset.
    """

    rows: dict[str, list[dict]]

    def counts(self) -> dict[str, int]:
        return {dataset: len(self.rows.get(dataset, [])) for dataset in DATASETS}

    def as_api_dict(self) -> dict:
        """Counts first, then the rows, as one flat JSON object."""
        return {**self.counts(), "rows": self.rows}

    @model_serializer(mode="plain")
    def _serialize(self) -> dict:
        return self.as_api_dict()


class SnapshotView(BaseModel):
    """The snapshot as the API returns it."""

    snapshot_id: uuid.UUID
    term_id: str
    phase: str
    pulled_at: str
    pulled_by: str
    contents: SnapshotContents
    source_gaps: list[str]


def _section_dict(key, record) -> dict:
    return {
        "term_id": key.term_id,
        "course_id": key.course_id,
        "section": key.section,
        "capacity": record.capacity,
        "faculty_id": record.faculty_id,
        "room_id": record.room_id,
        "meeting_times": list(record.meeting_times),
        "enrolled": record.enrolled,
    }


def _collect(ib: IBAdapter, term_id: str) -> dict[str, list[dict]]:
    """Call each IB read once and normalise the results into per-dataset rows."""
    rows: dict[str, list[dict]] = {
        "term": [ib.fetch_term(term_id).model_dump(mode="json")],
        "students": [row.model_dump(mode="json") for row in ib.fetch_students(term_id)],
        "programs": [row.model_dump(mode="json") for row in ib.fetch_programs(term_id)],
        "course_offerings": [
            row.model_dump(mode="json") for row in ib.fetch_course_offerings(term_id)
        ],
        "rooms": [row.model_dump(mode="json") for row in ib.fetch_rooms(term_id)],
        "enrollments": [row.model_dump(mode="json") for row in ib.fetch_enrollments(term_id)],
        "faculty": [row.model_dump(mode="json") for row in ib.fetch_faculty(term_id)],
        "requirement_progress": [
            row.model_dump(mode="json") for row in ib.fetch_requirement_progress(term_id)
        ],
        "sections": [],
    }
    if isinstance(ib, SectionKeyReporting):
        keys = list(ib.section_keys(term_id))
        records = ib.read_sections(term_id, keys)
        rows["sections"] = [_section_dict(key, records[key]) for key in keys if key in records]
    return rows


def _raw_payloads(rows: dict[str, list[dict]]) -> dict:
    """The unnormalised payloads, kept verbatim for audit/replay."""
    return {
        dataset: (values[0] if dataset == "term" and values else values)
        for dataset, values in rows.items()
    }


def _persist_rows(session: Session, snapshot_id: uuid.UUID, rows: dict[str, list[dict]]) -> None:
    """Write every normalised row once; there is no update path."""
    session.add_all(
        SnapshotRow(snapshot_id=snapshot_id, dataset=dataset, ordinal=index, payload=payload)
        for dataset in DATASETS
        for index, payload in enumerate(rows[dataset])
    )


def create_snapshot(
    session: Session,
    ib: IBAdapter,
    term_id: str,
    actor: Actor,
    *,
    phase: SnapshotPhase | str = SnapshotPhase.PROVISIONAL,
) -> Snapshot:
    """Pull `term_id` from IB and persist an immutable snapshot + audit row.

    `phase` records the workflow point of the pull. It never changes what is
    pulled: an enrolment-phase snapshot is a fresh pull of the same datasets,
    and its `enrollments` are the term's actual ones.
    """
    phase = SnapshotPhase(phase)
    rows = _collect(ib, term_id)
    counts = SnapshotContents(rows=rows).counts()

    source_gaps: list[str] = []
    if isinstance(ib, SourceGapReporting):
        source_gaps = list(ib.source_gaps(term_id))

    snapshot = Snapshot(
        id=uuid.uuid4(),
        term_id=term_id,
        phase=phase.value,
        pulled_by=actor.actor_id,
        contents=counts,
        raw_payloads=_raw_payloads(rows),
        source_gaps=source_gaps,
    )
    session.add(snapshot)
    session.flush()
    _persist_rows(session, snapshot.id, rows)

    append_audit(
        session,
        actor=actor,
        action="SNAPSHOT_CREATED",
        entity="snapshot",
        entity_id=str(snapshot.id),
        before=None,
        after={
            "term_id": term_id,
            "phase": snapshot.phase,
            "contents": counts,
            "source_gaps": source_gaps,
        },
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


def latest_snapshot_for_term(
    session: Session, term_id: str, *, phase: SnapshotPhase | str | None = None
) -> Snapshot | None:
    """The most recent snapshot of `term_id`, or None when it was never pulled.

    Callers pin a snapshot per term: a snapshot of another term says nothing
    about the term being configured. `phase` narrows the search to pulls taken
    at one workflow point (Snapshot 2 is the latest `enrollment` pull); leaving
    it out accepts any phase.
    """
    query = select(Snapshot).where(Snapshot.term_id == term_id)
    if phase is not None:
        query = query.where(Snapshot.phase == SnapshotPhase(phase).value)
    return session.scalar(
        query.order_by(Snapshot.pulled_at.desc(), Snapshot.id.desc())
    )


def snapshot_rows(session: Session, snapshot_id: uuid.UUID) -> dict[str, list[dict]]:
    """The persisted normalised rows of a snapshot, per dataset in IB order.

    Everything a solve needs comes from here: no IB call is made on read.
    """
    rows: dict[str, list[dict]] = defaultdict(list)
    stored = session.scalars(
        select(SnapshotRow)
        .where(SnapshotRow.snapshot_id == snapshot_id)
        .order_by(SnapshotRow.dataset, SnapshotRow.ordinal)
    )
    for row in stored:
        rows[row.dataset].append(row.payload)
    return {dataset: rows.get(dataset, []) for dataset in DATASETS}


def to_view(session: Session, snapshot: Snapshot) -> SnapshotView:
    return SnapshotView(
        snapshot_id=snapshot.id,
        term_id=snapshot.term_id,
        phase=snapshot.phase,
        pulled_at=iso_utc(snapshot.pulled_at),
        pulled_by=snapshot.pulled_by,
        contents=SnapshotContents(rows=snapshot_rows(session, snapshot.id)),
        source_gaps=snapshot.source_gaps,
    )

"""Setup master data: the draft, its validation gate and published versions.

The draft is the one row being edited; every save is validated first
(`validate_setup`) and audited. Publishing re-validates, copies the draft into
an immutable `SetupVersion` and audits it; a version is never updated.

Validation always runs against one pinned snapshot: the one the caller names,
or the one the draft was last saved against. A snapshot of another term is
never used, and the published version records the snapshot it was checked with.
"""

from __future__ import annotations

import csv
import uuid
from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import SetupDraftRow, SetupVersion, Snapshot
from campus_sat.ib.adapter import IBAdapter
from campus_sat.rbac.capabilities import Actor
from campus_sat.setup.validation import (
    FacultySetup,
    SetupDraft,
    ValidationError,
    validate_setup,
)
from campus_sat.snapshots.service import get_snapshot, latest_snapshot_for_term
from campus_sat.timeutil import iso_utc

#: The draft is a singleton row: this is its primary key.
DRAFT_ID = 1


class SetupRejected(ValueError):
    """The draft failed validation; `errors` says why."""

    def __init__(self, errors: list[ValidationError]) -> None:
        self.errors = errors
        super().__init__("; ".join(error.reason for error in errors))


class DraftNotFound(LookupError):
    pass


class SetupVersionNotFound(LookupError):
    pass


class RejectedRow(BaseModel):
    """One CSV row that did not load, by file line number, with the reason."""

    row: int
    reason: str


class ImportResult(BaseModel):
    loaded: int
    rejected: list[RejectedRow]


class SetupVersionView(BaseModel):
    setup_version_id: uuid.UUID
    version: int
    snapshot_id: uuid.UUID | None
    published_at: str
    published_by: str
    setup: dict


class PublishResult(BaseModel):
    setup_version_id: uuid.UUID
    published_at: str
    published_by: str


def resolve_snapshot(
    session: Session,
    *,
    snapshot_id: uuid.UUID | None = None,
    term_id: str | None = None,
    draft: SetupDraftRow | None = None,
) -> Snapshot | None:
    """The one snapshot validation runs against, or None before any was pulled.

    An explicitly named snapshot wins, then the configured term's latest
    snapshot, then the snapshot the draft was last saved against. Never "the
    latest across all terms": another term's snapshot says nothing about this
    term's master data. Raises `SnapshotNotFound` for an unknown snapshot id.
    """
    if snapshot_id is not None:
        return get_snapshot(session, snapshot_id)
    if term_id is not None:
        return latest_snapshot_for_term(session, term_id)
    if draft is not None and draft.snapshot_id is not None:
        return session.get(Snapshot, draft.snapshot_id)
    return None


def prefill(ib: IBAdapter | None, term_id: str | None) -> SetupDraft:
    """An empty draft whose faculty come from IB (the only dataset IB holds).

    Raises `KeyError` when IB does not know `term_id`, so the route can answer
    404 instead of pretending the term has an empty draft.
    """
    if ib is None or term_id is None:
        return SetupDraft()
    rows = ib.fetch_faculty(term_id)
    return SetupDraft(
        faculty=[
            FacultySetup(
                id=row.faculty_id,
                courses=list(row.qualified_courses),
                contact_hour_limit=row.contact_hour_limit,
            )
            for row in rows
        ]
    )


def get_draft(session: Session) -> SetupDraftRow | None:
    return session.get(SetupDraftRow, DRAFT_ID)


def draft_payload(session: Session, row: SetupDraftRow | None = None) -> dict:
    """The stored (or supplied) draft row as its normalised payload."""
    if row is None:
        row = get_draft(session)
    return SetupDraft.from_payload(row.payload if row else {}).to_payload()


def save_draft(
    session: Session,
    draft: SetupDraft,
    actor: Actor,
    snapshot: Snapshot | None = None,
) -> dict:
    """Validate and store the draft. Raises `SetupRejected` and stores nothing on error.

    A named `snapshot` is stored with the draft (replacing any earlier pin), so
    a later publish validates the same master data even when the caller does not
    name it again. An un-pinned save keeps the pin already stored: saving the
    form without naming a term never silently unpins it.
    """
    errors = validate_setup(draft, snapshot)
    if errors:
        raise SetupRejected(errors)

    row = get_draft(session)
    before = row.payload if row is not None else None
    after = draft.to_payload()
    snapshot_id = snapshot.id if snapshot is not None else None
    if row is None:
        row = SetupDraftRow(
            id=DRAFT_ID, payload=after, snapshot_id=snapshot_id, updated_by=actor.actor_id
        )
        session.add(row)
    else:
        row.payload = after
        if snapshot is not None:
            row.snapshot_id = snapshot_id
        row.updated_by = actor.actor_id

    append_audit(
        session,
        actor=actor,
        action="SETUP_DRAFT_UPDATED",
        entity="setup_draft",
        entity_id=str(DRAFT_ID),
        before=before,
        after=after,
    )
    session.commit()
    return after


def publish_setup(
    session: Session,
    draft: SetupDraft | None,
    actor: Actor,
    snapshot: Snapshot | None = None,
) -> SetupVersion:
    """Freeze `draft` into a new immutable `SetupVersion` and audit it.

    `draft=None` publishes the stored draft (what the API does); a caller that
    already holds the draft passes it directly. The version records the pinned
    `snapshot` it was validated against.
    """
    if draft is None:
        row = get_draft(session)
        if row is None:
            raise DraftNotFound("no setup draft to publish")
        draft = SetupDraft.from_payload(row.payload)

    errors = validate_setup(draft, snapshot)
    if errors:
        raise SetupRejected(errors)

    latest = session.scalar(select(SetupVersion).order_by(SetupVersion.version.desc()))
    version = SetupVersion(
        id=uuid.uuid4(),
        version=(latest.version + 1) if latest else 1,
        payload=draft.to_payload(),
        snapshot_id=snapshot.id if snapshot is not None else None,
        published_by=actor.actor_id,
    )
    session.add(version)
    session.flush()

    append_audit(
        session,
        actor=actor,
        action="SETUP_PUBLISHED",
        entity="setup_version",
        entity_id=str(version.id),
        before=None,
        after={
            **version.payload,
            "snapshot_id": str(version.snapshot_id) if version.snapshot_id else None,
        },
    )
    session.commit()
    return version


#: CSV header -> the draft partition it fills. First column is the target,
#: second the allowed value (`room_course_types` is the only partitioned one).
IMPORT_COLUMNS: dict[tuple[str, str], str] = {
    ("room", "course_type"): "room_course_types",
}


@dataclass(frozen=True)
class _ParsedCsv:
    """The import file, once its header has been matched to a partition."""

    partition: str
    target_column: str
    value_column: str
    rows: list[dict[str, str]]


def _parse_csv(text: str) -> _ParsedCsv | str:
    """The parsed file, or the reason its header cannot be imported."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return "the import file is empty"
    header = [cell.strip().lower() for cell in next(csv.reader([lines[0]]))]
    partition = IMPORT_COLUMNS.get(tuple(header))
    if partition is None:
        expected = [f"{target},{value}" for target, value in IMPORT_COLUMNS]
        return f"unrecognised header {header}: expected one of {expected}"
    rows = [
        {
            column: (cells[index].strip() if index < len(cells) else "")
            for index, column in enumerate(header)
        }
        for cells in (next(csv.reader([line])) for line in lines[1:])
    ]
    return _ParsedCsv(
        partition=partition,
        target_column=header[0],
        value_column=header[1],
        rows=rows,
    )


def import_csv(
    session: Session,
    text: str,
    actor: Actor,
    snapshot: Snapshot | None = None,
) -> ImportResult:
    """Load the valid rows of a CSV into the draft; report each rejected row.

    Every row goes through the same `validate_setup` as the structured PUT, so
    the import can never accept what the form rejects. Valid rows are saved
    together; a row is rejected when the draft *with* it would be invalid.
    """
    parsed = _parse_csv(text)
    if isinstance(parsed, str):
        return ImportResult(loaded=0, rejected=[RejectedRow(row=1, reason=parsed)])

    candidate = SetupDraft.from_payload(draft_payload(session))
    loaded = 0
    rejected: list[RejectedRow] = []
    for line_number, cells in enumerate(parsed.rows, start=2):
        target_value = cells.get(parsed.target_column, "")
        allowed = cells.get(parsed.value_column, "")
        if not target_value:
            rejected.append(
                RejectedRow(
                    row=line_number,
                    reason=f"{parsed.target_column} is required (got an empty value)",
                )
            )
            continue
        if not allowed:
            rejected.append(
                RejectedRow(
                    row=line_number,
                    reason=f"{parsed.value_column} is required (got an empty value)",
                )
            )
            continue

        trial = candidate.model_copy(deep=True)
        getattr(trial.partitions, parsed.partition).setdefault(target_value, set()).add(allowed)
        errors = validate_setup(trial, snapshot)
        if errors:
            rejected.append(
                RejectedRow(row=line_number, reason="; ".join(e.reason for e in errors))
            )
            continue
        candidate = trial
        loaded += 1

    if loaded:
        save_draft(session, candidate, actor, snapshot)
    return ImportResult(loaded=loaded, rejected=rejected)


def get_setup_version(session: Session, version_id: uuid.UUID) -> SetupVersion:
    version = session.get(SetupVersion, version_id)
    if version is None:
        raise SetupVersionNotFound(str(version_id))
    return version


def latest_setup_version(session: Session) -> SetupVersion | None:
    """The most recently published setup version, or None before any publish."""
    return session.scalar(select(SetupVersion).order_by(SetupVersion.version.desc()))


def to_version_view(version: SetupVersion) -> SetupVersionView:
    return SetupVersionView(
        setup_version_id=version.id,
        version=version.version,
        snapshot_id=version.snapshot_id,
        published_at=iso_utc(version.published_at),
        published_by=version.published_by,
        setup=version.payload,
    )


def to_publish_result(version: SetupVersion) -> PublishResult:
    return PublishResult(
        setup_version_id=version.id,
        published_at=iso_utc(version.published_at),
        published_by=version.published_by,
    )

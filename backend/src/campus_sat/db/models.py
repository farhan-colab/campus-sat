"""SQLAlchemy models for the walking skeleton.

Snapshots, their normalised rows and audit entries are append-only: none of
these models exposes an update path, and the services that write them only
ever insert.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Snapshot(Base):
    """One frozen pull of a term from IB.

    `phase` is the point in the term's workflow the pull was taken at:
    `provisional` (before teaching starts, the projection reads this one) or
    `enrollment` (Snapshot 2, after Add/Drop, carrying the term's actual
    enrollments and the Registrar's override flags; re-optimisation reads it).
    """

    __tablename__ = "snapshots"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="provisional")
    pulled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    pulled_by: Mapped[str] = mapped_column(String(128), nullable=False)
    contents: Mapped[dict] = mapped_column(JSON, nullable=False)
    raw_payloads: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_gaps: Mapped[list] = mapped_column(JSON, nullable=False)


class SnapshotRow(Base):
    """One normalised row of one dataset, frozen into a snapshot.

    Rows are written once, when the snapshot is created, and are only ever
    read afterwards; `(snapshot_id, dataset, ordinal)` identifies a row and
    `ordinal` preserves the order IB returned the dataset in.
    """

    __tablename__ = "snapshot_rows"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("snapshots.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class SetupDraftRow(Base):
    """The single setup draft being edited.

    There is exactly one row (id 1); each save replaces its payload and appends
    an audit entry. `snapshot_id` is the snapshot the draft was last validated
    against, so a later publish keeps checking the same master data.
    Publishing copies the draft into `SetupVersion`.
    """

    __tablename__ = "setup_drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)


class SetupVersion(Base):
    """A published setup version: immutable once written, only ever inserted.

    `snapshot_id` pins the master data the setup was validated against, so a
    published version can always be traced back to what it was checked with.
    """

    __tablename__ = "setup_versions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(unique=True, nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    published_by: Mapped[str] = mapped_column(String(128), nullable=False)


class ProjectionVersion(Base):
    """One projected section count per course for one term, frozen.

    A projection version is immutable once written: nothing is ever updated in
    place. An override inserts a new version whose `previous_version_id` names
    the one it supersedes, so override history is a chain; a fresh recompute
    starts a new chain with `previous_version_id=None`. `snapshot_id` and
    `setup_version_id` pin the frozen snapshot and setup version the projection
    was computed from; a later snapshot never changes this row. A term's version
    numbers are unique (`(term_id, version)`).
    """

    __tablename__ = "projection_versions"
    __table_args__ = (
        UniqueConstraint("term_id", "version", name="uq_projection_versions_term_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(nullable=False)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    setup_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    previous_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)


class AuditEntry(Base):
    __tablename__ = "audit_entries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

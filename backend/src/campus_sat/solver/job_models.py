"""Solve jobs: the database row, its states, and its request/view shapes.

A solve job is the asynchronous boundary around the pure solver kernel. The
Registrar pins the versions a solve is allowed to read
(`snapshot_id`, `setup_version_id`, `projection_version_id`,
`constraint_config_version_id`, `weight_profile_id`); the job is queued; a
worker (`job_runner`) later runs the kernel and stores the outcome on the row.

The row is audit-able state, not an immutable record: `status`, `cancel_requested`
and the outcome columns are written by `job_runner` as the job progresses.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import JSON, Boolean, DateTime, Float, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from campus_sat.db.models import Base, utcnow
from campus_sat.solver.models import Diagnostic, Placement, SolveMetrics
from campus_sat.timeutil import iso_utc


class SolveJobStatus(StrEnum):
    """`QUEUED > RUNNING > FEASIBLE | INFEASIBLE | CANCELLED | FAILED`."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    FEASIBLE = "FEASIBLE"
    INFEASIBLE = "INFEASIBLE"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


#: States a job never leaves: a terminal job is never picked up by the worker.
TERMINAL_STATUSES: frozenset[SolveJobStatus] = frozenset(
    {
        SolveJobStatus.FEASIBLE,
        SolveJobStatus.INFEASIBLE,
        SolveJobStatus.CANCELLED,
        SolveJobStatus.FAILED,
    }
)


class SolveJob(Base):
    """One asynchronous solve request and its outcome.

    `cancel_requested` is the flag `cancel_job` flips: for a `QUEUED` job the
    row becomes `CANCELLED` at once; for a `RUNNING` job the runner sees the
    flag and stores `CANCELLED` instead of a result. The `metrics`,
    `diagnostic`, `best_so_far` and `runtime_seconds` columns are the quality
    and runtime record every Phase 1 solve job keeps.
    """

    __tablename__ = "solve_jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SolveJobStatus.QUEUED.value, index=True
    )
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # --- pinned inputs: the versions this solve is allowed to read ----------
    snapshot_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    setup_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    projection_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    #: Constraint configuration version id (a string id: the concrete config
    #: versions arrive with a later task). None = no configuration pinned yet.
    constraint_config_version_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    weight_profile_id: Mapped[str] = mapped_column(String(128), nullable=False)

    # --- lifecycle ----------------------------------------------------------
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- outcome / measurement ---------------------------------------------
    runtime_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: `SolveMetrics` as JSON: the quality record (hard violations, soft
    #: penalty, overloads, unmet, proven optimal).
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: `Diagnostic` as JSON when the term is INFEASIBLE.
    diagnostic: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: The schedule found (section id -> placement) when FEASIBLE.
    best_so_far: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: Why the job FAILED, when the run raised instead of returning a verdict.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


# --- request / view shapes ------------------------------------------------------


class SolveRequest(BaseModel):
    """What the Registrar pins when submitting a solve job."""

    model_config = ConfigDict(extra="forbid")

    projection_version_id: uuid.UUID
    #: Any string id naming the objective weights to use (the concrete
    #: profiles arrive in a later task); pinned and recorded verbatim.
    weight_profile_id: str
    #: Optional constraint-configuration version id; pinned when given.
    constraint_config_version_id: str | None = None

    @field_validator("weight_profile_id")
    @classmethod
    def _weight_profile_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a weight profile id is required")
        return value.strip()

    @field_validator("constraint_config_version_id")
    @classmethod
    def _config_id_is_not_blank_when_given(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("a constraint config version id cannot be blank")
        return value.strip() if value is not None else None


class PinnedVersions(BaseModel):
    """The versions a job pins: no later snapshot, setup or projection reaches it."""

    snapshot_id: uuid.UUID
    setup_version_id: uuid.UUID
    projection_version_id: uuid.UUID
    constraint_config_version_id: str | None = None
    weight_profile_id: str


class SubmitSolveResult(BaseModel):
    """The API answer to "solve this projection": the accepted job's id."""

    job_id: uuid.UUID


class SolveJobView(BaseModel):
    """A solve job as polled: its state, pins and whatever result exists yet."""

    job_id: uuid.UUID
    term_id: str
    status: SolveJobStatus
    #: True once a cancellation has been requested. A RUNNING job stays RUNNING
    #: until the worker finishes and records CANCELLED, so this is how a poller
    #: sees a pending cancellation; a QUEUED job cancelled is already CANCELLED.
    cancel_requested: bool
    pinned: PinnedVersions
    best_so_far: dict[str, Placement] | None = None
    metrics: SolveMetrics | None = None
    diagnostic: Diagnostic | None = None
    runtime_seconds: float | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None


def to_view(job: SolveJob) -> SolveJobView:
    """The polled view of one job row."""
    return SolveJobView(
        job_id=job.id,
        term_id=job.term_id,
        status=SolveJobStatus(job.status),
        cancel_requested=bool(job.cancel_requested),
        pinned=PinnedVersions(
            snapshot_id=job.snapshot_id,
            setup_version_id=job.setup_version_id,
            projection_version_id=job.projection_version_id,
            constraint_config_version_id=job.constraint_config_version_id,
            weight_profile_id=job.weight_profile_id,
        ),
        best_so_far=(
            {
                section_id: Placement.model_validate(placement)
                for section_id, placement in job.best_so_far.items()
            }
            if job.best_so_far is not None
            else None
        ),
        metrics=SolveMetrics.model_validate(job.metrics) if job.metrics is not None else None,
        diagnostic=(
            Diagnostic.model_validate(job.diagnostic) if job.diagnostic is not None else None
        ),
        runtime_seconds=job.runtime_seconds,
        error=job.error,
        created_at=iso_utc(job.created_at),
        started_at=iso_utc(job.started_at) if job.started_at is not None else None,
        finished_at=iso_utc(job.finished_at) if job.finished_at is not None else None,
    )

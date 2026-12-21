"""Export reconciliation: per-section outcomes and their persisted report.

Every export is a versioned batch (`ExportBatch`). Its reconciliation report
says, for every section the run touched, what happened:

- `APPLIED`: the section was written (or a stale, enrollment-free section removed).
- `ALREADY_APPLIED`: an earlier batch of the same schedule version applied it;
  the re-run wrote nothing for it.
- `FAILED`: PeopleSoft rejected the write; the reason is recorded, and the run
  never retries it on its own.
- `DIVERGED_SKIPPED`: PeopleSoft no longer matched the pinned snapshot when the
  batch re-validated before writing; nothing was written.
- `PENDING_REMOVAL`: PeopleSoft holds the section, the version omits it, and it
  holds enrollments; it is left in place for a Registrar decision.

Outcomes are keyed by the canonical `section_ref` string in storage and in the
API (`section_key` is re-exported here for callers building keys).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field
from sqlalchemy import JSON, Boolean, DateTime, String, Uuid
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.db.models import Base, utcnow
from campus_sat.ib.contracts import SectionKey
from campus_sat.schedule.versions import (  # noqa: F401  (re-exported section identity)
    parse_section_ref,
    section_key,
    section_ref,
)
from campus_sat.timeutil import iso_utc

__all__ = [
    "ExportBatch",
    "ExportBatchNotFound",
    "ExportBatchView",
    "Outcome",
    "get_export_batch",
    "parse_section_ref",
    "section_key",
    "section_ref",
    "summarise_outcomes",
    "to_view",
]


class Outcome(StrEnum):
    """What one touched section reconciled to in an export batch."""

    APPLIED = "APPLIED"
    ALREADY_APPLIED = "ALREADY_APPLIED"
    FAILED = "FAILED"
    DIVERGED_SKIPPED = "DIVERGED_SKIPPED"
    PENDING_REMOVAL = "PENDING_REMOVAL"


class ExportBatch(Base):
    """One export run of one approved schedule version, and its reconciliation.

    `approver` is the Registrar whose approval the schedule version carries (the
    approval record the batch answers to); `run_by` is the actor who ran the
    export. `outcomes` maps every touched section's canonical ref to an
    `Outcome` value; `reasons` explains the non-success ones.
    """

    __tablename__ = "export_batches"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    schedule_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    approver: Mapped[str] = mapped_column(String(128), nullable=False)
    run_by: Mapped[str] = mapped_column(String(128), nullable=False)
    #: True when pre-export re-validation found divergence and aborted the run.
    aborted_divergence: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    outcomes: Mapped[dict] = mapped_column(JSON, nullable=False)
    reasons: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    @property
    def outcomes_by_section(self) -> dict[SectionKey, Outcome]:
        return {
            parse_section_ref(ref): Outcome(outcome)
            for ref, outcome in (self.outcomes or {}).items()
        }

    @property
    def reasons_by_section(self) -> dict[SectionKey, str]:
        return {
            parse_section_ref(ref): reason for ref, reason in (self.reasons or {}).items()
        }


class ExportBatchView(BaseModel):
    """The reconciliation report: what each touched section reconciled to."""

    export_batch_id: uuid.UUID
    schedule_version_id: uuid.UUID
    term_id: str
    approver: str
    run_by: str
    aborted_divergence: bool
    created_at: str
    #: Canonical section ref -> outcome.
    outcomes: dict[str, Outcome]
    #: Canonical section ref -> why it is not APPLIED / ALREADY_APPLIED.
    reasons: dict[str, str]
    #: Count of sections per outcome (all five outcomes, zeros included).
    summary: dict[str, int] = Field(default_factory=dict)


def summarise_outcomes(outcomes: dict) -> dict[str, int]:
    """Counts per outcome, with every outcome present (0 when none)."""
    counts = {outcome.value: 0 for outcome in Outcome}
    for outcome in outcomes.values():
        counts[Outcome(outcome).value] += 1
    return counts


def to_view(batch: ExportBatch) -> ExportBatchView:
    outcomes = {ref: Outcome(value) for ref, value in (batch.outcomes or {}).items()}
    return ExportBatchView(
        export_batch_id=batch.id,
        schedule_version_id=batch.schedule_version_id,
        term_id=batch.term_id,
        approver=batch.approver,
        run_by=batch.run_by,
        aborted_divergence=bool(batch.aborted_divergence),
        created_at=iso_utc(batch.created_at),
        outcomes=outcomes,
        reasons=dict(batch.reasons or {}),
        summary=summarise_outcomes(outcomes),
    )


class ExportBatchNotFound(LookupError):
    """No export batch with that id."""


def get_export_batch(session: Session, export_batch_id: uuid.UUID) -> ExportBatch:
    batch = session.get(ExportBatch, export_batch_id)
    if batch is None:
        raise ExportBatchNotFound(str(export_batch_id))
    return batch

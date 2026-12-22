"""Schedule versions: assignments, proposals and the approved schedule.

A schedule change is a versioned proposal `{base, proposed, diff, impact report,
requested by, approved by, status}`. Only an approved proposal produces a
`ScheduleVersion`: the immutable snapshot of one schedule that export is allowed
to push to PeopleSoft, pinned to the frozen `snapshot_id` its assignment was
computed against (the expectation pre-export re-validation compares PeopleSoft
to).

A section is identified by `(Term, Course, Section)`; `section_ref` is the
canonical string form used for JSON keys (stored payloads, reconciliation
reports), and `parse_section_ref` is its inverse.

`ImpactReport` here is the minimal report carried by a Phase 1 proposal,
derived from the solve's metrics and diagnostic; Task 8 computes the full
impact preview (clashes, affected students/faculty/rooms, utilisation, drift,
unmet demand). It also carries what re-optimisation has to say: the drift
against the schedule it replaces and the Registrar-override enrolment
exceptions, resolved or unresolved. A proposal without an impact report cannot
be approved.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, String, Uuid, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.db.models import Base, utcnow
from campus_sat.ib.contracts import SectionKey, SectionWriteDTO
from campus_sat.solver.models import (
    Diagnostic,
    DriftSummary,
    Overload,
    OverrideException,
    SolveMetrics,
    Unmet,
)
from campus_sat.timeutil import iso_utc

# --- section identity -----------------------------------------------------------


def section_key(term: str, course: str, section: str) -> SectionKey:
    """The `(Term, Course, Section)` identity of a section."""
    return SectionKey(term_id=term, course_id=course, section=section)


#: Separator between the three parts of a canonical section reference. None of a
#: term, course or section id is expected to carry it.
SECTION_REF_SEPARATOR = "|"


def section_ref(key: SectionKey) -> str:
    """The canonical string form of a section key (a JSON object key)."""
    return SECTION_REF_SEPARATOR.join((key.term_id, key.course_id, key.section))


def parse_section_ref(ref: str) -> SectionKey:
    """The section key a canonical reference string names."""
    term_id, course_id, section = ref.split(SECTION_REF_SEPARATOR)
    return SectionKey(term_id=term_id, course_id=course_id, section=section)


# --- the assignment a schedule puts into PeopleSoft ----------------------------


class ScheduleAssignment(BaseModel):
    """The sections a schedule writes to PeopleSoft, keyed by `(Term, Course, Section)`.

    `sections` maps each `SectionKey` to the exact `SectionWriteDTO` export
    writes. `term_id` names the term and `snapshot_id` pins the frozen snapshot
    the assignment was computed against.
    """

    model_config = ConfigDict(frozen=True)

    term_id: str
    snapshot_id: uuid.UUID | None = None
    sections: dict[SectionKey, SectionWriteDTO] = Field(default_factory=dict)

    def without(self, key: SectionKey) -> ScheduleAssignment:
        """This assignment with `key` left out (a section the schedule drops)."""
        remaining = {
            other: write for other, write in self.sections.items() if other != key
        }
        return self.model_copy(update={"sections": remaining})

    def payload(self) -> dict:
        """The JSON-ready form stored on a proposal / schedule version."""
        return {
            "term_id": self.term_id,
            "snapshot_id": str(self.snapshot_id) if self.snapshot_id is not None else None,
            "sections": [write.model_dump(mode="json") for write in self.sections.values()],
        }

    @classmethod
    def from_payload(cls, payload: dict) -> ScheduleAssignment:
        sections: dict[SectionKey, SectionWriteDTO] = {}
        for row in payload.get("sections") or []:
            write = SectionWriteDTO.model_validate(row)
            sections[write.key] = write
        snapshot_id = payload.get("snapshot_id")
        return cls(
            term_id=str(payload.get("term_id") or ""),
            snapshot_id=uuid.UUID(snapshot_id) if snapshot_id else None,
            sections=sections,
        )


def diff_assignments(
    base: ScheduleAssignment | None, proposed: ScheduleAssignment
) -> dict:
    """The proposal's diff: which section refs were added, removed or changed."""
    base_sections = base.sections if base is not None else {}
    added = [section_ref(key) for key in proposed.sections if key not in base_sections]
    removed = [section_ref(key) for key in base_sections if key not in proposed.sections]
    changed = [
        section_ref(key)
        for key, write in proposed.sections.items()
        if key in base_sections and base_sections[key] != write
    ]
    return {"added": added, "removed": removed, "changed": changed}


# --- impact report (minimal until Task 8) --------------------------------------


class ImpactReport(BaseModel):
    """The minimal impact preview a proposal carries before approval.

    Derived from the solve's metrics and diagnostic: the section count and the
    quality figures the Registrar reviewed, plus - for a post-Add/Drop
    re-optimisation - the drift against the schedule it replaces and every
    Registrar-override enrolment exception, resolved or unresolved. Task 8
    replaces this with the full impact computation; approval requires *a* report
    either way.
    """

    model_config = ConfigDict(frozen=True)

    section_count: int = 0
    hard_violations: int = 0
    soft_penalty: float = 0.0
    overloads: list[Overload] = Field(default_factory=list)
    unmet: list[Unmet] = Field(default_factory=list)
    diagnostic: Diagnostic | None = None
    drift: DriftSummary | None = None
    resolved_exceptions: list[OverrideException] = Field(default_factory=list)
    unresolved_exceptions: list[OverrideException] = Field(default_factory=list)

    @classmethod
    def from_solve(
        cls,
        metrics: SolveMetrics | dict | None,
        diagnostic: Diagnostic | dict | None = None,
        *,
        section_count: int = 0,
        resolved_exceptions: list[OverrideException] | None = None,
        unresolved_exceptions: list[OverrideException] | None = None,
    ) -> ImpactReport:
        """The minimal report for a solve outcome (metrics JSON or model)."""
        parsed_metrics = _coerce(SolveMetrics, metrics)
        parsed_diagnostic = _coerce(Diagnostic, diagnostic)
        exceptions = {
            "resolved_exceptions": list(resolved_exceptions or []),
            "unresolved_exceptions": list(unresolved_exceptions or []),
        }
        if parsed_metrics is None:
            return cls(
                section_count=section_count, diagnostic=parsed_diagnostic, **exceptions
            )
        return cls(
            section_count=section_count,
            hard_violations=parsed_metrics.hard_violations,
            soft_penalty=parsed_metrics.soft_penalty,
            overloads=list(parsed_metrics.overloads),
            unmet=list(parsed_metrics.unmet),
            diagnostic=parsed_diagnostic,
            drift=parsed_metrics.drift,
            **exceptions,
        )


def _coerce(model, value):
    if value is None or isinstance(value, model):
        return value
    return model.model_validate(value)


# --- proposal / version rows ----------------------------------------------------


class ProposalStatus(StrEnum):
    """`PROPOSED` awaits the Registrar; `APPROVED` produced its schedule version."""

    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    #: Reserved for proposals carrying unresolved exceptions (Task 7).
    NEEDS_REGISTRAR_DECISION = "NEEDS_REGISTRAR_DECISION"


class ScheduleProposal(Base):
    """One proposed schedule change, versioned by its base and its approval state.

    `proposed` is a `ScheduleAssignment` payload; `diff` names the section refs
    added, removed and changed against `base_version_id`; `impact_report` is
    the impact preview approval requires. Proposal rows carry workflow state
    (`status`, `approved_by`); the immutable record is the `ScheduleVersion`
    approval creates.
    """

    __tablename__ = "schedule_proposals"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ProposalStatus.PROPOSED.value, index=True
    )
    base_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    proposed: Mapped[dict] = mapped_column(JSON, nullable=False)
    diff: Mapped[dict] = mapped_column(JSON, nullable=False)
    impact_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def assignment(self) -> ScheduleAssignment:
        return ScheduleAssignment.from_payload(self.proposed or {})


class ScheduleVersion(Base):
    """An approved schedule, immutable once written.

    `proposal_id` names the approving proposal and `approved_by` the Registrar
    who approved it; a row without both was not produced by an approval and is
    therefore refused by export. `snapshot_id` pins the frozen snapshot the
    assignment was computed against, which pre-export re-validation compares
    PeopleSoft to. `version` is the term's running schedule version number.
    """

    __tablename__ = "schedule_versions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    base_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    impact_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    @property
    def assignment(self) -> ScheduleAssignment:
        return ScheduleAssignment.from_payload(self.payload or {})

    @property
    def sections(self) -> dict[SectionKey, SectionWriteDTO]:
        """The schedule's sections, keyed by `(Term, Course, Section)`."""
        return self.assignment.sections


# --- lookups, errors and views --------------------------------------------------


class ProposalNotFound(LookupError):
    """No proposal with that id."""


class ScheduleVersionNotFound(LookupError):
    """No schedule version with that id."""


class ProposalNotApprovable(ValueError):
    """The proposal is not in a state the Registrar can approve."""


class MissingImpactReport(ProposalNotApprovable):
    """The proposal carries no impact report: approval requires one."""


def get_proposal(session: Session, proposal_id: uuid.UUID) -> ScheduleProposal:
    proposal = session.get(ScheduleProposal, proposal_id)
    if proposal is None:
        raise ProposalNotFound(str(proposal_id))
    return proposal


def get_schedule_version(session: Session, schedule_version_id: uuid.UUID) -> ScheduleVersion:
    version = session.get(ScheduleVersion, schedule_version_id)
    if version is None:
        raise ScheduleVersionNotFound(str(schedule_version_id))
    return version


def next_schedule_version_number(session: Session, term_id: str) -> int:
    """The term's next schedule version number (max + 1)."""
    latest = session.scalar(
        select(func.max(ScheduleVersion.version)).where(ScheduleVersion.term_id == term_id)
    )
    return (latest or 0) + 1


class ScheduleVersionView(BaseModel):
    """One approved schedule version, as approval returns it."""

    schedule_version_id: uuid.UUID
    term_id: str
    version: int
    proposal_id: uuid.UUID | None
    snapshot_id: uuid.UUID | None
    approved_by: str | None
    approved_at: str | None
    #: The sections the version writes, keyed by canonical section reference.
    sections: dict[str, SectionWriteDTO]
    section_count: int


def to_version_view(version: ScheduleVersion) -> ScheduleVersionView:
    sections = version.sections
    return ScheduleVersionView(
        schedule_version_id=version.id,
        term_id=version.term_id,
        version=version.version,
        proposal_id=version.proposal_id,
        snapshot_id=version.snapshot_id,
        approved_by=version.approved_by,
        approved_at=(
            iso_utc(version.approved_at) if version.approved_at is not None else None
        ),
        sections={section_ref(key): write for key, write in sections.items()},
        section_count=len(sections),
    )


class ProposalView(BaseModel):
    """One proposal as the API returns it: its status, drift and exceptions.

    `drift` and the exception lists come from the proposal's impact report, so a
    reader sees exactly what the Registrar will be shown before approving: what
    moved against the schedule it replaces, and which Registrar-override
    enrolment clashes the solver resolved or left for their decision.
    """

    proposal_id: uuid.UUID
    term_id: str
    status: str
    base_version_id: uuid.UUID | None
    snapshot_id: uuid.UUID | None
    requested_by: str
    approved_by: str | None
    created_at: str
    diff: dict = Field(default_factory=dict)
    drift: DriftSummary | None = None
    resolved_exceptions: list[OverrideException] = Field(default_factory=list)
    unresolved_exceptions: list[OverrideException] = Field(default_factory=list)
    #: The sections the proposal writes, keyed by canonical section reference.
    sections: dict[str, SectionWriteDTO] = Field(default_factory=dict)
    section_count: int = 0


def to_proposal_view(proposal: ScheduleProposal) -> ProposalView:
    impact = (
        ImpactReport.model_validate(proposal.impact_report)
        if proposal.impact_report
        else ImpactReport()
    )
    sections = proposal.assignment.sections
    return ProposalView(
        proposal_id=proposal.id,
        term_id=proposal.term_id,
        status=proposal.status,
        base_version_id=proposal.base_version_id,
        snapshot_id=proposal.snapshot_id,
        requested_by=proposal.requested_by,
        approved_by=proposal.approved_by,
        created_at=iso_utc(proposal.created_at),
        diff=dict(proposal.diff or {}),
        drift=impact.drift,
        resolved_exceptions=list(impact.resolved_exceptions),
        unresolved_exceptions=list(impact.unresolved_exceptions),
        sections={section_ref(key): write for key, write in sections.items()},
        section_count=len(sections),
    )

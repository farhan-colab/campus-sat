"""The Registrar exception editor: governed hand edits of a schedule.

The Registrar can hand-edit a section's placement (day, time, room, faculty) for
a case the solver cannot satisfy (PRD §11.0). A hand edit is governed exactly
like a solver change:

- **A versioned proposal.** The edit becomes a new *unapproved* proposal whose
  base is the approved schedule in force, whose diff names the section it
  changed, and whose approval and export take the ordinary path - nothing is
  applied silently.
- **A solver-computed impact preview.** Shown before approval: the diff of the
  edited schedule against the schedule in force (student clashes created or
  resolved, students/faculty/rooms affected, drift, utilisation by building)
  plus the kernel's metrics from a *local* re-solve that fixes every other
  placement and the edited section's own day, start time and faculty. So the
  kernel measures exactly the schedule the Registrar wrote: student clashes,
  faculty double-booking and contact-hour overloads, room eligibility.
- **Explicit approval and an audit trail**: `EXCEPTION_EDIT_PROPOSED` carries
  the target proposal as its entity id (`EXCEPTION_EDIT_REJECTED` records an
  edit refused before any proposal existed).
- **A solver gap.** Every applied edit is logged as a `SolverGapRecord` - the
  input scenario the solver was given and what the human did - so manual edits
  are never silent and feed later solver improvement.

The local re-solve is a measurement, not a gate. A hand edit may create a
student clash or exceed a contact-hour limit; the preview then carries the
kernel's diagnostic (or the overloads it reports), and the edit is still stored
as a proposal awaiting the Registrar's explicit approval. Zero hard-constraint
violations is a guarantee on the schedules the *solver* emits; a hand edit is the
Registrar's own exception, which is exactly why it needs an approval record.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import JSON, DateTime, String, Uuid, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import (
    ConstraintConfig,
    current_constraint_config,
    replace_parameter,
)
from campus_sat.db.models import Base, utcnow
from campus_sat.export.service import create_proposal
from campus_sat.ib.contracts import SectionKey, SectionWriteDTO
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.impact import ImpactReport, compute_impact
from campus_sat.schedule.reexport import (
    ReoptimisationInputs,
    build_local_inputs,
    format_meeting_times,
    parse_meeting_times,
    reference_schedule,
    section_id_for,
)
from campus_sat.schedule.versions import (
    SECTION_REF_SEPARATOR,
    ProposalStatus,
    ScheduleAssignment,
    ScheduleProposal,
    ScheduleVersion,
    get_proposal,
    get_schedule_version,
    parse_section_ref,
)
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import (
    Diagnostic,
    Placement,
    SectionRequirement,
    SolveInput,
    SolveMetrics,
    SolveOutput,
    TermGrid,
)
from campus_sat.timeutil import iso_utc

#: A teaching day is 24 hours of minutes; times are minutes after midnight.
_DAY_MINUTES = 24 * 60


# --- the edit the Registrar submits -------------------------------------------------


class SectionEdit(BaseModel):
    """One hand edit of one section's placement.

    `section` names the section as a kernel section id (`CHEM-101-002`) or a
    canonical section ref (`T1|CHEM-101|002`). At least one field must change:
    `days` restate the weekly teaching days, `start_min` / `end_min` the meeting
    window in minutes after midnight (a new start keeps the section's length
    unless `end_min` is given too), and `room_id` / `faculty_id` the placement.
    """

    model_config = ConfigDict(extra="forbid")

    section: str = Field(min_length=1)
    days: list[str] | None = None
    start_min: int | None = Field(default=None, ge=0, lt=_DAY_MINUTES)
    end_min: int | None = Field(default=None, ge=0, lt=_DAY_MINUTES)
    room_id: str | None = None
    faculty_id: str | None = None

    @field_validator("days")
    @classmethod
    def _days_are_distinct_labels(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if not value:
            raise ValueError("days must name at least one teaching day")
        if any(not day.strip() for day in value):
            raise ValueError("days must be non-blank day labels")
        if len(set(value)) != len(value):
            raise ValueError("days must not repeat a day")
        return value

    @model_validator(mode="after")
    def _something_changes(self) -> SectionEdit:
        if (
            self.days is None
            and self.start_min is None
            and self.end_min is None
            and self.room_id is None
            and self.faculty_id is None
        ):
            raise ValueError(
                "a section edit must change at least one of days, start_min, end_min, "
                "room_id, faculty_id"
            )
        if (
            self.start_min is not None
            and self.end_min is not None
            and self.end_min <= self.start_min
        ):
            raise ValueError("end_min must be after start_min")
        return self


class ExceptionEditInvalid(ValueError):
    """The edit cannot be applied to the schedule as written."""


class ExceptionEditSectionNotFound(LookupError):
    """The proposal's schedule does not include the section being edited."""


@dataclass(frozen=True)
class _Change:
    """One applied field change: which section, what it was, what it becomes."""

    section_id: str
    edit: SectionEdit
    before: dict
    after: dict


class ExceptionEditResult(BaseModel):
    """The outcome of one hand edit: its preview, its gap record, its proposal."""

    impact_preview: ImpactReport
    requires_approval: bool = True
    gap_log_id: uuid.UUID
    #: The unapproved proposal the edit created (approval exports it).
    proposal_id: uuid.UUID


# --- the solver-gap record ----------------------------------------------------------


class SolverGapRecord(Base):
    """One Registrar hand edit, logged as a solver gap (PRD §11.0).

    `scenario` is the input scenario the solver was given at the point of the
    hand edit (the term, the proposal being edited, its status and what the
    solver left open); `human_action` is what the human did (every field changed,
    before and after); `solver` is what the kernel said about the edited
    schedule in the local re-solve (`feasible`, its diagnostic, metrics and
    exceptions). Rows are append-only: a gap is a record of what happened.
    """

    __tablename__ = "solver_gap_records"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    #: The proposal whose schedule the Registrar edited.
    proposal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    #: The unapproved proposal the edit created.
    new_proposal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    scenario: Mapped[dict] = mapped_column(JSON, nullable=False)
    human_action: Mapped[dict] = mapped_column(JSON, nullable=False)
    solver: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class SolverGapNotFound(LookupError):
    """No solver-gap record with that id."""


class SolverGapRecordView(BaseModel):
    """One solver-gap record as a reader sees it."""

    gap_log_id: uuid.UUID
    term_id: str
    proposal_id: uuid.UUID
    new_proposal_id: uuid.UUID | None = None
    scenario: dict = Field(default_factory=dict)
    human_action: dict = Field(default_factory=dict)
    solver: dict = Field(default_factory=dict)
    created_by: str
    created_at: str


def to_gap_view(record: SolverGapRecord) -> SolverGapRecordView:
    return SolverGapRecordView(
        gap_log_id=record.id,
        term_id=record.term_id,
        proposal_id=record.proposal_id,
        new_proposal_id=record.new_proposal_id,
        scenario=dict(record.scenario or {}),
        human_action=dict(record.human_action or {}),
        solver=dict(record.solver or {}),
        created_by=record.created_by,
        created_at=iso_utc(record.created_at),
    )


def get_gap_record(session: Session, gap_log_id: uuid.UUID) -> SolverGapRecordView:
    """The solver-gap record with that id (`SolverGapNotFound` when there is none)."""
    record = session.get(SolverGapRecord, gap_log_id)
    if record is None:
        raise SolverGapNotFound(str(gap_log_id))
    return to_gap_view(record)


# --- the hand edit ------------------------------------------------------------------


def apply_exception_edit(
    session: Session,
    proposal_id: uuid.UUID,
    edits: Sequence[SectionEdit],
    actor: Actor,
) -> ExceptionEditResult:
    """Apply a Registrar's hand edit to the schedule of `proposal_id`.

    Validates every edit, measures the edited schedule with a local kernel
    re-solve (every other placement fixed), stores the edit as a new *unapproved*
    proposal based on the schedule in force, writes the solver-gap record and
    audits `EXCEPTION_EDIT_PROPOSED` against the target proposal. Raises
    `ProposalNotFound`, `ExceptionEditSectionNotFound`, `ExceptionEditInvalid`,
    or the input errors a term without a projection/snapshot raises - before any
    proposal exists. Every refused edit is audited `EXCEPTION_EDIT_REJECTED`,
    an empty edit list included.
    """
    target = get_proposal(session, proposal_id)
    if not edits:
        exc = ExceptionEditInvalid("a hand edit needs at least one section edit")
        _audit_rejected(session, actor, target, edits, exc)
        raise exc
    current = target.assignment

    try:
        edited, changes = _apply_edits(current, edits)
    except (ExceptionEditInvalid, ExceptionEditSectionNotFound) as exc:
        _audit_rejected(session, actor, target, edits, exc)
        raise

    base, reference_assignment = _base_and_reference(session, target)
    inputs = build_local_inputs(session, target.term_id, current.sections)
    try:
        _validate_against_inputs(inputs.solve_input, changes)
    except ExceptionEditInvalid as exc:
        _audit_rejected(session, actor, target, edits, exc)
        raise

    reference_placements = reference_schedule(reference_assignment.sections).placements
    edited_placements = reference_schedule(edited.sections).placements
    output, local_input = local_re_solve(
        inputs, edited_placements, current_constraint_config(session)
    )
    diagnostic = _real_diagnostic(output.diagnostic, inputs)
    metrics = _real_metrics(output.metrics, inputs)

    impact = compute_impact(
        reference=reference_placements,
        option=edited_placements,
        students=inputs.students,
        metrics=metrics,
        diagnostic=diagnostic,
        exceptions=output.exceptions,
        unmet_demand=inputs.unmet_demand,
        section_count=len(edited.sections),
        rooms=local_input.rooms,
        building_by_room=inputs.room_buildings,
        grid=inputs.solve_input.term,
    )
    proposal = create_proposal(session, base, edited, impact, actor, status=ProposalStatus.PROPOSED)

    gap = SolverGapRecord(
        id=uuid.uuid4(),
        term_id=target.term_id,
        proposal_id=target.id,
        new_proposal_id=proposal.id,
        scenario=_scenario(target, base, target.impact_report),
        human_action={
            "proposal_id": str(proposal.id),
            "edits": [
                {"section": change.section_id, "before": change.before, "after": change.after}
                for change in changes
            ],
        },
        solver=_solver_summary(output, diagnostic, metrics),
        created_by=actor.actor_id,
    )
    session.add(gap)
    session.flush()
    append_audit(
        session,
        actor=actor,
        action="EXCEPTION_EDIT_PROPOSED",
        entity="schedule_proposal",
        entity_id=str(target.id),
        before={
            "proposal_id": str(target.id),
            "status": target.status,
            "sections": {change.section_id: change.before for change in changes},
        },
        after={
            "term_id": target.term_id,
            "new_proposal_id": str(proposal.id),
            "gap_log_id": str(gap.id),
            "requires_approval": True,
            "sections": {change.section_id: change.after for change in changes},
            "impact_preview": impact.model_dump(mode="json"),
        },
    )
    session.commit()
    return ExceptionEditResult(
        impact_preview=impact,
        requires_approval=True,
        gap_log_id=gap.id,
        proposal_id=proposal.id,
    )


# --- what the edit is applied to ------------------------------------------------------


def _base_and_reference(
    session: Session, target: ScheduleProposal
) -> tuple[ScheduleVersion | None, ScheduleAssignment]:
    """The approved schedule in force (the edit's base) and its assignment.

    An approved target's own schedule version is the base; an unapproved
    target's base version is. A target with neither keys off its own schedule,
    which is then also what the edit is diffed against.
    """
    if target.status == ProposalStatus.APPROVED.value:
        version = session.scalar(
            select(ScheduleVersion)
            .where(ScheduleVersion.proposal_id == target.id)
            .order_by(ScheduleVersion.version.desc())
            .limit(1)
        )
        if version is not None:
            return version, version.assignment
    if target.base_version_id is not None:
        base = get_schedule_version(session, target.base_version_id)
        return base, base.assignment
    return None, target.assignment


def _resolve_section(
    sections: Mapping[SectionKey, SectionWriteDTO], name: str
) -> SectionKey:
    """The section a hand edit names: a kernel section id or a canonical ref."""
    if name.count(SECTION_REF_SEPARATOR) == 2:
        key = parse_section_ref(name)
        if key in sections:
            return key
        raise ExceptionEditSectionNotFound(
            f"the schedule does not include section {name!r}"
        )
    for key in sections:
        if section_id_for(key) == name:
            return key
    raise ExceptionEditSectionNotFound(f"the schedule does not include section {name!r}")


def _apply_edits(
    current: ScheduleAssignment, edits: Sequence[SectionEdit]
) -> tuple[ScheduleAssignment, list[_Change]]:
    """The edited assignment and the field changes each edit made."""
    writes: dict[SectionKey, SectionWriteDTO] = dict(current.sections)
    changes: list[_Change] = []
    for edit in edits:
        key = _resolve_section(writes, edit.section)
        write = writes[key]
        times = parse_meeting_times(list(write.meeting_times))
        if times is None:
            raise ExceptionEditInvalid(
                f"section {edit.section!r} has no weekly meeting pattern to edit"
            )
        days, start_min, end_min = times
        before = {
            "days": list(days),
            "start_min": start_min,
            "end_min": end_min,
            "room_id": write.room_id,
            "faculty_id": write.faculty_id,
        }
        new_days = list(edit.days) if edit.days is not None else list(days)
        new_start = edit.start_min if edit.start_min is not None else start_min
        if edit.end_min is not None:
            new_end = edit.end_min
        elif edit.start_min is not None:
            new_end = new_start + (end_min - start_min)  # a moved start keeps the length
        else:
            new_end = end_min
        if new_end <= new_start:
            raise ExceptionEditInvalid(
                f"section {edit.section!r}: end_min {new_end} must be after start_min {new_start}"
            )
        new_room = edit.room_id if edit.room_id is not None else write.room_id
        new_faculty = edit.faculty_id if edit.faculty_id is not None else write.faculty_id
        after = {
            "days": new_days,
            "start_min": new_start,
            "end_min": new_end,
            "room_id": new_room,
            "faculty_id": new_faculty,
        }
        writes[key] = write.model_copy(
            update={
                # A Phase 1 section has one weekly meeting pattern.
                "meeting_times": [format_meeting_times(new_days, new_start, new_end)],
                "room_id": new_room,
                "faculty_id": new_faculty,
            }
        )
        changes.append(
            _Change(section_id=section_id_for(key), edit=edit, before=before, after=after)
        )
    return current.model_copy(update={"sections": writes}), changes


def _validate_against_inputs(solve_input: SolveInput, changes: Sequence[_Change]) -> None:
    """Check every edited field against the pinned inputs the kernel reads.

    A day must be a teaching day of the term grid, an edited meeting window must
    fit one of its daily slots (the rule the kernel verifies a schedule against),
    a room must be one of the pinned snapshot's rooms that fits the section, and
    a faculty member must be qualified for its course.
    """
    rooms = {room.room_id: room for room in solve_input.rooms}
    for change in changes:
        try:
            section = solve_input.section(change.section_id)
        except KeyError as exc:
            raise ExceptionEditInvalid(
                f"section {change.section_id!r} has no requirements in the pinned inputs"
            ) from exc
        edit = change.edit
        after = change.after
        if edit.days is not None:
            unknown = [day for day in after["days"] if day not in solve_input.term.teaching_days]
            if unknown:
                raise ExceptionEditInvalid(
                    f"section {change.section_id!r}: {unknown[0]!r} is not a teaching day of "
                    f"the term grid ({list(solve_input.term.teaching_days)})"
                )
        if edit.start_min is not None or edit.end_min is not None:
            fits = any(
                after["start_min"] == slot_start and after["end_min"] <= slot_end
                for slot_start, slot_end in solve_input.term.slots_per_day_minutes
            )
            if not fits:
                raise ExceptionEditInvalid(
                    f"section {change.section_id!r}: {after['start_min']}-{after['end_min']} "
                    "does not fit a teaching slot of the term grid"
                )
        if edit.room_id is not None:
            room = rooms.get(after["room_id"])
            if room is None:
                raise ExceptionEditInvalid(
                    f"section {change.section_id!r}: room {after['room_id']!r} is not in the "
                    "pinned snapshot"
                )
            if not solve_input.room(after["room_id"]).allows(section):
                raise ExceptionEditInvalid(
                    f"section {change.section_id!r}: room {after['room_id']!r} cannot hold it "
                    "(room type or capacity)"
                )
        if edit.faculty_id is not None:
            if after["faculty_id"] not in solve_input.qualified_for(section):
                raise ExceptionEditInvalid(
                    f"section {change.section_id!r}: faculty {after['faculty_id']!r} is not "
                    f"qualified to teach {section.course_id}"
                )


# --- the local re-solve ---------------------------------------------------------------


def local_re_solve(
    inputs: ReoptimisationInputs,
    placements: Mapping[str, Placement],
    config: ConstraintConfig | None = None,
) -> tuple[SolveOutput, SolveInput]:
    """Re-solve the edited schedule with every placement fixed (the local check).

    The kernel gets one legal placement per section - the edited schedule's -
    and nothing else:

    - days and start time are fixed by the drift rules (a zero window, no
      day-change exemptions) with a grid whose daily slots are exactly the fixed
      starts, so an off-grid provisional start stays where it is;
    - each section can only be taught by the faculty the edited schedule puts on
      it: the section's course id is made unique to it and each faculty member's
      qualifications are restated per section, which is what the kernel's own
      faculty-qualification constraint enforces;
    - the real rooms, the real faculty (qualifications, contact-hour limits) and
      the students' enrolled sections are the pinned inputs', so room
      eligibility/double-booking, faculty double-booking and contact-hour
      overloads and every student clash are the kernel's own verdict.

    Returns the kernel's output and the input it ran on. The acceptance replay
    re-solves the schedule it is about to approve through this same call, so the
    metrics it reports - the contact-hour overloads among them - are measured on
    the approved schedule itself.
    """
    base = inputs.solve_input
    synthetic = {section_id: f"~{section_id}" for section_id in placements}
    fixed = [section for section in base.sections if section.section_id in placements]
    sections = [
        section.model_copy(
            update={
                "course_id": synthetic[section.section_id],
                "meetings_per_week": len(placements[section.section_id].days),
                "session_minutes": (
                    placements[section.section_id].end_min
                    - placements[section.section_id].start_min
                ),
            }
        )
        for section in fixed
    ]
    faculty = [
        member.model_copy(
            update={
                "qualified_courses": [
                    synthetic[section.section_id]
                    for section in sections
                    if placements[section.section_id].faculty_id == member.faculty_id
                ]
            }
        )
        for member in base.faculty
        if any(
            placements[section.section_id].faculty_id == member.faculty_id
            for section in sections
        )
    ]
    local_input = base.model_copy(
        update={
            "term": TermGrid(
                days=list(base.term.days),
                slots_per_day_minutes=_fixed_slots(placements, sections),
                holidays=list(base.term.holidays),
            ),
            "sections": sections,
            "faculty": faculty,
            "drift_reference": dict(placements),
            "allow_day_changes_for": [],
            "drift_window_minutes": 0,
        }
    )
    # The current institute configuration applies to the local re-solve too, with
    # its drift window pinned to 0 so the edited start time is fixed.
    local_config = (
        replace_parameter(config, "drift", "same_day_window_minutes", 0)
        if config is not None
        else None
    )
    output = (
        solve(local_input, local_config)
        if local_config is not None
        else solve(local_input)
    )
    return output, local_input


def _fixed_slots(
    placements: Mapping[str, Placement], sections: Sequence[SectionRequirement]
) -> list[tuple[int, int]]:
    """One daily slot per fixed start time, long enough for its longest section."""
    longest: dict[int, int] = {}
    for section in sections:
        place = placements[section.section_id]
        length = place.end_min - place.start_min
        longest[place.start_min] = max(longest.get(place.start_min, length), length)
    return [(start, start + length) for start, length in sorted(longest.items())]


def _course_map(inputs: ReoptimisationInputs) -> dict[str, str]:
    """The local re-solve's synthetic section course ids -> the real course ids."""
    return {
        f"~{section.section_id}": inputs.reference.keys[section.section_id].course_id
        for section in inputs.solve_input.sections
        if section.section_id in inputs.reference.keys
    }


def _real_diagnostic(
    diagnostic: Diagnostic | None, inputs: ReoptimisationInputs
) -> Diagnostic | None:
    """The kernel's diagnostic with the local re-solve's synthetic course ids mapped back."""
    if diagnostic is None:
        return None
    courses = _course_map(inputs)
    return diagnostic.model_copy(
        update={
            "affected_courses": [
                courses.get(course_id, course_id)
                for course_id in dict.fromkeys(diagnostic.affected_courses)
            ]
        }
    )


def _real_metrics(metrics: SolveMetrics, inputs: ReoptimisationInputs) -> SolveMetrics:
    """The kernel's metrics with the local re-solve's synthetic course ids mapped back."""
    courses = _course_map(inputs)
    return metrics.model_copy(
        update={
            "unmet": [
                unmet.model_copy(update={"course_id": courses.get(unmet.course_id, unmet.course_id)})
                for unmet in metrics.unmet
            ]
        }
    )


# --- what is recorded ---------------------------------------------------------------


def _scenario(
    target: ScheduleProposal, base: ScheduleVersion | None, target_impact: dict | None
) -> dict:
    """The input scenario the solver was given when the human took over.

    The term and the proposal being edited, the approved version it is diffed
    against, and what the solver left open there (unresolved override
    exceptions, overloads, drift) - all read from the stored records.
    """
    impact = ImpactReport.model_validate(target_impact) if target_impact else ImpactReport()
    return {
        "term_id": target.term_id,
        "target_proposal_id": str(target.id),
        "target_status": target.status,
        "base_version_id": str(base.id) if base is not None else None,
        "snapshot_id": str(target.snapshot_id) if target.snapshot_id is not None else None,
        "target_unresolved_exceptions": [
            exception.model_dump(mode="json") for exception in impact.unresolved_exceptions
        ],
        "target_overloads": [overload.model_dump(mode="json") for overload in impact.overloads],
        "target_drift": (
            impact.drift.model_dump(mode="json") if impact.drift is not None else None
        ),
    }


def _solver_summary(
    output: SolveOutput, diagnostic: Diagnostic | None, metrics: SolveMetrics
) -> dict:
    """What the kernel said about the edited schedule in the local re-solve."""
    return {
        "status": output.status,
        "hard_feasible": output.status == "FEASIBLE",
        "diagnostic": diagnostic.model_dump(mode="json") if diagnostic is not None else None,
        "soft_penalty": metrics.soft_penalty,
        "preference_violations": metrics.preference_violations,
        "overloads": [overload.model_dump(mode="json") for overload in metrics.overloads],
        "unmet": [unmet.model_dump(mode="json") for unmet in metrics.unmet],
        "exceptions": [exception.model_dump(mode="json") for exception in output.exceptions],
    }


def _audit_rejected(
    session: Session,
    actor: Actor,
    target: ScheduleProposal,
    edits: Sequence[SectionEdit],
    exc: Exception,
) -> None:
    """Record a hand edit that was refused before any proposal existed."""
    append_audit(
        session,
        actor=actor,
        action="EXCEPTION_EDIT_REJECTED",
        entity="schedule_proposal",
        entity_id=str(target.id),
        before=None,
        after={
            "term_id": target.term_id,
            "proposal_id": str(target.id),
            "edits": [edit.model_dump(mode="json") for edit in edits],
            "reason": str(exc),
        },
    )
    session.commit()

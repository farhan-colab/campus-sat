"""Post-Add/Drop re-optimisation: Snapshot 2, drift and override exceptions.

`reoptimise` turns the term's actual enrollments into a new schedule proposal:

1. **The drift reference** is the term's latest approved schedule version: the
   provisionally approved schedule the final one must stay close to. Its
   sections are re-optimised (in the same `(Term, Course, Section)` set), and
   each section's placement is the reference its drift is measured against.
   Every meeting-time entry PeopleSoft holds for a section is read as one weekly
   pattern, and a section whose meeting times name no single pattern has no
   drift reference: it is named in the run's audit row
   (`drift_reference_unmeasured`) rather than dropped silently.
2. **Snapshot 2** is the term's latest `enrollment`-phase snapshot: a fresh pull
   after Add/Drop carrying the actual enrollments and the Registrar's override
   flags. When the term has none, one is pulled (and audited as any snapshot is).
3. **The kernel input** takes the approved version's sections, the rooms and
   faculty rules the provisional solve was pinned to (the enrolment-phase
   snapshot's rooms with the setup version's faculty rules), the enrolments as
   seat-count overrides, the students' enrolled sections, and the Registrar's
   day-change exemptions.
4. **Enrolments**: a section's seat requirement is its approved capacity; an
   actual enrollment above it raises the requirement, so a section that outgrew
   its room is reseated. An enrollment that names no section cannot be
   attributed to a scheduled section, so it takes part in neither the seat count
   nor the clash analysis - and it is counted in the run's audit row
   (`enrolments_unattributed`), never dropped in silence. An enrollment flagged
   `override` is the Registrar's force-enrolment: a pair of sections a student
   holds at once that includes one is an explicit exception the kernel resolves
   or reports, never a clash accepted as valid.
5. **Drift rules** (PRD §4): room and faculty change freely; a start time moves
   at most the configured same-day drift window (`drift.same_day_window_minutes`
   in the constraint configuration, 60 minutes by default) inside the same day;
   a day pattern changes only for the sections the Registrar listed in
   `allow_day_changes_for`. A reference naming a section the term does not
   schedule is refused (`UnknownDayChangeSection`), never echoed as if it
   exempted something. The constraint configuration the term is re-optimised
   under is read once (`ReoptimisationInputs.constraint_config`) and passed to
   the kernel exactly as a solve job pins it.
6. **The result** is an *unapproved* proposal: `PROPOSED` for the Registrar's
   approval, or `NEEDS_REGISTRAR_DECISION` when an override clash is left
   unresolved. An unsolvable term yields no proposal at all: it is audited and
   raised with the kernel's diagnostic (`ReoptimisationInfeasible`).

Section identity: a kernel section id is `"{course_id}-{section}"` (for example
`CHEM-101-002`), the form the drift summary, the override exceptions and
`allow_day_changes_for` speak. The canonical `section_ref` form
(`T1|CHEM-101|002`) is accepted in `allow_day_changes_for` too, so callers
holding an export outcome's key need not translate it.

Pins: the proposal inherits the approved version as its base and pins Snapshot 2
as the snapshot it was computed against, so approval freezes a version export
can re-validate PeopleSoft against.

Task 8 builds on these inputs: `build_reoptimisation_inputs` returns the pinned
`ReoptimisationInputs` one pass reads (the options comparison runs the same
input once per weight profile), and `build_local_inputs` returns the same shapes
for a schedule the Registrar hand-edits, reading frozen data only.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import ConstraintConfig, current_constraint_config
from campus_sat.db.models import ProjectionVersion, SetupVersion, Snapshot
from campus_sat.export.service import create_proposal
from campus_sat.ib.adapter import IBAdapter
from campus_sat.ib.contracts import EnrollmentDTO, RoomDTO, SectionKey, SectionWriteDTO
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.impact import UnmetDemand, projection_unmet_demand
from campus_sat.schedule.versions import (
    ImpactReport,
    ProposalStatus,
    ScheduleAssignment,
    ScheduleVersion,
    parse_section_ref,
)
from campus_sat.setup.service import get_setup_version
from campus_sat.snapshots.service import (
    SnapshotNotFound,
    SnapshotPhase,
    create_snapshot,
    get_snapshot,
    latest_snapshot_for_term,
)
from campus_sat.solver.job_runner import (
    DEFAULT_MEETINGS_PER_WEEK,
    DEFAULT_SESSION_MINUTES,
    build_solve_input,
)
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import (
    DriftSummary,
    OverrideEnrollment,
    OverrideException,
    Placement,
    SectionRequirement,
    SolveInput,
    SolveOutput,
    StudentEnrollment,
)

#: The separator between a section's days and its times in a meeting-time entry.
_MEETING_TIME_SEPARATOR = " "
_TIME_SEPARATOR = "-"
_DAY_SEPARATOR = ","


class ReoptimisationRequiresApprovedSchedule(LookupError):
    """The term has no approved schedule version to re-optimise from."""


class ReoptimisationRequiresProjection(LookupError):
    """The term has no projection version to read the rooms and faculty rules from."""


class ReoptimisationInfeasible(ValueError):
    """No schedule exists for the enrollment-phase inputs; the diagnostic says why."""


class ReoptimisationUnknownTerm(LookupError):
    """The IB port does not know a term that has an approved schedule."""


class UnknownDayChangeSection(ValueError):
    """`allow_day_changes_for` names a section the term does not schedule."""


class ReoptimisationResult(BaseModel):
    """One re-optimisation: the proposal it created, its drift and its exceptions."""

    proposal_id: uuid.UUID
    status: str
    drift: DriftSummary | None = None
    resolved_exceptions: list[OverrideException] = Field(default_factory=list)
    unresolved_exceptions: list[OverrideException] = Field(default_factory=list)


# --- section identity ------------------------------------------------------------


def section_id_for(key: SectionKey) -> str:
    """The kernel section id of a section key: `"{course_id}-{section}"`."""
    return f"{key.course_id}-{key.section}"


def _exempt_section_ids(
    allow_day_changes_for: Iterable[str], scheduled: Iterable[str]
) -> list[str]:
    """The kernel section ids the Registrar exempted from the no-day-change rule.

    A reference is the kernel section id (`CHEM-101-002`) or the canonical
    `section_ref` (`T1|CHEM-101|002`). A reference naming a section the term
    does not schedule exempts nothing, so it is refused with
    `UnknownDayChangeSection` rather than echoed as if it had been applied.
    """
    known = set(scheduled)
    exempt: list[str] = []
    unknown: list[str] = []
    for reference in allow_day_changes_for:
        if reference in known:
            section_id = reference
        elif reference.count("|") == 2:
            section_id = section_id_for(parse_section_ref(reference))
        else:
            section_id = reference
        if section_id not in known:
            unknown.append(reference)
            continue
        if section_id not in exempt:
            exempt.append(section_id)
    if unknown:
        raise UnknownDayChangeSection(
            "allow_day_changes_for names sections the term does not schedule: "
            f"{sorted(set(unknown))}"
        )
    return exempt


# --- meeting times -----------------------------------------------------------------


def format_meeting_times(days: Iterable[str], start_min: int, end_min: int) -> str:
    """`"MON,WED 08:00-09:00"`: one entry of a PeopleSoft section's meeting times."""
    return (
        f"{_DAY_SEPARATOR.join(days)} {_clock(start_min)}{_TIME_SEPARATOR}{_clock(end_min)}"
    )


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def parse_meeting_times(meeting_times: list[str]) -> tuple[list[str], int, int] | None:
    """The (days, start, end) of a section's weekly meeting pattern.

    Every entry PeopleSoft holds is read, never just the first: entries naming
    the same daily window are one pattern (their days merged in order), so a
    section whose two meeting days are listed separately keeps both. Returns
    None when there is no entry, an entry does not name a day and a time range,
    or two entries name different daily windows (a pattern no single placement
    can express). Such a section has no placement to measure drift against, and
    `reference_schedule` records it as unmeasured instead of dropping it.
    """
    days: list[str] = []
    window: tuple[int, int] | None = None
    for raw in meeting_times:
        entry = raw.strip()
        days_part, _, times_part = entry.partition(_MEETING_TIME_SEPARATOR)
        start_clock, _, end_clock = times_part.partition(_TIME_SEPARATOR)
        entry_days = [day.strip() for day in days_part.split(_DAY_SEPARATOR) if day.strip()]
        if not entry_days or not start_clock or not end_clock:
            return None
        try:
            entry_window = (_minutes(start_clock), _minutes(end_clock))
        except ValueError:
            return None
        if entry_window[1] <= entry_window[0]:
            return None
        if window is not None and entry_window != window:
            return None
        window = entry_window
        for day in entry_days:
            if day not in days:
                days.append(day)
    if window is None:
        return None
    return days, window[0], window[1]


# --- the drift reference and the sections it schedules ----------------------------


@dataclass(frozen=True)
class ReferenceSchedule:
    """A schedule as the kernel sees it: its sections and their placements.

    `sections` are the kernel requirements (ids `"{course}-{section}"`),
    `placements` the placement each section holds (the drift reference),
    `keys` the `(Term, Course, Section)` identity of each kernel section id,
    `capacities` its approved seat count and `unmeasured` the section ids whose
    placement could not be read from PeopleSoft's meeting times (with why), so
    a section without a drift reference is recorded, never silently dropped.
    """

    sections: list[SectionRequirement]
    placements: dict[str, Placement]
    keys: dict[str, SectionKey]
    capacities: dict[str, int]
    unmeasured: dict[str, str]


def reference_schedule(sections: Mapping[SectionKey, SectionWriteDTO]) -> ReferenceSchedule:
    """The kernel sections and placements of a schedule's written sections."""
    requirements: list[SectionRequirement] = []
    placements: dict[str, Placement] = {}
    keys: dict[str, SectionKey] = {}
    capacities: dict[str, int] = {}
    unmeasured: dict[str, str] = {}
    for key, write in sections.items():
        section_id = section_id_for(key)
        keys[section_id] = key
        capacities[section_id] = write.capacity
        times = parse_meeting_times(list(write.meeting_times))
        requirements.append(
            SectionRequirement(
                section_id=section_id,
                course_id=key.course_id,
                meetings_per_week=len(times[0]) if times else DEFAULT_MEETINGS_PER_WEEK,
                session_minutes=(
                    times[2] - times[1] if times else DEFAULT_SESSION_MINUTES
                ),
                expected_enrollment=write.capacity,
            )
        )
        if times is None:
            unmeasured[section_id] = (
                "no meeting times: the section has no weekly pattern to measure drift against"
                if not write.meeting_times
                else "meeting times do not name one weekly day/time pattern"
            )
        elif write.room_id and write.faculty_id:
            placements[section_id] = Placement(
                room_id=write.room_id,
                faculty_id=write.faculty_id,
                days=times[0],
                start_min=times[1],
                end_min=times[2],
            )
        else:
            unmeasured[section_id] = "no room or faculty placement to measure drift against"
    return ReferenceSchedule(
        sections=requirements,
        placements=placements,
        keys=keys,
        capacities=capacities,
        unmeasured=unmeasured,
    )


# --- enrolments -> kernel inputs ---------------------------------------------------


def _enrolment_inputs(
    snapshot: Snapshot, reference: ReferenceSchedule
) -> tuple[list[OverrideEnrollment], list[StudentEnrollment], int]:
    """The seat-count overrides, the students' enrolled sections and the unattributed count.

    A seat count is raised above its approved capacity by an actual enrollment
    larger than it, never lowered. An enrollment naming no scheduled section is
    attributed to none and counted (returned as the third value), so a term's
    unmatched enrolments are recorded in the audit row instead of dropped
    silently.
    """
    rows = (snapshot.raw_payloads or {}).get("enrollments") or []
    enrolled: dict[str, set[str]] = {}
    forced: dict[str, set[str]] = {}
    counts: dict[str, int] = {}
    unattributed = 0
    for row in rows:
        enrolment = EnrollmentDTO.model_validate(row)
        section_id = (
            section_id_for(
                SectionKey(
                    term_id=snapshot.term_id,
                    course_id=enrolment.course_id,
                    section=enrolment.section,
                )
            )
            if enrolment.section
            else None
        )
        if section_id is None or section_id not in reference.keys:
            unattributed += 1
            continue  # not attributable to a section the term schedules
        enrolled.setdefault(enrolment.student_id, set()).add(section_id)
        if enrolment.override:
            forced.setdefault(enrolment.student_id, set()).add(section_id)
        counts[section_id] = counts.get(section_id, 0) + 1

    students = [
        StudentEnrollment(
            student_id=student_id,
            section_ids=sorted(section_ids),
            override_sections=sorted(forced.get(student_id, set())),
        )
        for student_id, section_ids in sorted(enrolled.items())
    ]
    overrides = [
        OverrideEnrollment(section_id=section_id, enrolled=count)
        for section_id, count in sorted(counts.items())
        if count > reference.capacities.get(section_id, 0)
    ]
    return overrides, students, unattributed


# --- lookups ----------------------------------------------------------------------


def latest_approved_version(session: Session, term_id: str) -> ScheduleVersion | None:
    """The term's latest approved schedule version, or None when it has none."""
    return session.scalar(
        select(ScheduleVersion)
        .where(ScheduleVersion.term_id == term_id)
        .order_by(ScheduleVersion.version.desc())
        .limit(1)
    )


def _pinned_rules(
    session: Session, term_id: str, base: ScheduleVersion | None
) -> tuple[SetupVersion, ProjectionVersion]:
    """The setup version and projection the provisional schedule was computed under.

    The projection pinned to the base version's snapshot is preferred; when
    there is no base version, or it pins no snapshot (or its snapshot has no
    projection), the term's latest projection stands in. Its setup version
    carries the faculty rules the kernel reads; the rooms come from the
    enrolment-phase snapshot the solve reads.
    """
    query = select(ProjectionVersion).where(ProjectionVersion.term_id == term_id)
    projection = None
    if base is not None and base.snapshot_id is not None:
        projection = session.scalar(
            query.where(ProjectionVersion.snapshot_id == base.snapshot_id)
            .order_by(ProjectionVersion.version.desc())
            .limit(1)
        )
    if projection is None:
        projection = session.scalar(
            query.order_by(ProjectionVersion.version.desc()).limit(1)
        )
    if projection is None:
        raise ReoptimisationRequiresProjection(
            f"term {term_id!r} has no projection version to read rooms and faculty rules from"
        )
    return get_setup_version(session, projection.setup_version_id), projection


def room_buildings(snapshot: Snapshot) -> dict[str, str]:
    """Room id -> building, from the snapshot's rooms dataset (never live IB)."""
    rows = (snapshot.raw_payloads or {}).get("rooms") or []
    return {
        dto.room_id: dto.building for dto in (RoomDTO.model_validate(row) for row in rows)
    }


# --- the pinned inputs of one re-optimisation pass --------------------------------


@dataclass(frozen=True)
class ReoptimisationInputs:
    """Everything one re-optimisation pass over a term reads, pinned.

    `solve_input` is the kernel input the term is solved from: the pinned
    projection's sections replaced by `reference.sections`, the rooms and the
    faculty rules of the pinned snapshot and setup, the actual enrolments as seat
    overrides and enrolled students, the drift reference and the Registrar's
    day-change exemptions. A weight profile runs this same input with its own
    weights, so an options comparison differs only by the profile.

    `unmet_demand` is the pinned projection's own per-course unmet demand (no
    solve produces it), so every impact report built from these inputs carries
    what the projection says is left without a seat.
    """

    term_id: str
    #: The term's latest approved schedule version (None: a hand edit of a term
    #: whose schedule was never approved, resolved from the edited proposal).
    base: ScheduleVersion | None
    snapshot: Snapshot
    setup: SetupVersion
    projection: ProjectionVersion
    reference: ReferenceSchedule
    solve_input: SolveInput
    students: list[StudentEnrollment]
    overrides: list[OverrideEnrollment]
    #: Room id -> building, for the impact report's utilisation by building.
    room_buildings: dict[str, str]
    #: The pinned projection's unmet demand, per course and tier.
    unmet_demand: list[UnmetDemand]
    #: The current published constraint configuration this pass reads (None: defaults).
    constraint_config: ConstraintConfig | None = None
    #: Enrolments naming no section the schedule holds: counted, never dropped silently.
    unattributed_enrolments: int = 0


def _inputs_for(
    session: Session,
    term_id: str,
    *,
    base: ScheduleVersion | None,
    snapshot: Snapshot,
    sections: Mapping[SectionKey, SectionWriteDTO],
    allow_day_changes_for: Iterable[str] = (),
) -> ReoptimisationInputs:
    """The kernel input for `sections`, solved against `snapshot` and the pinned rules."""
    setup, projection = _pinned_rules(session, term_id, base)
    config = current_constraint_config(session)
    reference = reference_schedule(sections)
    template = build_solve_input(snapshot, projection, setup, config=config)
    overrides, students, unattributed = _enrolment_inputs(snapshot, reference)
    exempt = _exempt_section_ids(allow_day_changes_for, reference.keys)
    solve_input = SolveInput(
        term=template.term,
        sections=reference.sections,
        rooms=template.rooms,
        faculty=template.faculty,
        # The pinned->kernel mapping yields no component links in Phase 1, so
        # none are passed: the template's links name its own section ids.
        overrides=overrides,
        enrolled_students=students,
        drift_reference=reference.placements,
        allow_day_changes_for=exempt,
        # The configured drift window is read by the kernel from `config`; this
        # input default is the Phase 1 window a config-less solve keeps.
    )
    return ReoptimisationInputs(
        term_id=term_id,
        base=base,
        snapshot=snapshot,
        setup=setup,
        projection=projection,
        reference=reference,
        solve_input=solve_input,
        students=students,
        overrides=overrides,
        room_buildings=room_buildings(snapshot),
        unmet_demand=projection_unmet_demand(projection.payload),
        constraint_config=config,
        unattributed_enrolments=unattributed,
    )


def build_reoptimisation_inputs(
    session: Session,
    ib: IBAdapter,
    term_id: str,
    actor: Actor,
    *,
    allow_day_changes_for: Iterable[str] = (),
) -> ReoptimisationInputs:
    """The pinned inputs of one re-optimisation of `term_id`.

    The drift reference is the term's latest approved schedule version, and
    Snapshot 2 is its latest `enrollment`-phase snapshot, pulled now (audited as
    any snapshot is) when the term has none yet. Raises
    `ReoptimisationRequiresApprovedSchedule`, `ReoptimisationUnknownTerm` (the IB
    port does not know a term that has an approved schedule),
    `ReoptimisationRequiresProjection`, `UnknownDayChangeSection` or
    `SnapshotNotFound` before any solve.
    """
    base = latest_approved_version(session, term_id)
    if base is None:
        raise ReoptimisationRequiresApprovedSchedule(
            f"term {term_id!r} has no approved schedule version to re-optimise from"
        )
    snapshot = latest_snapshot_for_term(session, term_id, phase=SnapshotPhase.ENROLLMENT)
    if snapshot is None:
        # Snapshot 2 has not been pulled yet: pull it now (audited as a snapshot).
        # The IB port is the only thing consulted live here, so its unknown-term
        # KeyError is the one KeyError read as "no such term"; every other
        # KeyError is an internal fault and is left to surface.
        try:
            snapshot = create_snapshot(
                session, ib, term_id, actor, phase=SnapshotPhase.ENROLLMENT
            )
        except KeyError as exc:
            raise ReoptimisationUnknownTerm(
                f"term {term_id!r} has an approved schedule but its IB term is unavailable"
            ) from exc
    return _inputs_for(
        session,
        term_id,
        base=base,
        snapshot=snapshot,
        sections=base.sections,
        allow_day_changes_for=allow_day_changes_for,
    )


def build_local_inputs(
    session: Session,
    term_id: str,
    sections: Mapping[SectionKey, SectionWriteDTO],
    *,
    allow_day_changes_for: Iterable[str] = (),
) -> ReoptimisationInputs:
    """The kernel input for a schedule the Registrar hand-edits - with no IB pull.

    `sections` is the schedule being edited, which stands in for the approved
    version's section set. Enrolments come from the term's latest
    enrolment-phase snapshot when it has one, else from the snapshot the latest
    approved version pins (else the term's latest snapshot): a hand edit reads
    frozen data only, never live PeopleSoft.
    """
    base = latest_approved_version(session, term_id)
    snapshot = latest_snapshot_for_term(session, term_id, phase=SnapshotPhase.ENROLLMENT)
    if snapshot is None and base is not None and base.snapshot_id is not None:
        snapshot = get_snapshot(session, base.snapshot_id)
    if snapshot is None:
        snapshot = latest_snapshot_for_term(session, term_id)
    if snapshot is None:
        raise SnapshotNotFound(f"term {term_id!r} has no snapshot to build the edit from")
    return _inputs_for(
        session,
        term_id,
        base=base,
        snapshot=snapshot,
        sections=sections,
        allow_day_changes_for=allow_day_changes_for,
    )


# --- the re-optimisation ---------------------------------------------------------


def reoptimise(
    session: Session,
    ib: IBAdapter,
    term_id: str,
    actor: Actor,
    *,
    allow_day_changes_for: Iterable[str] = (),
) -> ReoptimisationResult:
    """Re-optimise `term_id` from its enrolment-phase snapshot; return the proposal.

    `allow_day_changes_for` names the sections the Registrar exempts from the
    no-day-change rule, as kernel section ids (`CHEM-101-002`) or canonical
    section refs (`T1|CHEM-101|002`); a reference the term does not schedule is
    refused (`UnknownDayChangeSection`), never echoed as if it applied. Raises
    `ReoptimisationRequiresApprovedSchedule`, `ReoptimisationRequiresProjection`
    or `ReoptimisationInfeasible` (audited) before any proposal exists.
    """
    inputs = build_reoptimisation_inputs(
        session, ib, term_id, actor, allow_day_changes_for=allow_day_changes_for
    )
    base = inputs.base
    snapshot = inputs.snapshot
    reference = inputs.reference
    exempt = inputs.solve_input.allow_day_changes_for
    config = inputs.constraint_config

    output = solve(inputs.solve_input, config) if config is not None else solve(inputs.solve_input)
    if output.status != "FEASIBLE" or output.assignment is None:
        _audit_infeasible(session, actor, term_id, snapshot, output)
        raise ReoptimisationInfeasible(diagnostic_detail(output))

    resolved = [exception for exception in output.exceptions if exception.resolved]
    unresolved = [exception for exception in output.exceptions if not exception.resolved]
    drift = output.metrics.drift

    proposed = proposed_assignment(term_id, snapshot.id, reference, output.assignment)
    impact = ImpactReport.from_solve(
        output.metrics,
        output.diagnostic,
        section_count=len(proposed.sections),
        resolved_exceptions=resolved,
        unresolved_exceptions=unresolved,
        unmet_demand=inputs.unmet_demand,
    )
    proposal = create_proposal(
        session,
        base,
        proposed,
        impact,
        actor,
        status=(
            ProposalStatus.NEEDS_REGISTRAR_DECISION if unresolved else ProposalStatus.PROPOSED
        ),
    )
    append_audit(
        session,
        actor=actor,
        action="REOPTIMISATION_RUN",
        entity="schedule_proposal",
        entity_id=str(proposal.id),
        before=None,
        after={
            "term_id": term_id,
            "proposal_id": str(proposal.id),
            "status": proposal.status,
            "base_version_id": str(base.id) if base is not None else None,
            "snapshot_id": str(snapshot.id),
            "allow_day_changes_for": list(exempt),
            "constraint_config_version_id": (
                config.version_id if config is not None else None
            ),
            "drift": drift.model_dump(mode="json") if drift is not None else None,
            "drift_reference_unmeasured": dict(reference.unmeasured),
            "enrolments_unattributed": inputs.unattributed_enrolments,
            "resolved_exceptions": len(resolved),
            "unresolved_exceptions": len(unresolved),
        },
    )
    session.commit()
    return ReoptimisationResult(
        proposal_id=proposal.id,
        status=proposal.status,
        drift=drift,
        resolved_exceptions=resolved,
        unresolved_exceptions=unresolved,
    )


# --- building and recording the outcome --------------------------------------------


def proposed_assignment(
    term_id: str,
    snapshot_id: uuid.UUID,
    reference: ReferenceSchedule,
    assignment: dict[str, Placement],
) -> ScheduleAssignment:
    """A solved assignment as the `ScheduleAssignment` (PeopleSoft writes)."""
    sections: dict[SectionKey, SectionWriteDTO] = {}
    for section_id, key in reference.keys.items():
        place = assignment.get(section_id)
        if place is None:
            continue
        sections[key] = SectionWriteDTO(
            key=key,
            capacity=reference.capacities[section_id],
            faculty_id=place.faculty_id,
            room_id=place.room_id,
            meeting_times=[format_meeting_times(place.days, place.start_min, place.end_min)],
        )
    return ScheduleAssignment(term_id=term_id, snapshot_id=snapshot_id, sections=sections)


def diagnostic_detail(output: SolveOutput) -> str:
    """The kernel's diagnosis of an unsolvable term, as one line of its own data."""
    diagnostic = output.diagnostic
    if diagnostic is None:
        return f"the term has no feasible schedule ({output.status})"
    return (
        "no feasible schedule for the enrollment-phase inputs: "
        f"conflicts {list(diagnostic.conflicting_constraints)} "
        f"in courses {list(diagnostic.affected_courses)}; "
        f"minimum relaxations {list(diagnostic.minimum_relaxations)}"
    )


def _audit_infeasible(
    session: Session,
    actor: Actor,
    term_id: str,
    snapshot: Snapshot,
    output: SolveOutput,
) -> None:
    append_audit(
        session,
        actor=actor,
        action="REOPTIMISATION_INFEASIBLE",
        entity="snapshot",
        entity_id=str(snapshot.id),
        before=None,
        after={
            "term_id": term_id,
            "snapshot_id": str(snapshot.id),
            "status": output.status,
            "diagnostic": (
                output.diagnostic.model_dump(mode="json")
                if output.diagnostic is not None
                else None
            ),
        },
    )
    session.commit()

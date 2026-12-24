"""Acceptance replay pipeline: the whole Phase 1 chain on one term dataset.

`run_replay` loads a term dataset through the IB port and runs every service of
the Phase 1 chain on it, in order:

1. **Snapshot 1** (provisional pull) and the setup master data the dataset
   carries published against it.
2. **Projection** of sections per course, pinned to Snapshot 1 and the setup.
3. **Provisional solve** as an async solve job (`submit_solve` + worker), whose
   schedule becomes the provisionally approved schedule version (v1) - the drift
   reference and pinned base the rest of the chain reads.
4. **Snapshot 2** (enrolment-phase pull, after Add/Drop) with the completed
   term's actual enrollments.
5. **Re-optimisation** from Snapshot 2 (the Task 7 pass) and the **options**
   comparison (one re-optimisation pass per weight profile, Task 8).
6. **Approval** of the first feasible profile's option, or - when the dataset
   carries Registrar manual edits - the same hand edit the exception editor
   applies (each captured as a solver gap through the existing gap log).
7. **Fake export** of the approved final schedule through the IB port the
   dataset was loaded with (a fixture-backed adapter: no real PeopleSoft write).

Every solver pass is additionally measured (`solve(..., measurement=True)`:
single worker, fixed seed, no time limit, so the runtime is the time to a proven
optimum) to record `time_to_optimal` and `quality_by_profile` and to derive the
per-institute-scale `budget_recommendation`.

The five acceptance criteria are then evaluated, in order, from those outputs
(`hard_violations`, `demand_matched`, `no_silent_overloads`, `registrar_effort`,
`accepted_without_manual_edits`). A criterion the run has no real data for is
`None` (blocked, never fake-passed): `registrar_effort` needs a manual baseline.
`signoff_ready` is true only for a real dataset (`data_source == "real"`) with a
manual baseline and every criterion passing - a fixture dataset is synthetic and
can never produce a go/no-go.

The dataset is the only input: `ReplayDataset.term` carries the completed term's
IB datasets and the pipeline loads them through an IB adapter built from them;
a dataset without inline term rows reads the platform's `ib` adapter instead.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, String, Text, Uuid
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.config.constraint_config import ConstraintConfig, current_constraint_config
from campus_sat.config.weight_profiles import (
    DEFAULT_PROFILE_IDS,
    allows_overload,
    current_weight_profiles,
    get_weight_profile,
    objective_weights,
)
from campus_sat.db.models import Base, ProjectionVersion, utcnow
from campus_sat.export.reconciliation import summarise_outcomes
from campus_sat.export.service import approve, approve_option, create_proposal, export_schedule
from campus_sat.ib.adapter import IBAdapter
from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    EnrollmentDTO,
    FacultyDTO,
    ProgramDTO,
    RequirementProgressDTO,
    RoomDTO,
    SectionKey,
    SectionRecordDTO,
    SectionWriteDTO,
    StudentDTO,
)
from campus_sat.ib.fake_ib import FakeIB, TermFixture
from campus_sat.projection.engine import create_projection_version, project
from campus_sat.rbac.capabilities import Actor
from campus_sat.replay.report import (
    DATA_SOURCE_REAL,
    CriterionResult,
    EffortComparison,
    GapRecord,
    JobMeasurement,
    ReplayReport,
    derive_budget_recommendation,
    gap_severity,
)
from campus_sat.schedule.exception_editor import (
    SectionEdit,
    SolverGapRecordView,
    apply_exception_edit,
    get_gap_record,
)
from campus_sat.schedule.impact import ImpactReport
from campus_sat.schedule.options import generate_options
from campus_sat.schedule.reexport import (
    build_reoptimisation_inputs,
    format_meeting_times,
    reoptimise,
)
from campus_sat.schedule.versions import (
    ScheduleAssignment,
    ScheduleVersion,
    section_key,
)
from campus_sat.setup.service import publish_setup
from campus_sat.setup.validation import SetupDraft
from campus_sat.snapshots.service import SnapshotPhase, create_snapshot
from campus_sat.solver.job_models import (
    TERMINAL_STATUSES,
    SolveJobStatus,
    SolveRequest,
    SolveJobView,
)
from campus_sat.solver.job_runner import (
    DEFAULT_ENROLLMENT,
    build_solve_input,
    poll_job,
    run_next_job,
    submit_solve,
)
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import Placement, SolveInput, SolveMetrics, SolveOutput

#: The weight-profile id recorded on the provisional solve job row when the
#: dataset names no profile. The provisional solve runs the kernel's configured
#: defaults (the job runner does not apply a profile's weights); the id is only
#: the job's pinned-input record, so it names the built-in balanced profile.
PROVISIONAL_WEIGHT_PROFILE_ID = "balanced"

#: How many worker turns one replay's provisional solve job may take: the
#: worker runs the oldest queued job, so a queued job of someone else's ahead of
#: ours is one turn before ours runs.
_MAX_WORKER_TURNS = 32

#: Export outcomes that mean the section reached PeopleSoft.
_EXPORTED_OUTCOMES: tuple[str, ...] = ("APPLIED", "ALREADY_APPLIED")


class ReplayFailed(ValueError):
    """The replay could not complete the chain (no feasible schedule or option)."""


class ReplayRunStatus(StrEnum):
    """A persisted replay run's state: `RUNNING > COMPLETED | FAILED`."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ReplayRun(Base):
    """One replay run: the uploaded dataset's term, its state and its report.

    The row is workflow state: `status` moves RUNNING -> COMPLETED (with the
    report the replay produced) or FAILED (with why it stopped). The report is
    stored exactly as `run_replay` returned it, so `GET /api/replay/{id}` reads
    the same report the run evaluated.
    """

    __tablename__ = "replay_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    term_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    #: `fixture` (synthetic, never acceptance) or `real`.
    data_source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ReplayRunStatus.RUNNING.value, index=True
    )
    #: The `ReplayReport` as JSON once the run completed.
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: Why the run stopped, when it failed.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# --- the replay's inputs ------------------------------------------------------------


class ManualBaseline(BaseModel):
    """The Registrar's manual baseline for the same term: time spent by hand.

    A replay can only compare effort against something real: `registrar_minutes`
    is how long the Registrar took to build the term's schedule by hand. No
    baseline means `registrar_effort` is blocked (`None`), never assumed.
    """

    model_config = ConfigDict(extra="forbid")

    registrar_minutes: float = Field(gt=0)
    note: str | None = None


class ReplayDataset(BaseModel):
    """The completed term dataset one replay runs on.

    `term` carries the term's IB datasets (a completed term extract: students,
    course offerings, rooms, faculty, enrollments and the sections PeopleSoft
    holds) and the replay loads them through a fixture-backed IB adapter; a
    dataset without `term` reads the platform's `ib` adapter for `term_id`.
    `setup`, `section_capacity` and `instructor_capacity` are the Registrar's
    projection inputs, `profile_ids` the weight profiles to compare and
    `manual_edits` any hand edits the Registrar makes during the replay (each is
    captured as a solver gap). `data_source` marks fixture-only synthetic data:
    only `real` data with a manual baseline can produce a go/no-go.
    """

    model_config = ConfigDict(extra="forbid")

    term_id: str = Field(min_length=1)
    data_source: Literal["fixture", "real"] = "fixture"
    #: Free label for the dataset (a real extract names its source here).
    label: str | None = None
    #: The setup master data the replay publishes (a `SetupDraft` payload).
    setup: dict = Field(default_factory=dict)
    #: Seats per section, per course (`project`'s `section_capacity`).
    section_capacity: dict[str, int] = Field(default_factory=dict)
    #: Qualified-instructor ceilings, per course (`project`'s `instructor_capacity`).
    instructor_capacity: dict[str, int] = Field(default_factory=dict)
    #: The weight profiles the options comparison runs.
    profile_ids: list[str] = Field(default_factory=lambda: list(DEFAULT_PROFILE_IDS))
    #: The Registrar's hand edits applied during the replay (captured as gaps).
    manual_edits: list[SectionEdit] = Field(default_factory=list)
    #: The term's IB datasets; absent = read the platform's `ib` adapter.
    term: dict | None = None

    def adapter(self, platform_ib: IBAdapter) -> IBAdapter:
        """The IB port the replay reads: the dataset's rows, else the platform's."""
        if self.term is None:
            return platform_ib
        return FakeIB(self.to_term_fixture())

    def to_term_fixture(self) -> TermFixture:
        """The dataset's term rows as the fixture the IB port is built over."""
        if self.term is None:
            raise ValueError(f"replay dataset for term {self.term_id!r} carries no term rows")
        payload = self.term
        term_id = str(payload.get("term_id") or "")
        if term_id != self.term_id:
            raise ValueError(
                f"replay dataset term_id {self.term_id!r} does not match its term rows "
                f"({term_id!r})"
            )
        sections: dict[SectionKey, SectionRecordDTO] = {}
        for row in payload.get("sections") or []:
            record = SectionRecordDTO.model_validate(row)
            if record.key.term_id != term_id:
                raise ValueError(
                    f"section {record.key} in the replay dataset is not for term {term_id!r}"
                )
            sections[record.key] = record
        return TermFixture(
            term_id=term_id,
            term_name=str(payload.get("term_name") or ""),
            starts_on=payload.get("starts_on"),
            ends_on=payload.get("ends_on"),
            students=[StudentDTO.model_validate(row) for row in payload.get("students") or []],
            programs=[ProgramDTO.model_validate(row) for row in payload.get("programs") or []],
            course_offerings=[
                CourseOfferingDTO.model_validate(row)
                for row in payload.get("course_offerings") or []
            ],
            rooms=[RoomDTO.model_validate(row) for row in payload.get("rooms") or []],
            enrollments=[
                EnrollmentDTO.model_validate(row) for row in payload.get("enrollments") or []
            ],
            faculty=[FacultyDTO.model_validate(row) for row in payload.get("faculty") or []],
            requirement_progress=[
                RequirementProgressDTO.model_validate(row)
                for row in payload.get("requirement_progress") or []
            ],
            sections=sections,
        )


# --- the replay ---------------------------------------------------------------------


def run_replay(
    session: Session,
    ib: IBAdapter,
    term_dataset: ReplayDataset,
    manual_baseline: ManualBaseline | None,
    actor: Actor,
) -> ReplayReport:
    """Run the whole Phase 1 chain on `term_dataset`; return its acceptance report.

    The recorded chain is projection -> provisional solve -> enrolment snapshot
    -> re-optimisation -> options -> approval -> fake export; every metric is
    recorded and the five criteria are evaluated from those outputs. Raises
    `ReplayFailed` when the term or dataset cannot yield a schedule to approve,
    and the validation errors of the services it runs (an invalid setup, an
    unknown weight profile).
    """
    replay_ib = term_dataset.adapter(ib)
    term_id = term_dataset.term_id
    try:
        replay_ib.fetch_term(term_id)
    except KeyError as exc:
        raise ReplayFailed(
            f"term {term_id!r} is not available through the replay's IB port"
        ) from exc

    config = current_constraint_config(session)
    measurements: list[JobMeasurement] = []

    # 1. Snapshot 1 and the setup master data.
    snapshot1 = create_snapshot(
        session, replay_ib, term_id, actor, phase=SnapshotPhase.PROVISIONAL
    )
    setup = publish_setup(
        session, SetupDraft.from_payload(term_dataset.setup), actor, snapshot1
    )

    # 2. Projection, pinned to Snapshot 1 and the setup.
    projection_result = project(
        snapshot1,
        setup,
        instructor_capacity=dict(term_dataset.instructor_capacity),
        section_capacity=dict(term_dataset.section_capacity),
        config=config,
    )
    projection = create_projection_version(
        session,
        term_id=term_id,
        snapshot=snapshot1,
        setup=setup,
        result=projection_result,
        actor=actor,
    )

    # 3. Provisional solve (the async solve job path) and the provisional
    #    schedule version (v1) the rest of the chain reads as its base.
    provisional_input = build_solve_input(snapshot1, projection, setup, config=config)
    measurements.append(
        _measure(
            "provisional_solve",
            _measured_solve(provisional_input, config),
            len(provisional_input.sections),
        )
    )
    job = _run_provisional_solve(session, projection.id, term_dataset, actor)
    if job.status is not SolveJobStatus.FEASIBLE or job.best_so_far is None:
        raise ReplayFailed(
            f"the provisional solve produced no schedule ({job.status.value}"
            + (f": {job.error}" if job.error else "")
            + ")"
        )
    assignment = _provisional_assignment(term_id, snapshot1.id, projection, job.best_so_far)
    provisional_proposal = create_proposal(
        session,
        None,
        assignment,
        ImpactReport.from_solve(job.metrics, job.diagnostic, section_count=len(assignment.sections)),
        actor,
    )
    approve(session, provisional_proposal.id, actor)

    # 4. Snapshot 2: the enrolment-phase pull of the completed term.
    snapshot2 = create_snapshot(
        session, replay_ib, term_id, actor, phase=SnapshotPhase.ENROLLMENT
    )

    # 5. Re-optimisation (Snapshot 2) and the weight-profile options comparison.
    reoptimise(session, replay_ib, term_id, actor)
    reoptimisation_inputs = build_reoptimisation_inputs(session, replay_ib, term_id, actor)
    measurements.append(
        _measure(
            "reoptimisation",
            _measured_solve(
                reoptimisation_inputs.solve_input, reoptimisation_inputs.constraint_config
            ),
            len(reoptimisation_inputs.solve_input.sections),
        )
    )
    profile_ids = list(dict.fromkeys(term_dataset.profile_ids))
    profiles = current_weight_profiles(session)
    quality_by_profile: dict[str, SolveMetrics] = {}
    for profile_id in profile_ids:
        profile = get_weight_profile(profile_id, profiles)
        profile_input = reoptimisation_inputs.solve_input.model_copy(
            update={
                "weights": objective_weights(profile),
                "allow_overload": allows_overload(profile),
            }
        )
        output = _measured_solve(profile_input, reoptimisation_inputs.constraint_config)
        measurements.append(
            _measure(f"profile:{profile_id}", output, len(profile_input.sections))
        )
        quality_by_profile[profile_id] = output.metrics

    options = generate_options(session, replay_ib, term_id, profile_ids, actor)
    chosen = next(
        (
            options[profile_id]
            for profile_id in profile_ids
            if options[profile_id].status == "FEASIBLE" and options[profile_id].proposal_id
        ),
        None,
    )
    if chosen is None:
        raise ReplayFailed(
            f"no weight profile produced a feasible schedule for term {term_id!r}"
        )

    # 6. Approval: the chosen option's schedule, or the Registrar's hand edit of
    #    it (captured as a solver gap through the exception editor's gap log).
    solver_gaps: list[GapRecord] = []
    if term_dataset.manual_edits:
        edit_result = apply_exception_edit(
            session, chosen.proposal_id, term_dataset.manual_edits, actor
        )
        solver_gaps.append(_gap_record(get_gap_record(session, edit_result.gap_log_id)))
        final_version = approve(session, edit_result.proposal_id, actor)
    else:
        final_version = approve_option(session, chosen.option_id, actor)

    # 7. Fake export: the export gate, re-validated against the pinned snapshot,
    #    writing to the IB port the dataset was loaded through.
    batch = export_schedule(session, replay_ib, final_version.id, actor)
    export_summary = summarise_outcomes(batch.outcomes)

    final_impact = ImpactReport.model_validate(final_version.impact_report or {})
    approved_metrics = quality_by_profile.get(chosen.profile_id)
    effort, effort_criterion = _registrar_effort(measurements, manual_baseline)
    criteria = [
        _hard_violations_criterion(final_version, final_impact, export_summary),
        _demand_matched_criterion(projection, final_version),
        _no_silent_overloads_criterion(final_impact, approved_metrics),
        effort_criterion,
        _accepted_without_manual_edits_criterion(term_dataset.manual_edits, solver_gaps),
    ]
    signoff_ready = (
        term_dataset.data_source == DATA_SOURCE_REAL
        and manual_baseline is not None
        and all(criterion.passed is True for criterion in criteria)
    )
    return ReplayReport(
        term_id=term_id,
        data_source=term_dataset.data_source,
        criteria=criteria,
        time_to_optimal=measurements,
        quality_by_profile=quality_by_profile,
        effort=effort,
        solver_gaps=solver_gaps,
        budget_recommendation=derive_budget_recommendation(measurements),
        signoff_ready=signoff_ready,
    )


# --- the provisional solve, through the async solve job -----------------------------


def _run_provisional_solve(
    session: Session, projection_version_id: uuid.UUID, term_dataset: ReplayDataset, actor: Actor
) -> SolveJobView:
    """Queue the provisional solve job and drive the worker until it finishes."""
    profile_id = (
        term_dataset.profile_ids[0]
        if term_dataset.profile_ids
        else PROVISIONAL_WEIGHT_PROFILE_ID
    )
    job = submit_solve(
        session,
        SolveRequest(
            projection_version_id=projection_version_id,
            weight_profile_id=profile_id,
        ),
        actor,
    )
    view = poll_job(session, job.id)
    for _ in range(_MAX_WORKER_TURNS):
        if view.status in TERMINAL_STATUSES:
            break
        run_next_job(session)
        view = poll_job(session, job.id)
    return view


def _provisional_assignment(
    term_id: str,
    snapshot_id: uuid.UUID,
    projection,
    placements: dict[str, Placement],
) -> ScheduleAssignment:
    """The solved provisional schedule as the assignment an approval freezes.

    The job runner's solve input names a course's sections `"{course}-01"`.."02"
    (`build_solve_input`); the projected sections PeopleSoft writes are
    `001`.. (`projection.engine.projected_sections`), so the placement of
    `"{course}-{index:02d}"` becomes section key `(term, course, f"{index:03d}")`.
    """
    payload = projection.payload or {}
    courses = payload.get("courses") or {}
    capacities = (payload.get("assumptions") or {}).get("section_capacity") or {}
    sections: dict[SectionKey, SectionWriteDTO] = {}
    for course_id, course in courses.items():
        count = int(course.get("sections") or 0)
        capacity = int((capacities.get(course_id) or {}).get("value") or DEFAULT_ENROLLMENT)
        for index in range(1, count + 1):
            job_section_id = f"{course_id}-{index:02d}"
            placement = placements.get(job_section_id)
            if placement is None:
                raise ReplayFailed(
                    f"the provisional solve left section {job_section_id!r} unplaced"
                )
            key = section_key(term_id, course_id, f"{index:03d}")
            sections[key] = SectionWriteDTO(
                key=key,
                capacity=capacity,
                faculty_id=placement.faculty_id,
                room_id=placement.room_id,
                meeting_times=[
                    format_meeting_times(placement.days, placement.start_min, placement.end_min)
                ],
            )
    return ScheduleAssignment(term_id=term_id, snapshot_id=snapshot_id, sections=sections)


# --- measurement runs ---------------------------------------------------------------


def _measured_solve(inp: SolveInput, config: ConstraintConfig | None) -> SolveOutput:
    """One measurement run: the kernel with the measurement settings on."""
    return solve(inp, config, measurement=True)


def _measure(job: str, output: SolveOutput, sections: int) -> JobMeasurement:
    """One measured run's record: its runtime, proven optimality and quality."""
    return JobMeasurement(
        job=job,
        sections=sections,
        runtime_seconds=output.metrics.runtime_seconds,
        proven_optimal=output.metrics.proven_optimal,
        hard_violations=output.metrics.hard_violations,
        soft_penalty=output.metrics.soft_penalty,
    )


# --- the five criteria, in the report's order ---------------------------------------


def _hard_violations_criterion(
    version: ScheduleVersion, impact: ImpactReport, export_summary: dict[str, int]
) -> CriterionResult:
    """`hard_violations`: the approved schedule breaks no hard constraint.

    Read from the approved version's own impact report - the kernel's metrics
    for the schedule the Registrar approved - and disclosed with the fake
    export's reconciliation: a schedule whose sections did not reach PeopleSoft
    is not an accepted schedule.
    """
    exported = sum(export_summary.get(outcome, 0) for outcome in _EXPORTED_OUTCOMES)
    touched = sum(export_summary.values())
    passed = (
        impact.hard_violations == 0
        and not impact.unplaced_sections
        and touched > 0
        and exported == touched
    )
    return CriterionResult(
        name="hard_violations",
        passed=passed,
        evidence=(
            f"{impact.hard_violations} hard violation(s) and "
            f"{len(impact.unplaced_sections)} unplaced section(s) in the approved "
            f"schedule version {version.version} ({len(version.sections)} sections); "
            f"fake export: {exported}/{touched} sections applied, "
            f"outcomes {dict(sorted(export_summary.items()))}"
        ),
    )


def _demand_matched_criterion(
    projection: ProjectionVersion, version: ScheduleVersion
) -> CriterionResult:
    """`demand_matched`: the scheduled sections match the tiered projection's demand.

    Every course the pinned projection budgeted sections for holds exactly that
    many projected sections in the approved schedule, and the projection's
    unmet demand (demand its projected sections cannot seat) is listed.
    """
    courses = (projection.payload or {}).get("courses") or {}
    projected = {
        course_id: int(course.get("sections") or 0)
        for course_id, course in courses.items()
    }
    scheduled: dict[str, int] = {}
    for key in version.sections:
        scheduled[key.course_id] = scheduled.get(key.course_id, 0) + 1
    unmatched = [
        f"{course_id}: {scheduled.get(course_id, 0)} scheduled of {count} projected"
        for course_id, count in sorted(projected.items())
        if scheduled.get(course_id, 0) != count
    ] + [
        f"{course_id}: scheduled but not projected"
        for course_id in sorted(scheduled)
        if course_id not in projected
    ]
    unmet = {
        course_id: {
            str(tier): int(count)
            for tier, count in (course.get("unmet_by_tier") or {}).items()
        }
        for course_id, course in sorted(courses.items())
        if any(int(count) > 0 for count in (course.get("unmet_by_tier") or {}).values())
    }
    matched = ", ".join(
        f"{course_id} {scheduled.get(course_id, 0)}/{count}"
        for course_id, count in sorted(projected.items())
    )
    unmet_evidence = (
        ", ".join(f"{course_id} {tiers}" for course_id, tiers in unmet.items())
        if unmet
        else "none"
    )
    return CriterionResult(
        name="demand_matched",
        passed=not unmatched,
        evidence=(
            f"scheduled sections vs tiered projection: {matched or 'no projected course'}"
            + (f"; unmatched: {'; '.join(unmatched)}" if unmatched else "")
            + f"; unmet demand: {unmet_evidence}"
        ),
    )


def _no_silent_overloads_criterion(
    impact: ImpactReport, measured_metrics: SolveMetrics | None
) -> CriterionResult:
    """`no_silent_overloads`: every contact-hour overload was flagged, not silent.

    The approved version's impact report is what the Registrar approved on, so
    an overload the kernel reported anywhere is only acceptable when it is on
    that report: an overload the measured solve found but the approved report
    does not carry is a silent overload (a failed criterion). No overload at all
    passes.
    """
    flagged = {(overload.faculty_id, overload.excess_hours) for overload in impact.overloads}
    measured = measured_metrics.overloads if measured_metrics is not None else impact.overloads
    silent = [
        overload
        for overload in measured
        if (overload.faculty_id, overload.excess_hours) not in flagged
    ]
    described = ", ".join(
        f"{overload.faculty_id} +{overload.excess_hours:g}h" for overload in measured
    )
    return CriterionResult(
        name="no_silent_overloads",
        passed=not silent,
        evidence=(
            "no contact-hour overload in the approved schedule"
            if not measured
            else (
                f"{len(measured)} overload(s) flagged on the approved impact report: {described}"
                + (
                    "; silent (unflagged): "
                    + ", ".join(f"{o.faculty_id} +{o.excess_hours:g}h" for o in silent)
                    if silent
                    else ""
                )
            )
        ),
    )


def _registrar_effort(
    measurements: list[JobMeasurement], manual_baseline: ManualBaseline | None
) -> tuple[EffortComparison | None, CriterionResult]:
    """`registrar_effort`: the replay's measured effort against a manual baseline.

    Blocked (`None`) when no manual baseline was provided: the Registrar's
    manual effort is the one figure no replay produces, so without a baseline
    the criterion stays blocked rather than being fake-passed. With one, the
    replay's measured solver runtime is compared to the Registrar's manual
    minutes.
    """
    if manual_baseline is None:
        return None, CriterionResult(
            name="registrar_effort",
            passed=None,
            evidence=(
                "blocked: no manual baseline was provided, so registrar effort cannot be "
                "compared (a blocked criterion is never reported as a pass)"
            ),
        )
    replay_seconds = sum(measurement.runtime_seconds for measurement in measurements)
    replay_minutes = replay_seconds / 60.0
    baseline = manual_baseline.registrar_minutes
    saved = baseline - replay_minutes
    effort = EffortComparison(
        baseline_minutes=baseline,
        replay_seconds=round(replay_seconds, 6),
        replay_minutes=round(replay_minutes, 6),
        saved_minutes=round(saved, 6),
        saved_fraction=round(saved / baseline, 6),
    )
    note = f" ({manual_baseline.note})" if manual_baseline.note else ""
    return effort, CriterionResult(
        name="registrar_effort",
        passed=saved > 0,
        evidence=(
            f"manual baseline {baseline:g} min vs replay {replay_minutes:.3f} min of measured "
            f"solver time across {len(measurements)} runs: saved {saved:.3f} min "
            f"({effort.saved_fraction:.0%}){note}"
        ),
    )


def _accepted_without_manual_edits_criterion(
    manual_edits: list[SectionEdit], solver_gaps: list[GapRecord]
) -> CriterionResult:
    """`accepted_without_manual_edits`: the schedule was accepted as the solver made it.

    Passes only when no manual edit was needed. Every manual edit the replay
    applied is captured as a solver gap (scenario + severity), so a hand edit is
    never silent.
    """
    if not manual_edits and not solver_gaps:
        return CriterionResult(
            name="accepted_without_manual_edits",
            passed=True,
            evidence="no manual edits: the schedule was accepted as the solver produced it",
        )
    gaps = ", ".join(
        f"{gap.severity} gap on {gap.scenario.get('term_id')!r} "
        f"({len(gap.human_action.get('edits') or [])} edit(s))"
        for gap in solver_gaps
    )
    return CriterionResult(
        name="accepted_without_manual_edits",
        passed=False,
        evidence=(
            f"{len(manual_edits)} manual edit(s) during the replay, captured as "
            f"{len(solver_gaps)} solver gap(s): {gaps or 'no gap recorded'}"
        ),
    )


def _gap_record(view: SolverGapRecordView) -> GapRecord:
    """One persisted solver-gap record as the replay report carries it."""
    return GapRecord(
        scenario=dict(view.scenario or {}),
        severity=gap_severity(view.solver or {}),
        human_action=dict(view.human_action or {}),
        gap_log_id=view.gap_log_id,
    )

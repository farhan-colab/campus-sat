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
per-institute-scale `budget_recommendation` (whose `budget_driver` names the run
that set each scale). One throwaway warm-up solve runs first: CP-SAT's first
call in a process absorbs one-time solver initialisation, and that would
otherwise be charged to the first measurement and make the budget recommendation
not reproducible.

The five acceptance criteria are then evaluated, in order, from those outputs
(`hard_violations`, `demand_matched`, `no_silent_overloads`, `registrar_effort`,
`accepted_without_manual_edits`). A criterion the run has no real data for is
`None` (blocked, never fake-passed): `registrar_effort` needs a manual baseline.
`no_silent_overloads` is measured on the schedule actually being approved: the
approved placement is re-solved pinned through the exception editor's local
re-solve (the hand-edited schedule or the solver's option, whichever the
Registrar approved) and every overload it carries must be flagged on the
approved version's impact report.

`signoff_ready` is true only for a dataset this pipeline *verifies* as real and
whose criteria (with a manual baseline) all pass. `data_source` is a claim, not
a proof: a real dataset must carry a provenance attestation naming its own
content digest, and its content must not be the synthetic fixture's
(`SYNTHETIC_FIXTURE_SHA256`). Anything else is treated as synthetic: a relabelled
fixture payload can never produce a go/no-go, and `signoff_blocked` says why.

The dataset is the only input: `ReplayDataset.term` carries the completed term's
IB datasets and the pipeline loads them through an IB adapter built from them;
a dataset without inline term rows reads the platform's `ib` adapter instead.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import JSON, DateTime, String, Text, Uuid
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.config.constraint_config import ConstraintConfig, current_constraint_config
from campus_sat.config.weight_profiles import (
    DEFAULT_PROFILE_IDS,
    current_weight_profiles,
    get_weight_profile,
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
from campus_sat.projection.engine import (
    create_projection_version,
    project,
    projected_sections,
)
from campus_sat.rbac.capabilities import Actor
from campus_sat.replay.report import (
    CRITERIA_NAMES,
    DATA_SOURCE_FIXTURE,
    DATA_SOURCE_REAL,
    CriterionResult,
    EffortComparison,
    GapRecord,
    JobMeasurement,
    ProvenanceRecord,
    ReplayReport,
    budget_drivers,
    derive_budget_recommendation,
    gap_severity,
)
from campus_sat.schedule.exception_editor import (
    SectionEdit,
    SolverGapRecordView,
    apply_exception_edit,
    get_gap_record,
    local_re_solve,
)
from campus_sat.schedule.impact import ImpactReport
from campus_sat.schedule.options import apply_profile, generate_options
from campus_sat.schedule.reexport import (
    ReoptimisationInfeasible,
    build_local_inputs,
    build_reoptimisation_inputs,
    format_meeting_times,
    reference_schedule,
    reoptimise,
)
from campus_sat.schedule.versions import (
    ScheduleAssignment,
    ScheduleVersion,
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
    build_solve_input,
    poll_job,
    projected_section_capacity,
    run_next_job,
    section_ids,
    submit_solve,
)
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import (
    Overload,
    Placement,
    SolveInput,
    SolveMetrics,
    SolveOutput,
)
from campus_sat.timeutil import iso_utc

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

#: sha256 hex digest of the synthetic fixture dataset's canonical content
#: (`tests/fixtures/replay_term`'s default payload, see `dataset_sha256`).
#: Pinned by `tests/workflow/test_replay_pipeline.py`: a dataset whose content
#: hashes to this is the synthetic fixture whatever its uploader declares, and
#: can never sign a term off.
SYNTHETIC_FIXTURE_SHA256 = "ba550f66f34bd735d54f9b86ddf539b518a206f2f2711333cafabae83d7476c2"


class ReplayFailed(ValueError):
    """The replay could not complete the chain (no feasible schedule or option)."""


class ReplayInputInvalid(ValueError):
    """The uploaded dataset cannot feed the chain (missing term rows, wrong term)."""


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
    #: What the replay verified the dataset to be (`data_source_verdict`):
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


class DatasetProvenance(BaseModel):
    """Attestation that a replay dataset came from a real term extract.

    A real extract's uploader stamps where and when the extract was taken and
    the sha256 of the dataset's own content (`dataset_sha256`). The fixture
    builder never stamps one, and an attestation naming the synthetic fixture's
    content is refused: `real` is a claim this workflow verifies against the
    dataset, not a string it trusts.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The source system (or extract name) the term rows were pulled from.
    source: str = Field(min_length=1)
    #: When the extract was taken (a timezone-aware timestamp).
    extracted_at: datetime
    #: Who (or what) took the extract.
    extracted_by: str = Field(min_length=1)
    #: The sha256 of the dataset's canonical content (`dataset_sha256`).
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("extracted_at")
    @classmethod
    def _extracted_at_has_a_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("extracted_at must be timezone-aware")
        return value


class ReplayDataset(BaseModel):
    """The completed term dataset one replay runs on.

    `term` carries the term's IB datasets (a completed term extract: students,
    course offerings, rooms, faculty, enrollments and the sections PeopleSoft
    holds) and the replay loads them through a fixture-backed IB adapter; a
    dataset without `term` reads the platform's `ib` adapter for `term_id`.
    `setup`, `section_capacity` and `instructor_capacity` are the Registrar's
    projection inputs, `profile_ids` the weight profiles to compare and
    `manual_edits` any hand edits the Registrar makes during the replay (each is
    captured as a solver gap). `data_source` is what the uploader declares and
    `provenance` the extract's attestation; the replay decides what the dataset
    actually is (`data_source_verdict`), and only a verified real dataset with a
    manual baseline can produce a go/no-go.
    """

    model_config = ConfigDict(extra="forbid")

    term_id: str = Field(min_length=1)
    data_source: Literal["fixture", "real"] = "fixture"
    #: Free label for the dataset (a real extract names its source here).
    label: str | None = None
    #: The extract attestation a real dataset must carry.
    provenance: DatasetProvenance | None = None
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
            raise ReplayInputInvalid(
                f"replay dataset for term {self.term_id!r} carries no term rows"
            )
        payload = self.term
        term_id = str(payload.get("term_id") or "")
        if term_id != self.term_id:
            raise ReplayInputInvalid(
                f"replay dataset term_id {self.term_id!r} does not match its term rows "
                f"({term_id!r})"
            )
        sections: dict[SectionKey, SectionRecordDTO] = {}
        for row in payload.get("sections") or []:
            record = SectionRecordDTO.model_validate(row)
            if record.key.term_id != term_id:
                raise ReplayInputInvalid(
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


# --- what the dataset is, verified rather than declared ------------------------------


def dataset_sha256(dataset: ReplayDataset) -> str:
    """The sha256 of a dataset's canonical content - its data, not its declarations.

    Everything the replay reads is hashed: the term's IB rows, the setup master
    data, the projection assumptions and the weight profiles. Nothing the
    uploader merely declares (`data_source`, `label`, `provenance`,
    `manual_edits`) feeds the digest, so relabelling the synthetic fixture
    cannot change its digest.
    """
    content = {
        "term_id": dataset.term_id,
        "term": dataset.term,
        "setup": dataset.setup,
        "section_capacity": dataset.section_capacity,
        "instructor_capacity": dataset.instructor_capacity,
        "profile_ids": dataset.profile_ids,
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def data_source_verdict(
    dataset: ReplayDataset, digest: str | None = None
) -> tuple[str, str | None]:
    """What `dataset` verifiably is (`real` or `fixture`) and why it is not real.

    `real` is effective only when the dataset (a) declares `real`, (b) carries a
    provenance attestation naming the dataset's own content digest, and (c) is
    not the synthetic fixture, whose content digest is pinned in
    `SYNTHETIC_FIXTURE_SHA256`. Anything else is synthetic: a relabelled fixture
    payload - with or without an attestation over its content - cannot sign a
    term off. Returns the effective source and the reason it is not real (`None`
    for a verified real dataset).

    `digest` is the dataset's `dataset_sha256` when the caller has already read
    it: the verdict is decided from that one digest, never a second hash of the
    same content.
    """
    digest = digest if digest is not None else dataset_sha256(dataset)
    if dataset.data_source != DATA_SOURCE_REAL:
        return DATA_SOURCE_FIXTURE, (
            f"dataset is declared {dataset.data_source!r}: synthetic fixture data is "
            "never acceptance data"
        )
    if digest == SYNTHETIC_FIXTURE_SHA256:
        return DATA_SOURCE_FIXTURE, (
            f"dataset content is the synthetic fixture (sha256 {digest}): relabelling "
            "it 'real' does not make it acceptance data"
        )
    if dataset.provenance is None:
        return DATA_SOURCE_FIXTURE, (
            "no provenance attestation: a 'real' dataset needs the extract's provenance "
            "naming its own content digest"
        )
    if dataset.provenance.content_sha256 != digest:
        return DATA_SOURCE_FIXTURE, (
            f"provenance content_sha256 does not match the dataset content (sha256 {digest})"
        )
    return DATA_SOURCE_REAL, None


def evaluate_dataset_source(dataset: ReplayDataset) -> tuple[str, str, str | None]:
    """`(digest, effective source, why not real)` - the dataset hashed once.

    The API needs the verified source for the run row before `run_replay` starts,
    and the pipeline needs the same digest and verdict for the report. Reading
    them here and passing them in (`run_replay(..., dataset_source=...)`) keeps a
    single hash of the uploaded content per replay.
    """
    digest = dataset_sha256(dataset)
    source, blocker = data_source_verdict(dataset, digest)
    return digest, source, blocker


# --- the replay ---------------------------------------------------------------------


def run_replay(
    session: Session,
    ib: IBAdapter,
    term_dataset: ReplayDataset,
    manual_baseline: ManualBaseline | None,
    actor: Actor,
    *,
    dataset_source: tuple[str, str, str | None] | None = None,
) -> ReplayReport:
    """Run the whole Phase 1 chain on `term_dataset`; return its acceptance report.

    The recorded chain is projection -> provisional solve -> enrolment snapshot
    -> re-optimisation -> options -> approval -> fake export; every metric is
    recorded and the five criteria are evaluated from those outputs. Raises
    `ReplayFailed` when the term or dataset cannot yield a schedule to approve,
    and the validation errors of the services it runs (an invalid setup, an
    unknown weight profile).

    `dataset_source` is `evaluate_dataset_source(term_dataset)` when the caller
    has already hashed the dataset and read its verdict (the API records the
    verified source on the run row before the chain starts): the content is
    hashed once per replay, not twice.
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
    if dataset_source is None:
        dataset_source = evaluate_dataset_source(term_dataset)
    dataset_digest, effective_source, source_blocker = dataset_source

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
    # A throwaway warm-up solve first: CP-SAT's first call in a process absorbs
    # one-time solver initialisation, and that one-off would otherwise be
    # charged to the first measurement (a ~100x outlier for a small term) and
    # make the budget recommendation non-reproducible.
    warmup = _measured_solve(provisional_input, config)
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
    try:
        reoptimise(session, replay_ib, term_id, actor)
    except ReoptimisationInfeasible as exc:
        # The term has no feasible schedule after Add/Drop: the replay cannot
        # complete the chain, which is a ReplayFailed, not an uploaded-input
        # validation error.
        raise ReplayFailed(
            f"the term has no feasible schedule after Add/Drop: {exc}"
        ) from exc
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
        # The same profile input the options comparison solves (`apply_profile`).
        profile_input = apply_profile(profile, reoptimisation_inputs.solve_input)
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
    approved_overloads = _approved_overloads(session, final_version, config)
    effort, effort_criterion = _registrar_effort(measurements, manual_baseline)
    criteria = _ordered_criteria(
        [
            _hard_violations_criterion(final_version, final_impact, export_summary),
            _demand_matched_criterion(projection, final_version),
            _no_silent_overloads_criterion(final_impact, approved_overloads),
            effort_criterion,
            _accepted_without_manual_edits_criterion(term_dataset.manual_edits, solver_gaps),
        ]
    )
    signoff_blocked = _signoff_blocked_reason(
        effective_source, source_blocker, manual_baseline, criteria
    )
    return ReplayReport(
        term_id=term_id,
        data_source=effective_source,
        declared_data_source=term_dataset.data_source,
        label=term_dataset.label,
        dataset_sha256=dataset_digest,
        provenance=_provenance_record(term_dataset),
        criteria=criteria,
        time_to_optimal=measurements,
        quality_by_profile=quality_by_profile,
        effort=effort,
        solver_gaps=solver_gaps,
        budget_recommendation=derive_budget_recommendation(measurements),
        budget_driver=budget_drivers(measurements),
        warmup_seconds=round(warmup.metrics.runtime_seconds, 6),
        signoff_ready=(effective_source == DATA_SOURCE_REAL and signoff_blocked is None),
        signoff_blocked=signoff_blocked,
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
    (`job_runner.section_ids`); the projected sections PeopleSoft writes are
    `001`.. (`projection.engine.projected_sections`), and the seats each section
    holds are the projection's capacity assumption (`job_runner.
    projected_section_capacity`). Both sides read those helpers, so the replay
    cannot describe a section identity the solve job does not use.
    """
    payload = projection.payload or {}
    courses = payload.get("courses") or {}
    sections: dict[SectionKey, SectionWriteDTO] = {}
    for course_id, course in courses.items():
        count = int(course.get("sections") or 0)
        capacity = projected_section_capacity(payload, course_id)
        for job_section_id, key in zip(
            section_ids(course_id, count),
            projected_sections(term_id, course_id, count),
            strict=True,
        ):
            placement = placements.get(job_section_id)
            if placement is None:
                raise ReplayFailed(
                    f"the provisional solve left section {job_section_id!r} unplaced"
                )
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


# --- what the dataset is, as the report discloses it ---------------------------------


def _provenance_record(dataset: ReplayDataset) -> ProvenanceRecord | None:
    """The provenance attestation the dataset carried, in the report's shape."""
    if dataset.provenance is None:
        return None
    return ProvenanceRecord(
        source=dataset.provenance.source,
        extracted_at=iso_utc(dataset.provenance.extracted_at),
        extracted_by=dataset.provenance.extracted_by,
        content_sha256=dataset.provenance.content_sha256,
    )


def _signoff_blocked_reason(
    effective_source: str,
    source_blocker: str | None,
    manual_baseline: ManualBaseline | None,
    criteria: list[CriterionResult],
) -> str | None:
    """Why a run cannot produce a go/no-go (`None` when it can).

    Every reason is a real gap: the dataset is not verified real, the manual
    baseline is missing (so registrar effort is blocked), or a criterion
    failed or stayed blocked.
    """
    reasons: list[str] = []
    if source_blocker is not None:
        reasons.append(source_blocker)
    if manual_baseline is None:
        reasons.append("registrar_effort is blocked: no manual baseline was supplied")
    failed = [criterion.name for criterion in criteria if criterion.passed is False]
    if failed:
        reasons.append("criteria failed: " + ", ".join(failed))
    blocked = [
        criterion.name
        for criterion in criteria
        if criterion.passed is None and criterion.name != "registrar_effort"
    ]
    if blocked:
        reasons.append("criteria blocked: " + ", ".join(blocked))
    if not reasons and effective_source != DATA_SOURCE_REAL:  # pragma: no cover - consistent
        reasons.append(f"dataset is {effective_source!r}, not a verified real extract")
    return "; ".join(reasons) or None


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


def _approved_overloads(
    session: Session, version: ScheduleVersion, config: ConstraintConfig | None
) -> list[Overload]:
    """The contact-hour overloads the kernel finds on the approved schedule itself.

    The approved version's placements are re-solved with every placement pinned
    through the exception editor's local re-solve: the same mechanism that
    measures a Registrar hand edit. Whichever schedule the Registrar approved -
    the solver's option or the hand-edited version - the overloads this returns
    are the overloads that schedule actually carries.
    """
    inputs = build_local_inputs(session, version.term_id, version.sections)
    placements = reference_schedule(version.sections).placements
    output, _ = local_re_solve(inputs, placements, config)
    return list(output.metrics.overloads)


# --- the five criteria, in the report's order ---------------------------------------


def _ordered_criteria(results: list[CriterionResult]) -> list[CriterionResult]:
    """The criteria in the report's canonical order (`CRITERIA_NAMES`).

    The criteria list is built from the evaluators' results by name, so the one
    order the report can ever carry is `CRITERIA_NAMES`: a criterion missing from
    the run, or one the names do not know, is a pipeline defect and raises
    rather than being reported in an order the acceptance contract does not name.
    """
    by_name = {result.name: result for result in results}
    missing = [name for name in CRITERIA_NAMES if name not in by_name]
    unexpected = sorted(set(by_name) - set(CRITERIA_NAMES))
    if missing or unexpected:
        raise RuntimeError(
            "replay criteria do not match CRITERIA_NAMES: "
            f"missing {missing}, unexpected {unexpected}"
        )
    return [by_name[name] for name in CRITERIA_NAMES]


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
    impact: ImpactReport, approved_overloads: list[Overload]
) -> CriterionResult:
    """`no_silent_overloads`: every contact-hour overload was flagged, not silent.

    Measured on the schedule actually approved: `approved_overloads` are the
    overloads the kernel finds when the approved version's own placement is
    re-solved pinned (`_approved_overloads`) - the solver's option or the
    Registrar's hand-edited schedule, whichever was approved. The approved
    version's impact report is what the Registrar approved on, so every overload
    the approved schedule carries must be on it: one the report does not flag is
    a silent overload (a failed criterion). No overload at all passes.
    """
    flagged = {(overload.faculty_id, overload.excess_hours) for overload in impact.overloads}
    measured = {(overload.faculty_id, overload.excess_hours) for overload in approved_overloads}
    silent = [
        overload
        for overload in approved_overloads
        if (overload.faculty_id, overload.excess_hours) not in flagged
    ]
    undisclosed_on_schedule = [
        overload
        for overload in impact.overloads
        if (overload.faculty_id, overload.excess_hours) not in measured
    ]
    described = ", ".join(
        f"{overload.faculty_id} +{overload.excess_hours:g}h" for overload in approved_overloads
    )
    flagged_text = ", ".join(
        f"{overload.faculty_id} +{overload.excess_hours:g}h" for overload in impact.overloads
    )
    if not approved_overloads:
        evidence = "no contact-hour overload in the approved schedule (pinned re-solve)"
    else:
        evidence = (
            f"{len(approved_overloads)} overload(s) in the approved schedule "
            f"(pinned re-solve of the approved placement): {described}; "
            f"flagged on the approved impact report: {flagged_text or 'none'}"
        )
    if silent:
        evidence += (
            "; silent (unflagged): "
            + ", ".join(f"{o.faculty_id} +{o.excess_hours:g}h" for o in silent)
        )
    if undisclosed_on_schedule:
        evidence += (
            "; approved report also flags overload(s) the approved schedule does not carry: "
            + ", ".join(
                f"{o.faculty_id} +{o.excess_hours:g}h" for o in undisclosed_on_schedule
            )
        )
    return CriterionResult(name="no_silent_overloads", passed=not silent, evidence=evidence)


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

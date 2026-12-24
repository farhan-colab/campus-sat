"""The async solve job runner: submit, claim and run one job, poll, cancel.

No HTTP request ever runs the solver: `submit_solve` only writes a `QUEUED` row
pinned to the versions it may read, and a worker calls `run_next_job`, which
claims the oldest `QUEUED` job and runs the pure kernel on it.

Cancellation: `cancel_job` flips `cancel_requested`. A `QUEUED` job becomes
`CANCELLED` at once; a `RUNNING` job is finalised as `CANCELLED` by the runner
instead of storing the result. The kernel is one blocking `solve()` call with
no best-so-far callback, so the runner re-reads the flag before building the
input and again after `solve()` returns; a cancelled run discards its output.

Mapping from the pinned inputs to `SolveInput` (`build_solve_input`):

- **Sections** come from the pinned projection's per-course `sections` count,
  in payload order: `course_id` with `sections = N` yields the section ids
  `f"{course_id}-01"` ... `f"{course_id}-{N:02d}"` (courses with 0 sections
  yield none). Each section asks for `DEFAULT_MEETINGS_PER_WEEK` meetings of
  `DEFAULT_SESSION_MINUTES` and an `expected_enrollment` equal to the
  projection's per-course section capacity assumption (`assumptions.
  section_capacity[course_id].value`), so a section is placed in a room sized
  for the seats the projection budgeted for it.
- **Rooms** come from the pinned snapshot's `rooms` dataset (never live IB,
  never a later snapshot).
- **Faculty** rules come from the pinned setup version's `faculty` payload: the
  Registrar publishes each member's `courses` (qualifications),
  `contact_hour_limit`, `preferred_days` and `unavailable` blackouts, and a
  schedule must follow them. Members the setup names come first, in the setup
  payload's order; the snapshot's IB `faculty` dataset (`FacultyDTO`) then adds
  the members the setup does not name, in IB roster order, so a faculty member
  the Registrar never listed is not silently dropped from the input. A
  duplicate faculty id uses the first setup entry (the same dedupe the
  projection's qualified-faculty count uses). IB publishes no faculty
  availability or day preferences: those are the Registrar's setup data alone.
- **Term grid** comes from the pinned constraint configuration's `term_dates`
  constraint (`days`, `slots_per_day_minutes`, `holidays`), or the documented
  Phase 1 default (Monday-Friday, four 2-hour slots, no holidays) when the job
  pinned no configuration (`constraint_config_version_id` is None).
- **Constraint configuration**: when the job pins
  `constraint_config_version_id` the runner loads that published version and
  hands it to `solve(input, config)`; a job with no pinned configuration solves
  with the frozen default taxonomy (the kernel's Phase 1 defaults).
- **Links, overrides**: empty for this task; the kernel accepts them and
  `SolveInput` carries the fields, but nothing in the pinned inputs feeds them.

The mapping is deterministic: same pinned inputs, same `SolveInput`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import (
    ConstraintConfig,
    ConstraintConfigNotFound,
    current_constraint_config_version_id,
    get_constraint_config,
    term_grid_parameters,
)
from campus_sat.db.models import ProjectionVersion, SetupVersion, Snapshot, utcnow
from campus_sat.ib.contracts import FacultyDTO, RoomDTO
from campus_sat.projection.engine import get_projection_version
from campus_sat.rbac.capabilities import Actor
from campus_sat.setup.service import get_setup_version
from campus_sat.setup.validation import FacultySetup
from campus_sat.snapshots.service import get_snapshot
from campus_sat.solver.job_models import (
    TERMINAL_STATUSES,
    SolveJob,
    SolveJobStatus,
    SolveJobView,
    SolveRequest,
    to_view,
)
from campus_sat.solver.kernel import solve
from campus_sat.solver.models import (
    Faculty,
    Room,
    SectionRequirement,
    SolveInput,
    SolveOutput,
    TermGrid,
    Unavailability,
)

#: One weekly meeting of one hour per projected section.
DEFAULT_MEETINGS_PER_WEEK = 1
DEFAULT_SESSION_MINUTES = 60
#: Seats per section when the projection's assumptions name no capacity.
DEFAULT_ENROLLMENT = 30

#: The ledger actor attributed to work the worker performs (no human is present).
WORKER_ACTOR = Actor(actor_id="solve-worker", display_name="Solve worker")


class SolveJobNotFound(LookupError):
    """No solve job with that id."""


class SolveJobNotCancellable(ValueError):
    """The job already reached a terminal state that is not CANCELLED."""


# --- submit / poll / cancel -----------------------------------------------------


def submit_solve(session: Session, request: SolveRequest, actor: Actor) -> SolveJob:
    """Queue a solve job pinned to the projection's snapshot, setup and versions.

    The snapshot and setup version are the ones the projection pinned, so a
    solve always reads exactly the master data and projection it names. The
    constraint configuration pinned is the request's version when it names one
    (validated to exist; a non-UUID id never reaches here - the request model
    refuses it as 422), else the current published version, else None (the
    frozen default taxonomy). Raises `ProjectionVersionNotFound`,
    `SnapshotNotFound`, `SetupVersionNotFound` or `ConstraintConfigNotFound`
    when a pinned row is missing.
    """
    projection = get_projection_version(session, request.projection_version_id)
    snapshot = get_snapshot(session, projection.snapshot_id)
    setup = get_setup_version(session, projection.setup_version_id)

    config_version_id = (
        str(request.constraint_config_version_id)
        if request.constraint_config_version_id is not None
        else None
    )
    if config_version_id is None:
        config_version_id = current_constraint_config_version_id(session)
    else:
        # A named version must be a real published configuration.
        get_constraint_config(session, config_version_id)

    job = SolveJob(
        id=uuid.uuid4(),
        status=SolveJobStatus.QUEUED.value,
        term_id=projection.term_id,
        snapshot_id=snapshot.id,
        setup_version_id=setup.id,
        projection_version_id=projection.id,
        constraint_config_version_id=config_version_id,
        weight_profile_id=request.weight_profile_id,
        cancel_requested=False,
        created_by=actor.actor_id,
    )
    session.add(job)
    session.flush()

    append_audit(
        session,
        actor=actor,
        action="SOLVE_SUBMITTED",
        entity="solve_job",
        entity_id=str(job.id),
        before=None,
        after={"term_id": job.term_id, "pinned": _pinned_dict(job)},
    )
    session.commit()
    return job


def poll_job(session: Session, job_id: uuid.UUID) -> SolveJobView:
    """The job's current state, pins and whatever result exists so far."""
    job = session.get(SolveJob, job_id)
    if job is None:
        raise SolveJobNotFound(str(job_id))
    return to_view(job)


def cancel_job(session: Session, job_id: uuid.UUID, actor: Actor) -> None:
    """Request cancellation: a QUEUED job becomes CANCELLED, a RUNNING one is flagged.

    Cancelling an already CANCELLED job is a no-op. A job that already holds a
    result (FEASIBLE, INFEASIBLE, FAILED) cannot be cancelled and raises
    `SolveJobNotCancellable`.
    """
    job = session.get(SolveJob, job_id)
    if job is None:
        raise SolveJobNotFound(str(job_id))
    status = SolveJobStatus(job.status)
    if status is SolveJobStatus.CANCELLED:
        return
    if status in TERMINAL_STATUSES:
        raise SolveJobNotCancellable(f"solve job {job_id} already finished as {job.status}")

    before = {"status": job.status, "cancel_requested": job.cancel_requested}
    job.cancel_requested = True
    action = "SOLVE_CANCEL_REQUESTED"
    if status is SolveJobStatus.QUEUED:
        # Never claimed by the worker, so cancellation is final immediately.
        job.status = SolveJobStatus.CANCELLED.value
        job.finished_at = utcnow()
        action = "SOLVE_CANCELLED"

    append_audit(
        session,
        actor=actor,
        action=action,
        entity="solve_job",
        entity_id=str(job.id),
        before=before,
        after={"status": job.status, "cancel_requested": True},
    )
    session.commit()


# --- the worker -----------------------------------------------------------------


def run_next_job(session: Session) -> None:
    """Claim the oldest QUEUED job, run the kernel on its pinned inputs, store the outcome.

    Claiming is an optimistic lock: the row is only taken when it is still
    QUEUED, so two workers never run the same job. The claim is committed
    before the solve, so a poller sees RUNNING and a cancellation can flip the
    flag while CP-SAT is working. An exception raised while reading the pinned
    inputs or running the kernel is recorded as FAILED on the job instead of
    propagating; returns without doing anything when no job is queued. Errors
    outside that scope (claiming a job, or recording its outcome when the row
    is gone) are not swallowed and raise.
    """
    job = _claim_next_job(session)
    if job is None:
        return

    try:
        if job.cancel_requested:
            _finish_cancelled(session, job, runtime_seconds=None)
            return
        snapshot, projection, setup = _pinned_inputs(session, job)
        config = _pinned_config(session, job)
        solve_input = build_solve_input(snapshot, projection, setup, config=config)
        # A job that pinned no configuration calls the kernel's plain seam, so a
        # worker test's one-argument kernel double keeps working.
        output = solve(solve_input, config) if config is not None else solve(solve_input)

        # Re-read the flag: a cancellation may have arrived while solving.
        session.refresh(job)
        if job.cancel_requested or output.status == "CANCELLED":
            _finish_cancelled(session, job, runtime_seconds=output.metrics.runtime_seconds)
            return
        _store_output(session, job, output)
    except Exception as exc:  # a broken run is recorded, never left RUNNING
        _finish_failed(session, job, exc)


def _claim_next_job(session: Session) -> SolveJob | None:
    """The oldest QUEUED job, moved to RUNNING under an optimistic lock."""
    while True:
        candidate = session.scalar(
            select(SolveJob)
            .where(SolveJob.status == SolveJobStatus.QUEUED.value)
            .order_by(SolveJob.created_at, SolveJob.id)
            .limit(1)
        )
        if candidate is None:
            return None
        claimed = session.execute(
            update(SolveJob)
            .where(
                SolveJob.id == candidate.id,
                SolveJob.status == SolveJobStatus.QUEUED.value,
            )
            .values(status=SolveJobStatus.RUNNING.value, started_at=utcnow())
        )
        session.commit()
        if claimed.rowcount == 1:
            session.refresh(candidate)
            return candidate
        # Another worker claimed it between the read and the update: try again.


def _pinned_inputs(
    session: Session, job: SolveJob
) -> tuple[Snapshot, ProjectionVersion, SetupVersion]:
    """The pinned snapshot, projection and setup version the job may read.

    All three are pinned and all three are read: the projection fixes which
    sections exist, the setup version carries the Registrar's faculty rules
    (qualifications, availability, preferences and contact-hour limits) and the
    snapshot carries the rooms and the IB faculty roster. A pinned row that is
    gone cannot run and fails loudly here rather than solving against other data.
    """
    snapshot = get_snapshot(session, job.snapshot_id)
    setup = get_setup_version(session, job.setup_version_id)
    projection = get_projection_version(session, job.projection_version_id)
    return snapshot, projection, setup


def _pinned_config(session: Session, job: SolveJob) -> ConstraintConfig | None:
    """The constraint configuration version the job pinned, or None (defaults).

    A pinned id that is no longer a published version fails loudly, as a missing
    pinned snapshot does, rather than solving against another configuration.
    """
    if job.constraint_config_version_id is None:
        return None
    return get_constraint_config(session, job.constraint_config_version_id)


# --- mapping pinned rows to the kernel's input ----------------------------------


def _faculty(payloads: dict, setup: SetupVersion) -> list[Faculty]:
    """The faculty input: the Registrar's published setup rules over IB's roster.

    The pinned setup version owns each member's qualification list, contact-hour
    limit, preferred teaching days and declared unavailability: they are
    Registrar-edited master data, not IB's. The snapshot's `FacultyDTO` rows
    supply only the members the setup does not name (with IB's qualification and
    limit), so nobody IB knows is silently dropped. A duplicate faculty id uses
    the first entry, the same dedupe `projection.engine.qualified_faculty_counts`
    applies when it counts qualified instructors.
    """
    members: list[Faculty] = []
    seen: set[str] = set()
    for row in (setup.payload or {}).get("faculty") or []:
        entry = FacultySetup.model_validate(row)
        if entry.id in seen:
            continue
        seen.add(entry.id)
        members.append(
            Faculty(
                faculty_id=entry.id,
                qualified_courses=list(entry.courses),
                contact_hour_limit=entry.contact_hour_limit,
                unavailable=[
                    Unavailability(
                        day=block.day, start_min=block.start_min, end_min=block.end_min
                    )
                    for block in entry.unavailable
                ],
                preferred_days=list(entry.preferred_days),
            )
        )
    for dto in (FacultyDTO.model_validate(row) for row in payloads.get("faculty") or []):
        if dto.faculty_id in seen:
            continue
        seen.add(dto.faculty_id)
        members.append(
            Faculty(
                faculty_id=dto.faculty_id,
                qualified_courses=list(dto.qualified_courses),
                contact_hour_limit=dto.contact_hour_limit,
            )
        )
    return members


def _term_grid(config: ConstraintConfig | None) -> TermGrid:
    """The weekly grid a solve places sections in: configured, else Phase 1 default."""
    days, slots, holidays = term_grid_parameters(config)
    return TermGrid(
        days=list(days),
        slots_per_day_minutes=list(slots),
        holidays=list(holidays),
    )


def section_ids(course_id: str, count: int) -> list[str]:
    """The kernel section ids a course's `count` projected sections name, in order.

    `course_id` with `sections = N` yields `"{course_id}-01"` ... `"{course_id}-{N:02d}"`
    (zero sections yield none) - the kernel ids the placements of a solve use and
    the replay maps onto PeopleSoft's `(Term, Course, 001..)` section keys
    (`projection.engine.projected_sections`).
    """
    return [f"{course_id}-{index:02d}" for index in range(1, count + 1)]


def projected_section_capacity(projection_payload: Mapping | None, course_id: str) -> int:
    """The seats per section the projection budgeted for `course_id`.

    Read from the pinned projection's `assumptions.section_capacity[course_id].value`;
    a course the projection names no capacity for falls back to
    `DEFAULT_ENROLLMENT`, so the seats a section is solved and written with are
    one convention for the solve job and the acceptance replay. A configured
    value of 0 is kept (it is a real capacity), never replaced by the default.
    """
    assumptions = (projection_payload or {}).get("assumptions") or {}
    capacities = assumptions.get("section_capacity") or {}
    entry = capacities.get(course_id)
    value = entry.get("value") if isinstance(entry, Mapping) else None
    return DEFAULT_ENROLLMENT if value is None else int(value)


def build_solve_input(
    snapshot: Snapshot,
    projection: ProjectionVersion,
    setup: SetupVersion,
    *,
    config: ConstraintConfig | None = None,
) -> SolveInput:
    """The kernel input for one pinned projection, snapshot and setup version.

    Deterministic and documented in the module docstring: sections from the
    projection's per-course counts, rooms from the snapshot rows, faculty rules
    from the setup version, and the weekly grid the configured `term_dates`
    constraint names (the Phase 1 default when no configuration is given). No IB
    call and no later version is read.
    """
    payloads = snapshot.raw_payloads or {}
    rooms = [
        Room(
            room_id=dto.room_id,
            capacity=dto.capacity,
            room_type=dto.room_type,
        )
        for dto in (RoomDTO.model_validate(row) for row in payloads.get("rooms") or [])
    ]
    faculty = _faculty(payloads, setup)

    payload = projection.payload or {}
    sections: list[SectionRequirement] = []
    for course_id, course in (payload.get("courses") or {}).items():
        count = int(course.get("sections") or 0)
        enrollment = projected_section_capacity(payload, course_id)
        for section_id in section_ids(course_id, count):
            sections.append(
                SectionRequirement(
                    section_id=section_id,
                    course_id=course_id,
                    meetings_per_week=DEFAULT_MEETINGS_PER_WEEK,
                    session_minutes=DEFAULT_SESSION_MINUTES,
                    expected_enrollment=enrollment,
                )
            )

    return SolveInput(
        term=_term_grid(config),
        sections=sections,
        rooms=rooms,
        faculty=faculty,
    )


# --- finishing a job ------------------------------------------------------------


#: Kernel verdicts a finished job may store. A kernel status outside this map
#: is a defect: `_store_output` refuses it so the job is recorded FAILED
#: instead of writing a status `to_view` would later fail to parse (500).
KERNEL_STATUSES: dict[str, SolveJobStatus] = {
    "FEASIBLE": SolveJobStatus.FEASIBLE,
    "INFEASIBLE": SolveJobStatus.INFEASIBLE,
    "CANCELLED": SolveJobStatus.CANCELLED,
}


def _store_output(session: Session, job: SolveJob, output: SolveOutput) -> None:
    """Store the kernel's verdict on the job row and audit the transition."""
    try:
        status = KERNEL_STATUSES[output.status]
    except KeyError as exc:
        raise RuntimeError(f"kernel returned unknown status {output.status!r}") from exc
    observed = job.status
    job.status = status.value
    job.runtime_seconds = output.metrics.runtime_seconds
    job.metrics = output.metrics.model_dump(mode="json")
    job.diagnostic = (
        output.diagnostic.model_dump(mode="json") if output.diagnostic is not None else None
    )
    job.best_so_far = (
        {
            section_id: placement.model_dump(mode="json")
            for section_id, placement in output.assignment.items()
        }
        if output.assignment is not None
        else None
    )
    job.error = None
    job.finished_at = utcnow()
    append_audit(
        session,
        actor=WORKER_ACTOR,
        action="SOLVE_FINISHED",
        entity="solve_job",
        entity_id=str(job.id),
        before={"status": observed},
        after={
            "status": job.status,
            "runtime_seconds": job.runtime_seconds,
            "proven_optimal": output.metrics.proven_optimal,
            "diagnostic": output.diagnostic is not None,
        },
    )
    session.commit()


def _finish_cancelled(session: Session, job: SolveJob, *, runtime_seconds: float | None) -> None:
    """Finalise a cancelled run: CANCELLED, with no result stored."""
    observed = job.status
    job.status = SolveJobStatus.CANCELLED.value
    job.runtime_seconds = runtime_seconds
    job.metrics = None
    job.diagnostic = None
    job.best_so_far = None
    job.error = None
    job.finished_at = utcnow()
    append_audit(
        session,
        actor=WORKER_ACTOR,
        action="SOLVE_CANCELLED",
        entity="solve_job",
        entity_id=str(job.id),
        before={"status": observed},
        after={"status": job.status, "runtime_seconds": runtime_seconds},
    )
    session.commit()


def _finish_failed(session: Session, job: SolveJob, exc: Exception) -> None:
    """Record a run that raised: FAILED with the reason, never a fabricated schedule."""
    # The claim was already committed; roll back anything the failed run left open.
    job_id = job.id
    session.rollback()
    job = session.get(SolveJob, job_id)
    if job is None:
        raise RuntimeError(f"claimed solve job {job_id} disappeared before its outcome")
    observed = job.status
    job.status = SolveJobStatus.FAILED.value
    job.error = f"{type(exc).__name__}: {exc}"
    job.metrics = None
    job.diagnostic = None
    job.best_so_far = None
    job.finished_at = utcnow()
    append_audit(
        session,
        actor=WORKER_ACTOR,
        action="SOLVE_FAILED",
        entity="solve_job",
        entity_id=str(job.id),
        before={"status": observed},
        after={"status": job.status, "error": job.error},
    )
    session.commit()


# --- small helpers --------------------------------------------------------------


def _pinned_dict(job: SolveJob) -> dict:
    return {
        "snapshot_id": str(job.snapshot_id),
        "setup_version_id": str(job.setup_version_id),
        "projection_version_id": str(job.projection_version_id),
        "constraint_config_version_id": job.constraint_config_version_id,
        "weight_profile_id": job.weight_profile_id,
    }

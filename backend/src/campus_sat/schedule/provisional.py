"""A feasible solve job's result as a provisional proposal.

A solve job (`solver.job_models.SolveJob`) that finished `FEASIBLE` stores its
schedule as `best_so_far` (kernel section id -> `Placement`). Turning that result
into a proposal is the step between a feasible solve and the Registrar's
approval: `propose_from_solve_job` reads the job's pinned projection, converts
`best_so_far` into the `ScheduleAssignment` export writes through the same
conversion the acceptance replay runs (`assignment_from_placements`), computes
the impact report from the job's own metrics (`ImpactReport.from_solve`) and
stores a `PROPOSED` proposal audited `PROVISIONAL_PROPOSED`.

The proposal is not approved here: approval is the Registrar's separate
`SCHEDULE_APPROVE` decision on `POST /api/proposals/{id}/approve`, which creates
the term's approved schedule version - the schedule `re-optimise` and `options`
need as their drift reference. Each call creates a new proposal from the job's
result; nothing is mutated on the job row.

The pinning is the job's: the assignment pins the job's `snapshot_id`, its
sections and seats come from the job's `projection_version_id`, and the impact
report is the job's `metrics` and `diagnostic`. No later snapshot, setup or
projection reaches the proposal.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from sqlalchemy.orm import Session

from campus_sat.audit.ledger import append_audit
from campus_sat.db.models import ProjectionVersion
from campus_sat.export.service import create_proposal
from campus_sat.ib.contracts import SectionKey, SectionWriteDTO
from campus_sat.projection.engine import (
    ProjectionVersionNotFound,
    get_projection_version,
    projected_sections,
)
from campus_sat.rbac.capabilities import Actor
from campus_sat.schedule.impact import ImpactReport
from campus_sat.schedule.reexport import format_meeting_times
from campus_sat.schedule.versions import ScheduleAssignment, ScheduleProposal
from campus_sat.snapshots.service import SnapshotNotFound, get_snapshot
from campus_sat.solver.job_models import SolveJob, SolveJobStatus
from campus_sat.solver.job_runner import (
    SolveJobNotFound,
    projected_section_capacity,
    section_ids,
)
from campus_sat.solver.models import Placement

#: The audit action recording a proposal created from a solve job's result
#: (the proposal itself is `PROPOSAL_CREATED`, written by `create_proposal`).
PROVISIONAL_PROPOSED_ACTION = "PROVISIONAL_PROPOSED"


class SolveJobNotProposable(ValueError):
    """The solve job holds no feasible result to turn into a proposal."""


class UnplacedSolveSection(ValueError):
    """The solve's placements left a projected section unplaced."""


# --- the solved result -> the assignment an approval freezes ----------------------


def assignment_from_placements(
    term_id: str,
    snapshot_id: uuid.UUID,
    projection: ProjectionVersion,
    placements: Mapping[str, Placement],
) -> ScheduleAssignment:
    """The solved schedule as the `ScheduleAssignment` an approval freezes.

    The job runner's solve input names a course's sections `"{course}-01"`.."02"
    (`job_runner.section_ids`); the projected sections PeopleSoft writes are
    `001`.. (`projection.engine.projected_sections`), and the seats each section
    holds are the projection's capacity assumption (`job_runner.
    projected_section_capacity`). Both sides read those helpers, so neither the
    acceptance replay nor a proposal created from a solve job can describe a
    section identity the solve job does not use. A projected section the
    placements leave out is refused (`UnplacedSolveSection`), never written with
    an invented placement.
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
                raise UnplacedSolveSection(
                    f"the solve left section {job_section_id!r} unplaced"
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


# --- the feasible solve job -> the proposal ----------------------------------------


def propose_from_solve_job(
    session: Session, job_id: uuid.UUID, actor: Actor
) -> ScheduleProposal:
    """Create a `PROPOSED` proposal from one `FEASIBLE` solve job's result.

    Raises `SolveJobNotFound` for an unknown job, `SolveJobNotProposable` when
    the job is not `FEASIBLE` or holds no `best_so_far` schedule, and - before
    any proposal exists - `ProjectionVersionNotFound`, `SnapshotNotFound` or
    `UnplacedSolveSection` when the job's pinned rows cannot produce a complete
    assignment. The proposal is audited `PROVISIONAL_PROPOSED` against its own
    id, naming the solve job it came from.
    """
    job = session.get(SolveJob, job_id)
    if job is None:
        raise SolveJobNotFound(str(job_id))
    if job.status != SolveJobStatus.FEASIBLE.value:
        raise SolveJobNotProposable(
            f"solve job {job_id} is {job.status}: only a FEASIBLE job becomes a proposal"
        )
    if not job.best_so_far:
        raise SolveJobNotProposable(
            f"solve job {job_id} is FEASIBLE but holds no best-so-far schedule"
        )

    try:
        projection = get_projection_version(session, job.projection_version_id)
    except ProjectionVersionNotFound as exc:
        raise ProjectionVersionNotFound(
            f"solve job {job_id} pins projection version {job.projection_version_id}, "
            "which does not exist"
        ) from exc
    # A frozen snapshot that is gone cannot be re-validated at export: refuse the
    # proposal here, where the conflict is visible, not later at export.
    try:
        get_snapshot(session, job.snapshot_id)
    except SnapshotNotFound as exc:
        raise SnapshotNotFound(
            f"solve job {job_id} pins snapshot {job.snapshot_id}, which does not exist"
        ) from exc
    placements = {
        section_id: Placement.model_validate(placement)
        for section_id, placement in job.best_so_far.items()
    }
    assignment = assignment_from_placements(job.term_id, job.snapshot_id, projection, placements)
    impact = ImpactReport.from_solve(
        job.metrics,
        job.diagnostic,
        section_count=len(assignment.sections),
    )
    proposal = create_proposal(session, None, assignment, impact, actor)

    append_audit(
        session,
        actor=actor,
        action=PROVISIONAL_PROPOSED_ACTION,
        entity="schedule_proposal",
        entity_id=str(proposal.id),
        before=None,
        after={
            "term_id": proposal.term_id,
            "proposal_id": str(proposal.id),
            "status": proposal.status,
            "solve_job_id": str(job_id),
            "snapshot_id": str(job.snapshot_id),
            "setup_version_id": str(job.setup_version_id),
            "projection_version_id": str(job.projection_version_id),
            "constraint_config_version_id": job.constraint_config_version_id,
            "weight_profile_id": job.weight_profile_id,
            "section_count": len(assignment.sections),
            "diff": proposal.diff,
            "impact": {
                "section_count": impact.section_count,
                "hard_violations": impact.hard_violations,
                "soft_penalty": impact.soft_penalty,
            },
        },
    )
    session.commit()
    return proposal

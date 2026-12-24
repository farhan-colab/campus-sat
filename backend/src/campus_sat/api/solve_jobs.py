"""Solve job endpoints: submit, poll, cancel and propose from the result.

Submitting, cancelling and creating a proposal from a feasible result are
Registrar actions (`SOLVE_RUN`, the capability that authorises producing
schedule proposals); polling is open, so any reader can follow a job's state and
result. No request runs the solver: the worker (`run_next_job`) does that.

`POST /api/solves/{job_id}/proposal` turns a `FEASIBLE` job's `best_so_far`
schedule into a `PROPOSED` proposal pinned to the job's snapshot and projection,
with the impact report from the job's own metrics. The proposal is unapproved:
the Registrar approves it at `POST /api/proposals/{id}/approve`
(`SCHEDULE_APPROVE`), which creates the term's approved schedule version.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.config.constraint_config import ConstraintConfigNotFound
from campus_sat.projection.engine import ProjectionVersionNotFound
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.provisional import (
    SolveJobNotProposable,
    UnplacedSolveSection,
    propose_from_solve_job,
)
from campus_sat.schedule.versions import ProposalView, to_proposal_view
from campus_sat.setup.service import SetupVersionNotFound
from campus_sat.snapshots.service import SnapshotNotFound
from campus_sat.solver.job_models import SolveJobView, SolveRequest, SubmitSolveResult
from campus_sat.solver.job_runner import (
    SolveJobNotCancellable,
    SolveJobNotFound,
    cancel_job,
    poll_job,
    submit_solve,
)

router = APIRouter(prefix="/api", tags=["solves"])


@router.post(
    "/solves",
    response_model=SubmitSolveResult,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_solve_job(body: SolveRequest, session: SessionDep, actor: ActorDep) -> SubmitSolveResult:
    """Queue a solve for one projection version; returns immediately with its job id."""
    require_capability(actor, Capability.SOLVE_RUN)
    try:
        job = submit_solve(session, body, actor)
    except ProjectionVersionNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown projection version {body.projection_version_id}"
        ) from exc
    except SnapshotNotFound as exc:
        # A pinned row that is gone is a conflict with the ledger, not an
        # unknown resource: the same 409 the export routes answer with.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"the projection pins a snapshot that does not exist: {exc}",
        ) from exc
    except SetupVersionNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"the projection pins a setup version that does not exist: {exc}",
        ) from exc
    except ConstraintConfigNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail=f"unknown constraint config version {body.constraint_config_version_id}",
        ) from exc
    return SubmitSolveResult(job_id=job.id)


@router.get("/solves/{job_id}", response_model=SolveJobView)
def read_solve_job(job_id: uuid.UUID, session: SessionDep) -> SolveJobView:
    """A solve job's state, pinned versions and whatever result exists yet."""
    try:
        return poll_job(session, job_id)
    except SolveJobNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown solve job {job_id}") from exc


@router.post("/solves/{job_id}/cancel", response_model=SolveJobView)
def cancel_solve_job(job_id: uuid.UUID, session: SessionDep, actor: ActorDep) -> SolveJobView:
    """Cancel a queued job at once, or mark a running one to end as CANCELLED."""
    require_capability(actor, Capability.SOLVE_RUN)
    try:
        cancel_job(session, job_id, actor)
    except SolveJobNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown solve job {job_id}") from exc
    except SolveJobNotCancellable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return poll_job(session, job_id)


@router.post(
    "/solves/{job_id}/proposal",
    response_model=ProposalView,
    status_code=status.HTTP_201_CREATED,
)
def create_proposal_from_solve_job(
    job_id: uuid.UUID, session: SessionDep, actor: ActorDep
) -> ProposalView:
    """Turn a FEASIBLE solve job's result into a proposal awaiting approval."""
    require_capability(actor, Capability.SOLVE_RUN)
    try:
        proposal = propose_from_solve_job(session, job_id, actor)
    except SolveJobNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown solve job {job_id}") from exc
    except (
        SolveJobNotProposable,
        UnplacedSolveSection,
        ProjectionVersionNotFound,
        SnapshotNotFound,
    ) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return to_proposal_view(proposal)

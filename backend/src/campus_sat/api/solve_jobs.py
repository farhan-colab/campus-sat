"""Solve job endpoints: submit, poll and cancel.

Submitting and cancelling are Registrar actions (`SOLVE_RUN`) and require an
actor; polling is open, so any reader can follow a job's state and result.
No request runs the solver: the worker (`run_next_job`) does that.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.config.constraint_config import ConstraintConfigNotFound
from campus_sat.projection.engine import ProjectionVersionNotFound
from campus_sat.rbac.capabilities import Capability, require_capability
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

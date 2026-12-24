"""Approval endpoints: approving a proposal or an option, and rolling back.

Approval is a Registrar action (`SCHEDULE_APPROVE`) and requires an actor. It
creates the immutable schedule version export answers to; a proposal without an
impact report, or one that is not awaiting approval, is refused with 409.

`POST /api/options/{id}/approve` is the same decision taken on a weight-profile
option: the option's own unapproved proposal is approved and the option's
immutable impact report is pinned on the version. `POST /api/schedule-versions/
{id}/rollback` is a proposal, not a decision: it records a new proposal
restoring the schedule the named version superseded, which then needs the same
approval and export as any other change.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.export.service import (
    RollbackBaseMissing,
    RollbackHasNoPredecessor,
    RollbackNotCurrent,
    RollbackRequiresApproval,
    approve,
    approve_option,
    rollback,
)
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.options import OptionNotFound, OptionNotApprovable
from campus_sat.schedule.reexport import ReoptimisationRequiresProjection
from campus_sat.schedule.versions import (
    MissingImpactReport,
    ProposalNotApprovable,
    ProposalNotFound,
    ProposalView,
    ScheduleVersionNotFound,
    ScheduleVersionView,
    to_proposal_view,
    to_version_view,
)
from campus_sat.snapshots.service import SnapshotNotFound

router = APIRouter(prefix="/api", tags=["approvals"])


@router.post(
    "/proposals/{proposal_id}/approve",
    response_model=ScheduleVersionView,
    status_code=status.HTTP_201_CREATED,
)
def approve_proposal(
    proposal_id: uuid.UUID, session: SessionDep, actor: ActorDep
) -> ScheduleVersionView:
    """Approve one proposal; returns the immutable schedule version it creates."""
    require_capability(actor, Capability.SCHEDULE_APPROVE)
    try:
        version = approve(session, proposal_id, actor)
    except ProposalNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown proposal {proposal_id}"
        ) from exc
    except MissingImpactReport as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ProposalNotApprovable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return to_version_view(version)


@router.post(
    "/options/{option_id}/approve",
    response_model=ScheduleVersionView,
    status_code=status.HTTP_201_CREATED,
)
def approve_weight_profile_option(
    option_id: uuid.UUID, session: SessionDep, actor: ActorDep
) -> ScheduleVersionView:
    """Approve one weight-profile option; returns the final schedule version."""
    require_capability(actor, Capability.SCHEDULE_APPROVE)
    try:
        version = approve_option(session, option_id, actor)
    except OptionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown option {option_id}") from exc
    except (
        OptionNotApprovable,
        MissingImpactReport,
        ProposalNotApprovable,
        ProposalNotFound,
    ) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return to_version_view(version)


@router.post(
    "/schedule-versions/{schedule_version_id}/rollback",
    response_model=ProposalView,
    status_code=status.HTTP_201_CREATED,
)
def rollback_schedule_version(
    schedule_version_id: uuid.UUID, session: SessionDep, actor: ActorDep
) -> ProposalView:
    """Propose the schedule this version superseded; returns the new proposal."""
    require_capability(actor, Capability.SCHEDULE_APPROVE)
    try:
        proposal = rollback(session, schedule_version_id, actor)
    except ScheduleVersionNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown schedule version {schedule_version_id}"
        ) from exc
    except (
        RollbackRequiresApproval,
        RollbackHasNoPredecessor,
        RollbackBaseMissing,
        RollbackNotCurrent,
        ReoptimisationRequiresProjection,
        SnapshotNotFound,
    ) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return to_proposal_view(proposal)

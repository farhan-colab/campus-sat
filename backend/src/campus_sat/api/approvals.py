"""Approval endpoints: approving a schedule proposal.

Approval is a Registrar action (`SCHEDULE_APPROVE`) and requires an actor. It
creates the immutable schedule version export answers to; a proposal without an
impact report, or one that is not awaiting approval, is refused with 409.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.export.service import approve
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.versions import (
    MissingImpactReport,
    ProposalNotApprovable,
    ProposalNotFound,
    ScheduleVersionView,
    to_version_view,
)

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

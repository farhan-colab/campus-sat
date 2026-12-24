"""Re-optimisation endpoints: re-optimise a term, read a proposal.

Running a re-optimisation is a Registrar action (`SOLVE_RUN`) and requires an
actor: it solves the term from its enrolment-phase snapshot (Snapshot 2) and
records an unapproved proposal carrying the drift and the Registrar-override
exceptions. Reading a proposal is open, like polling a solve job: it returns the
status, the drift, the exceptions and the sections the proposal writes.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.reexport import (
    ReoptimisationInfeasible,
    ReoptimisationRequiresApprovedSchedule,
    ReoptimisationRequiresProjection,
    ReoptimisationResult,
    ReoptimisationUnknownTerm,
    UnknownDayChangeSection,
    reoptimise,
)
from campus_sat.schedule.versions import (
    ProposalNotFound,
    ProposalView,
    get_proposal,
    to_proposal_view,
)
from campus_sat.setup.service import SetupVersionNotFound
from campus_sat.snapshots.service import SnapshotNotFound

router = APIRouter(prefix="/api", tags=["reoptimisation"])


class ReoptimiseRequest(BaseModel):
    """The Registrar's inputs to one re-optimisation.

    `allow_day_changes_for` names the sections exempt from the no-day-change
    rule (kernel section ids such as `CHEM-101-002`, or canonical section refs
    such as `T1|CHEM-101|002`); every other section keeps its reference days.
    """

    allow_day_changes_for: list[str] = Field(default_factory=list)


@router.post(
    "/terms/{term_id}/reoptimise",
    response_model=ReoptimisationResult,
    status_code=status.HTTP_201_CREATED,
)
def reoptimise_term(
    term_id: str,
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    body: ReoptimiseRequest | None = None,
) -> ReoptimisationResult:
    """Re-optimise one term from Snapshot 2; returns the proposal it recorded."""
    require_capability(actor, Capability.SOLVE_RUN)
    try:
        return reoptimise(
            session,
            ib,
            term_id,
            actor,
            allow_day_changes_for=(body.allow_day_changes_for if body else ()),
        )
    except ReoptimisationRequiresApprovedSchedule as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ReoptimisationRequiresProjection as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ReoptimisationInfeasible as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except UnknownDayChangeSection as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except (SetupVersionNotFound, SnapshotNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ReoptimisationUnknownTerm as exc:
        raise HTTPException(status_code=404, detail=f"unknown term {term_id!r}") from exc


@router.get("/proposals/{proposal_id}", response_model=ProposalView)
def read_proposal(proposal_id: uuid.UUID, session: SessionDep) -> ProposalView:
    """One proposal: its status, drift, exceptions and the sections it writes."""
    try:
        proposal = get_proposal(session, proposal_id)
    except ProposalNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown proposal {proposal_id}"
        ) from exc
    return to_proposal_view(proposal)

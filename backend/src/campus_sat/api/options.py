"""Options comparison and Registrar exception-editor endpoints.

`POST /api/terms/{term_id}/options` compares a term under the named weight
profiles (PRD §9.5): each profile is a separate re-optimisation pass over the
same Snapshot 2, every feasible option materialises as an unapproved proposal,
and an infeasible profile comes back in place with its diagnostic instead of
blocking the comparison. Running a comparison is a Registrar action
(`SOLVE_RUN`).

`POST /api/proposals/{id}/exception-edits` is the Registrar exception editor
(PRD §11.0): a hand edit of section placements becomes an unapproved proposal
with a solver-computed impact preview and is logged as a solver gap. It is
gated on `SOLVE_RUN` (the capability that authorises producing schedule
proposals); *approving* the resulting proposal still takes `SCHEDULE_APPROVE`
through the ordinary approval route.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.config.weight_profiles import DEFAULT_PROFILE_IDS, UnknownWeightProfile
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.exception_editor import (
    ExceptionEditInvalid,
    ExceptionEditResult,
    ExceptionEditSectionNotFound,
    SectionEdit,
    apply_exception_edit,
)
from campus_sat.schedule.impact import ImpactReport
from campus_sat.schedule.options import (
    NoWeightProfilesSelected,
    OptionSolveInconclusive,
    ScheduleOption,
    generate_options,
)
from campus_sat.schedule.reexport import (
    ReoptimisationRequiresApprovedSchedule,
    ReoptimisationRequiresProjection,
    ReoptimisationUnknownTerm,
    UnknownDayChangeSection,
)
from campus_sat.schedule.versions import ProposalNotFound
from campus_sat.setup.service import SetupVersionNotFound
from campus_sat.snapshots.service import SnapshotNotFound

router = APIRouter(prefix="/api", tags=["options"])


class OptionsRequest(BaseModel):
    """Which weight profiles to compare, and any day-change exemptions.

    `allow_day_changes_for` has the re-optimisation's meaning: kernel section ids
    (`CHEM-101-002`) or canonical section refs (`T1|CHEM-101|002`) the Registrar
    exempts from the no-day-change rule for every profile.
    """

    model_config = ConfigDict(extra="forbid")

    profile_ids: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PROFILE_IDS), min_length=1
    )
    allow_day_changes_for: list[str] = Field(default_factory=list)


class OptionsResponse(BaseModel):
    """Each profile's option, keyed by profile id (in the order requested)."""

    options: dict[str, ScheduleOption]


class ExceptionEditRequest(BaseModel):
    """The Registrar's hand edits: one or more section placement changes."""

    model_config = ConfigDict(extra="forbid")

    edits: list[SectionEdit] = Field(min_length=1)


class ExceptionEditResponse(BaseModel):
    """The edit's impact preview, its solver-gap record and its proposal."""

    impact_preview: ImpactReport
    requires_approval: bool = True
    gap_log_id: uuid.UUID
    proposal_id: uuid.UUID


@router.post(
    "/terms/{term_id}/options",
    response_model=OptionsResponse,
    status_code=status.HTTP_201_CREATED,
)
def compare_options(
    term_id: str,
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    body: OptionsRequest | None = None,
) -> OptionsResponse:
    """Compare one term under the named weight profiles; returns each option."""
    require_capability(actor, Capability.SOLVE_RUN)
    request = body if body is not None else OptionsRequest()
    try:
        options = generate_options(
            session,
            ib,
            term_id,
            request.profile_ids,
            actor,
            allow_day_changes_for=request.allow_day_changes_for,
        )
    except (
        UnknownWeightProfile,
        NoWeightProfilesSelected,
        UnknownDayChangeSection,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except (
        ReoptimisationRequiresApprovedSchedule,
        ReoptimisationRequiresProjection,
        OptionSolveInconclusive,
    ) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (SetupVersionNotFound, SnapshotNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ReoptimisationUnknownTerm as exc:
        raise HTTPException(status_code=404, detail=f"unknown term {term_id!r}") from exc
    return OptionsResponse(options=options)


@router.post(
    "/proposals/{proposal_id}/exception-edits",
    response_model=ExceptionEditResponse,
    status_code=status.HTTP_201_CREATED,
)
def propose_exception_edit(
    proposal_id: uuid.UUID,
    body: ExceptionEditRequest,
    session: SessionDep,
    actor: ActorDep,
) -> ExceptionEditResponse:
    """Hand-edit a proposal's schedule; returns the preview, gap record and proposal."""
    require_capability(actor, Capability.SOLVE_RUN)
    try:
        result: ExceptionEditResult = apply_exception_edit(
            session, proposal_id, body.edits, actor
        )
    except ProposalNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown proposal {proposal_id}"
        ) from exc
    except (ExceptionEditInvalid, ExceptionEditSectionNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (ReoptimisationRequiresProjection, SetupVersionNotFound, SnapshotNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return ExceptionEditResponse(
        impact_preview=result.impact_preview,
        requires_approval=result.requires_approval,
        gap_log_id=result.gap_log_id,
        proposal_id=result.proposal_id,
    )

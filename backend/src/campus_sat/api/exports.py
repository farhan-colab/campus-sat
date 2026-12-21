"""Export endpoints: run an export batch, read its reconciliation report.

Running an export is a Registrar action (`EXPORT_RUN`) and requires an actor.
Only an approved schedule version can be exported: a version without a recorded
approval is refused with 409, and so is one with no pinned snapshot to
re-validate PeopleSoft against. Reading a batch's reconciliation report is open,
like polling a solve job.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.export.reconciliation import (
    ExportBatchNotFound,
    ExportBatchView,
    Outcome,
    get_export_batch,
    to_view,
)
from campus_sat.export.service import (
    ExportRequiresApproval,
    ExportRequiresSnapshot,
    export_schedule,
)
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.schedule.versions import ScheduleVersionNotFound
from campus_sat.snapshots.service import SnapshotNotFound

router = APIRouter(prefix="/api", tags=["exports"])


class ExportRunResult(BaseModel):
    """The batch an export created and what every touched section reconciled to."""

    export_batch_id: uuid.UUID
    #: Canonical section reference -> outcome.
    outcomes: dict[str, Outcome] = Field(default_factory=dict)
    #: Canonical section reference -> why it is not APPLIED / ALREADY_APPLIED.
    reasons: dict[str, str] = Field(default_factory=dict)
    #: Count of sections per outcome.
    summary: dict[str, int] = Field(default_factory=dict)


@router.post(
    "/schedule-versions/{schedule_version_id}/exports",
    response_model=ExportRunResult,
    status_code=status.HTTP_201_CREATED,
)
def run_export(
    schedule_version_id: uuid.UUID,
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
) -> ExportRunResult:
    """Export one approved schedule version to PeopleSoft, idempotently per section."""
    require_capability(actor, Capability.EXPORT_RUN)
    try:
        batch = export_schedule(session, ib, schedule_version_id, actor)
    except ScheduleVersionNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown schedule version {schedule_version_id}"
        ) from exc
    except ExportRequiresApproval as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (ExportRequiresSnapshot, SnapshotNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    view = to_view(batch)
    return ExportRunResult(
        export_batch_id=view.export_batch_id,
        outcomes=view.outcomes,
        reasons=view.reasons,
        summary=view.summary,
    )


@router.get("/exports/{export_batch_id}", response_model=ExportBatchView)
def read_export(export_batch_id: uuid.UUID, session: SessionDep) -> ExportBatchView:
    """One export batch's reconciliation report."""
    try:
        batch = get_export_batch(session, export_batch_id)
    except ExportBatchNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown export batch {export_batch_id}"
        ) from exc
    return to_view(batch)

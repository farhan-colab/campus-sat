"""Acceptance replay endpoints: run a replay, read its report.

`POST /api/replay` takes a multipart upload of the completed term dataset (a
JSON file: the term's IB datasets, the setup master data, the projection
assumptions and weight profiles to compare) plus an optional manual baseline
JSON (`{"registrar_minutes": ...}`), runs the whole Phase 1 chain on it and
returns `{replay_id}`. `GET /api/replay/{id}` returns the `ReplayReport` the run
produced: the five acceptance criteria in order, the solver measurements, the
per-profile quality, the effort comparison, the manual edits captured as solver
gaps, the derived budget recommendation and `signoff_ready`.

Running a replay acts as the Registrar through the whole chain - it pulls
snapshots, publishes setup, projects, solves, approves and exports - so the
actor must hold every capability those steps require. Reading a report is open,
like polling a solve job.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from pydantic import BaseModel, ValidationError

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.audit.ledger import append_audit
from campus_sat.config.weight_profiles import UnknownWeightProfile
from campus_sat.db.models import utcnow
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.replay.pipeline import (
    ManualBaseline,
    ReplayDataset,
    ReplayFailed,
    ReplayRun,
    ReplayRunStatus,
    run_replay,
)
from campus_sat.replay.report import ReplayReport

router = APIRouter(prefix="/api", tags=["replay"])

#: Every capability a replay exercises on the actor's behalf: it is the whole
#: chain (snapshot, setup, projection, solve, approve, export) as one run.
REPLAY_CAPABILITIES: tuple[Capability, ...] = (
    Capability.SETUP_EDIT,
    Capability.SNAPSHOT_TRIGGER,
    Capability.PROJECTION_OVERRIDE,
    Capability.SOLVE_RUN,
    Capability.SCHEDULE_APPROVE,
    Capability.EXPORT_RUN,
)


class ReplayAccepted(BaseModel):
    """The accepted replay run's id: poll `GET /api/replay/{replay_id}`."""

    replay_id: uuid.UUID


async def _json_body(upload: UploadFile, label: str) -> object:
    """The JSON body of one uploaded file, or 422 when it is not valid JSON."""
    raw = await upload.read()
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{label} is not valid JSON: {exc}",
        ) from exc


def _mark_failed(session, replay_run_id: uuid.UUID, exc: Exception) -> None:
    """Record a replay run that could not finish, with why (never left RUNNING)."""
    session.rollback()
    run = session.get(ReplayRun, replay_run_id)
    if run is None:  # pragma: no cover - the run row is committed before the chain
        return
    run.status = ReplayRunStatus.FAILED.value
    run.error = f"{type(exc).__name__}: {exc}"
    run.completed_at = utcnow()
    session.commit()


@router.post("/replay", response_model=ReplayAccepted, status_code=status.HTTP_201_CREATED)
async def start_replay(
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    dataset: Annotated[UploadFile, File(description="The replay dataset JSON file")],
    baseline: Annotated[
        UploadFile | None, File(description="Optional manual baseline JSON file")
    ] = None,
) -> ReplayAccepted:
    """Run a replay over the uploaded term dataset; returns its replay id."""
    for capability in REPLAY_CAPABILITIES:
        require_capability(actor, capability)

    try:
        replay_dataset = ReplayDataset.model_validate(
            await _json_body(dataset, "dataset")
        )
        manual_baseline = (
            ManualBaseline.model_validate(await _json_body(baseline, "baseline"))
            if baseline is not None
            else None
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid replay input: {exc}",
        ) from exc

    run = ReplayRun(
        id=uuid.uuid4(),
        term_id=replay_dataset.term_id,
        data_source=replay_dataset.data_source,
        status=ReplayRunStatus.RUNNING.value,
        created_by=actor.actor_id,
    )
    session.add(run)
    session.commit()
    replay_run_id = run.id

    try:
        report = run_replay(session, ib, replay_dataset, manual_baseline, actor)
    except ReplayFailed as exc:
        _mark_failed(session, replay_run_id, exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (UnknownWeightProfile, ValueError) as exc:
        # A validation error, rejected setup, unknown profile or dataset/term
        # mismatch: the uploaded replay inputs cannot run the chain.
        _mark_failed(session, replay_run_id, exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except Exception as exc:  # a broken run is recorded, never left RUNNING
        _mark_failed(session, replay_run_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"replay {replay_run_id} failed: {type(exc).__name__}: {exc}",
        ) from exc

    run = session.get(ReplayRun, replay_run_id)
    assert run is not None, "a committed replay run never disappears"
    run.status = ReplayRunStatus.COMPLETED.value
    run.report = report.model_dump(mode="json")
    run.error = None
    run.completed_at = utcnow()
    append_audit(
        session,
        actor=actor,
        action="REPLAY_RUN",
        entity="replay_run",
        entity_id=str(replay_run_id),
        before=None,
        after={
            "replay_id": str(replay_run_id),
            "term_id": report.term_id,
            "data_source": report.data_source,
            "criteria": {
                criterion.name: criterion.passed for criterion in report.criteria
            },
            "signoff_ready": report.signoff_ready,
            "solver_gaps": len(report.solver_gaps),
            "measurements": [measurement.job for measurement in report.time_to_optimal],
        },
    )
    session.commit()
    return ReplayAccepted(replay_id=replay_run_id)


@router.get("/replay/{replay_id}", response_model=ReplayReport)
def read_replay(replay_id: uuid.UUID, session: SessionDep) -> ReplayReport:
    """One replay run's acceptance report, as the run recorded it."""
    run = session.get(ReplayRun, replay_id)
    if run is None:
        raise HTTPException(
            status_code=404, detail=f"unknown replay {replay_id}"
        )
    if run.status != ReplayRunStatus.COMPLETED.value or run.report is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"replay {replay_id} is {run.status}: {run.error or 'no report'}",
        )
    return ReplayReport.model_validate(run.report)

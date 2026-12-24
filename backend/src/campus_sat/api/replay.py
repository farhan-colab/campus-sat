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

The endpoint is a sync `def`: the whole chain (CP-SAT solves and the solve
worker included) runs in the threadpool, so the event loop stays free to answer
the `GET /api/replay/{id}` polls the brief's helper sends while a replay runs
(an unfinished run answers 409 RUNNING, not a blocked connection).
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
    ReplayInputInvalid,
    ReplayRun,
    ReplayRunStatus,
    evaluate_dataset_source,
    run_replay,
)
from campus_sat.replay.report import ReplayReport
from campus_sat.setup.service import SetupRejected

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


def _json_body(upload: UploadFile, label: str) -> object:
    """The JSON body of one uploaded file, or 422 when it is not valid JSON.

    Synchronous, like the endpoint it is called from: the uploaded file is
    already parsed onto disk when the handler runs, so `upload.file.read()`
    needs no await and no part of this endpoint blocks the event loop.
    """
    raw = upload.file.read()
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{label} is not valid JSON: {exc}",
        ) from exc


#: What the uploaded dataset can be rejected for: the replay inputs it carries are
#: invalid (an unknown weight profile, a setup the setup rules refuse, term rows
#: that do not belong to the term). Every other error is a failed run, not a bad
#: request - an internal `ValueError` is never reported as "invalid replay input".
INVALID_REPLAY_INPUT = (
    UnknownWeightProfile,
    SetupRejected,
    ReplayInputInvalid,
    ValidationError,
)


def _mark_failed(session, replay_run_id: uuid.UUID, actor, exc: Exception) -> None:
    """Record a replay run that could not finish, with why (never left RUNNING).

    The failure is written on the run row and audited `REPLAY_FAILED` against it,
    so a failed acceptance replay is as reconstructible from the ledger as a
    successful one (`REPLAY_RUN`).
    """
    session.rollback()
    run = session.get(ReplayRun, replay_run_id)
    if run is None:  # pragma: no cover - the run row is committed before the chain
        return
    before = {"status": run.status}
    run.status = ReplayRunStatus.FAILED.value
    run.error = f"{type(exc).__name__}: {exc}"
    run.completed_at = utcnow()
    append_audit(
        session,
        actor=actor,
        action="REPLAY_FAILED",
        entity="replay_run",
        entity_id=str(replay_run_id),
        before=before,
        after={
            "replay_id": str(replay_run_id),
            "term_id": run.term_id,
            "status": run.status,
            "error": run.error,
        },
    )
    session.commit()


@router.post("/replay", response_model=ReplayAccepted, status_code=status.HTTP_201_CREATED)
def start_replay(
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    dataset: Annotated[UploadFile, File(description="The replay dataset JSON file")],
    baseline: Annotated[
        UploadFile | None, File(description="Optional manual baseline JSON file")
    ] = None,
) -> ReplayAccepted:
    """Run a replay over the uploaded term dataset; returns its replay id.

    Sync `def` on purpose: FastAPI runs it in the threadpool, so the blocking
    chain (CP-SAT solves, the solve worker loop) never blocks the event loop
    and `GET /api/replay/{id}` keeps answering while the replay runs.
    """
    for capability in REPLAY_CAPABILITIES:
        require_capability(actor, capability)

    try:
        replay_dataset = ReplayDataset.model_validate(_json_body(dataset, "dataset"))
        manual_baseline = (
            ManualBaseline.model_validate(_json_body(baseline, "baseline"))
            if baseline is not None
            else None
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid replay input: {exc}",
        ) from exc

    # The dataset is hashed once: this verdict feeds the run row, and the same
    # digest and verdict are handed to the pipeline for the report.
    dataset_source = evaluate_dataset_source(replay_dataset)
    run = ReplayRun(
        id=uuid.uuid4(),
        term_id=replay_dataset.term_id,
        # The verified source, not the declared string: a relabelled fixture
        # payload is recorded as what it is.
        data_source=dataset_source[1],
        status=ReplayRunStatus.RUNNING.value,
        created_by=actor.actor_id,
    )
    session.add(run)
    session.commit()
    replay_run_id = run.id

    try:
        report = run_replay(
            session,
            ib,
            replay_dataset,
            manual_baseline,
            actor,
            dataset_source=dataset_source,
        )
    except ReplayFailed as exc:
        _mark_failed(session, replay_run_id, actor, exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except INVALID_REPLAY_INPUT as exc:
        # An unknown profile, a setup its own rules refuse or term rows that do
        # not belong to the term: the uploaded replay inputs cannot run the chain.
        _mark_failed(session, replay_run_id, actor, exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except Exception as exc:  # a broken run is recorded, never left RUNNING
        _mark_failed(session, replay_run_id, actor, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"replay {replay_run_id} failed: {type(exc).__name__}: {exc}",
        ) from exc

    run = session.get(ReplayRun, replay_run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"replay {replay_run_id} disappeared while it was running",
        )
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
            "declared_data_source": report.declared_data_source,
            "label": report.label,
            "dataset_sha256": report.dataset_sha256,
            "provenance": (
                report.provenance.model_dump(mode="json")
                if report.provenance is not None
                else None
            ),
            "criteria": {
                criterion.name: criterion.passed for criterion in report.criteria
            },
            "signoff_ready": report.signoff_ready,
            "signoff_blocked": report.signoff_blocked,
            "solver_gaps": len(report.solver_gaps),
            "measurements": [measurement.job for measurement in report.time_to_optimal],
            "budget_driver": report.budget_driver,
        },
    )
    session.commit()
    return ReplayAccepted(replay_id=replay_run_id)


@router.get("/replay/{replay_id}", response_model=ReplayReport)
def read_replay(replay_id: uuid.UUID, session: SessionDep) -> ReplayReport:
    """One replay run's acceptance report, as the run recorded it.

    Reading is open, so a run that did not complete discloses only its state
    (RUNNING or FAILED) - never the stored `error`, whose exception text is the
    operator's internal detail. That detail stays on the run row and in the
    audit ledger (`REPLAY_FAILED`), which needs `AUDIT_VIEW`.
    """
    run = session.get(ReplayRun, replay_id)
    if run is None:
        raise HTTPException(
            status_code=404, detail=f"unknown replay {replay_id}"
        )
    if run.status != ReplayRunStatus.COMPLETED.value or run.report is None:
        detail = f"replay {replay_id} is {run.status}: no report was produced"
        if run.status == ReplayRunStatus.FAILED.value:
            detail += " (the operator's failure reason is in the audit ledger: REPLAY_FAILED)"
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)
    return ReplayReport.model_validate(run.report)

"""Snapshot endpoints.

`POST /api/terms/{term_id}/snapshots` pulls the term from IB once and freezes
it. `?phase=enrollment` records the pull as Snapshot 2 (the enrolment-phase
pull re-optimisation reads, after Add/Drop); any other phase, or none, is
Snapshot 1 (the provisional pull the projection reads). Both are fresh pulls
of the same datasets: only the recorded phase differs.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, status

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.snapshots.service import (
    SnapshotNotFound,
    SnapshotPhase,
    SnapshotView,
    create_snapshot,
    get_snapshot,
    list_snapshots,
    to_view,
)

router = APIRouter(prefix="/api", tags=["snapshots"])


@router.post(
    "/terms/{term_id}/snapshots",
    response_model=SnapshotView,
    status_code=status.HTTP_201_CREATED,
)
def trigger_snapshot(
    term_id: str,
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    phase: SnapshotPhase = Query(
        SnapshotPhase.PROVISIONAL, description="workflow point of the pull: provisional or enrollment"
    ),
) -> SnapshotView:
    require_capability(actor, Capability.SNAPSHOT_TRIGGER)
    try:
        snapshot = create_snapshot(session, ib, term_id, actor, phase=phase)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"unknown term {term_id!r}") from exc
    return to_view(session, snapshot)


@router.get("/snapshots", response_model=list[SnapshotView])
def list_snapshot_route(session: SessionDep, actor: ActorDep) -> list[SnapshotView]:
    return [to_view(session, snapshot) for snapshot in list_snapshots(session)]


@router.get("/snapshots/{snapshot_id}", response_model=SnapshotView)
def read_snapshot(snapshot_id: uuid.UUID, session: SessionDep, actor: ActorDep) -> SnapshotView:
    try:
        snapshot = get_snapshot(session, snapshot_id)
    except SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown snapshot {snapshot_id}") from exc
    return to_view(session, snapshot)


@router.get("/snapshots/{snapshot_id}/raw")
def read_snapshot_raw(snapshot_id: uuid.UUID, session: SessionDep, actor: ActorDep) -> dict:
    """The unnormalised IB payloads the snapshot was built from (audit/replay)."""
    require_capability(actor, Capability.AUDIT_VIEW)
    try:
        snapshot = get_snapshot(session, snapshot_id)
    except SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown snapshot {snapshot_id}") from exc
    return snapshot.raw_payloads

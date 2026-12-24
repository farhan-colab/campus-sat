"""Setup master data endpoints: draft read/write, publish and CSV import.

Every write names the term (or snapshot) being configured, so validation runs
against that term's snapshot; the snapshot id is recorded on the draft and on
every published version.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
from campus_sat.db.models import SetupDraftRow
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.setup.service import (
    DraftNotFound,
    ImportResult,
    PublishResult,
    SetupRejected,
    SetupVersionNotFound,
    SetupVersionView,
    draft_payload,
    get_draft,
    get_setup_version,
    import_csv,
    prefill,
    publish_setup,
    resolve_snapshot,
    save_draft,
    to_publish_result,
    to_version_view,
)
from campus_sat.setup.validation import SetupDraft
from campus_sat.snapshots.service import Snapshot, SnapshotNotFound

router = APIRouter(prefix="/api/setup", tags=["setup"])


def _rejected(exc: SetupRejected) -> JSONResponse:
    """422 body: every reason the setup draft was rejected."""
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"errors": [error.model_dump() for error in exc.errors]},
    )


def _unreadable(exc: ValidationError) -> JSONResponse:
    """422 body for a draft whose shape is wrong (unknown field, wrong type)."""
    errors = [
        {
            "path": ".".join(str(part) for part in error["loc"]),
            "reason": f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}",
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"errors": errors},
    )


def _pinned(
    session: SessionDep,
    snapshot_id: uuid.UUID | None,
    term_id: str | None,
    draft: SetupDraftRow | None = None,
) -> Snapshot | None:
    """The snapshot the caller named (or the term's), or a 404 for an unknown one."""
    try:
        return resolve_snapshot(session, snapshot_id=snapshot_id, term_id=term_id, draft=draft)
    except SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown snapshot {snapshot_id}") from exc


@router.get("/draft")
def read_draft(
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    term_id: str | None = None,
) -> dict:
    """The stored draft; with no draft yet, an empty one pre-filled from IB."""
    require_capability(actor, Capability.SETUP_EDIT)
    row = get_draft(session)
    if row is None:
        try:
            return prefill(ib, term_id).to_payload()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"unknown term {term_id!r}") from exc
    return draft_payload(session, row)


@router.put("/draft", response_model=None)
def write_draft(
    body: dict,
    session: SessionDep,
    actor: ActorDep,
    term_id: str | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> dict | JSONResponse:
    """Validate and store the whole draft; nothing is saved when it is invalid.

    Validation is pinned to `snapshot_id`, else the latest snapshot of
    `term_id`, else the snapshot the draft was last saved against.
    """
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        draft = SetupDraft.from_payload(body)
    except ValidationError as exc:
        return _unreadable(exc)
    snapshot = _pinned(session, snapshot_id, term_id, draft=get_draft(session))
    try:
        return save_draft(session, draft, actor, snapshot)
    except SetupRejected as exc:
        return _rejected(exc)


@router.post("/publish", response_model=PublishResult, status_code=status.HTTP_201_CREATED)
def publish(
    session: SessionDep,
    actor: ActorDep,
    term_id: str | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> PublishResult | JSONResponse:
    """Freeze the draft into a new immutable setup version.

    The version records the snapshot it was validated against: `snapshot_id`,
    else the latest snapshot of `term_id`, else the draft's own snapshot.
    """
    require_capability(actor, Capability.SETUP_EDIT)
    row = get_draft(session)
    if row is None:
        raise HTTPException(status_code=404, detail="no setup draft to publish")
    snapshot = _pinned(session, snapshot_id, term_id, draft=row)
    try:
        version = publish_setup(session, None, actor, snapshot)
    except DraftNotFound as exc:
        raise HTTPException(status_code=404, detail="no setup draft to publish") from exc
    except SetupRejected as exc:
        return _rejected(exc)
    return to_publish_result(version)


@router.get("/versions/{version_id}", response_model=SetupVersionView)
def read_version(version_id: uuid.UUID, session: SessionDep, actor: ActorDep) -> SetupVersionView:
    """One published setup version, exactly as it was frozen."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        version = get_setup_version(session, version_id)
    except SetupVersionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown setup version {version_id}") from exc
    return to_version_view(version)


@router.post("/import", response_model=ImportResult)
def import_setup(
    session: SessionDep,
    actor: ActorDep,
    csv: UploadFile = File(..., description="Setup rows: room,course_type"),
    term_id: str | None = None,
    snapshot_id: uuid.UUID | None = None,
) -> ImportResult | JSONResponse:
    """Load the valid rows of a CSV; report every rejected row with its reason."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        text = csv.file.read().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "errors": [
                    {
                        "path": "csv",
                        "reason": f"the import file is not valid UTF-8: {exc}",
                    }
                ]
            },
        )
    snapshot = _pinned(session, snapshot_id, term_id, draft=get_draft(session))
    return import_csv(session, text, actor, snapshot)

"""Setup master data endpoints: draft read/write, publish and CSV import."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, File, HTTPException, UploadFile, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from campus_sat.api.deps import ActorDep, IBDep, SessionDep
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
    latest_snapshot,
    prefill,
    publish_setup,
    save_draft,
    to_publish_result,
    to_version_view,
)
from campus_sat.setup.validation import SetupDraft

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


@router.get("/draft")
def read_draft(
    session: SessionDep,
    ib: IBDep,
    actor: ActorDep,
    term_id: str | None = None,
) -> dict:
    """The stored draft; with no draft yet, an empty one pre-filled from IB."""
    require_capability(actor, Capability.SETUP_EDIT)
    if get_draft(session) is None:
        return prefill(ib, term_id).to_payload()
    return draft_payload(session)


@router.put("/draft", response_model=None)
def write_draft(body: dict, session: SessionDep, actor: ActorDep) -> dict | JSONResponse:
    """Validate and store the whole draft; nothing is saved when it is invalid."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        draft = SetupDraft.from_payload(body)
    except ValidationError as exc:
        return _unreadable(exc)
    try:
        return save_draft(session, draft, actor, latest_snapshot(session))
    except SetupRejected as exc:
        return _rejected(exc)


@router.post("/publish", response_model=PublishResult, status_code=status.HTTP_201_CREATED)
def publish(session: SessionDep, actor: ActorDep) -> PublishResult | JSONResponse:
    """Freeze the draft into a new immutable setup version."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        version = publish_setup(session, None, actor, latest_snapshot(session))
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
) -> ImportResult:
    """Load the valid rows of a CSV; report every rejected row with its reason."""
    require_capability(actor, Capability.SETUP_EDIT)
    text = csv.file.read().decode("utf-8-sig")
    return import_csv(session, text, actor, latest_snapshot(session))

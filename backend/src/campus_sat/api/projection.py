"""Projection endpoints: create a projection version, read it, override a course.

Every projection pins the snapshot and the setup version it was computed from,
and every override appends a new version rather than editing one in place.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, field_validator
from sqlalchemy.orm import Session

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.config.constraint_config import current_constraint_config
from campus_sat.db.models import SetupVersion, Snapshot
from campus_sat.projection.engine import (
    CreateProjectionResult,
    OverrideResult,
    ProjectionCourseNotFound,
    ProjectionVersionNotFound,
    ProjectionVersionView,
    create_projection_version,
    get_projection_version,
    override_projection,
    project,
    to_create_result,
    to_version_view,
)
from campus_sat.rbac.capabilities import Capability, require_capability
from campus_sat.setup.service import (
    SetupVersionNotFound,
    get_setup_version,
    latest_setup_version,
    resolve_snapshot,
)
from campus_sat.snapshots.service import SnapshotNotFound

router = APIRouter(prefix="/api", tags=["projection"])


class ProjectionRequest(BaseModel):
    """What the Registrar pins and assumes when projecting a term."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: uuid.UUID | None = None
    setup_version_id: uuid.UUID | None = None
    #: Per-course section ceiling by qualified instructors (default: derived).
    instructor_capacity: dict[str, NonNegativeInt] = Field(default_factory=dict)
    #: Per-course seats per section (default: `DEFAULT_SECTION_CAPACITY`).
    section_capacity: dict[str, PositiveInt] = Field(default_factory=dict)


class OverrideRequest(BaseModel):
    """A Registrar's per-course section override; the reason is mandatory."""

    model_config = ConfigDict(extra="forbid")

    course_id: str
    sections: NonNegativeInt
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("an override needs a reason")
        return value.strip()


def _pinned_snapshot(session: Session, term_id: str, snapshot_id: uuid.UUID | None) -> Snapshot:
    try:
        snapshot = resolve_snapshot(session, snapshot_id=snapshot_id, term_id=term_id)
    except SnapshotNotFound as exc:
        raise HTTPException(status_code=404, detail=f"unknown snapshot {snapshot_id}") from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"no snapshot for term {term_id!r}")
    if snapshot.term_id != term_id:
        raise HTTPException(
            status_code=404,
            detail=f"snapshot {snapshot.id} is not for term {term_id!r}",
        )
    return snapshot


def _pinned_setup(session: Session, setup_version_id: uuid.UUID | None) -> SetupVersion:
    if setup_version_id is not None:
        try:
            return get_setup_version(session, setup_version_id)
        except SetupVersionNotFound as exc:
            raise HTTPException(
                status_code=404, detail=f"unknown setup version {setup_version_id}"
            ) from exc
    latest = latest_setup_version(session)
    if latest is None:
        raise HTTPException(status_code=404, detail="no published setup version")
    return latest


@router.post(
    "/terms/{term_id}/projections",
    response_model=CreateProjectionResult,
    status_code=status.HTTP_201_CREATED,
)
def create_term_projection(
    term_id: str,
    session: SessionDep,
    actor: ActorDep,
    body: ProjectionRequest | None = None,
) -> CreateProjectionResult:
    """Project sections per course, pinned to a snapshot and setup version.

    `snapshot_id` defaults to the term's latest snapshot and `setup_version_id`
    to the latest published setup; the created version records both. The
    projection reads the current published constraint configuration, so the
    `section_ceiling` constraint's kind/enabled/weight governs the instructor-cap
    ceiling (no published configuration -> the hard default ceiling).
    """
    require_capability(actor, Capability.PROJECTION_OVERRIDE)
    request = body if body is not None else ProjectionRequest()
    snapshot = _pinned_snapshot(session, term_id, request.snapshot_id)
    setup = _pinned_setup(session, request.setup_version_id)
    result = project(
        snapshot,
        setup,
        instructor_capacity=request.instructor_capacity,
        section_capacity=request.section_capacity,
        config=current_constraint_config(session),
    )
    version = create_projection_version(
        session,
        term_id=term_id,
        snapshot=snapshot,
        setup=setup,
        result=result,
        actor=actor,
    )
    return to_create_result(version)


@router.post(
    "/projections/{projection_version_id}/overrides",
    response_model=OverrideResult,
    status_code=status.HTTP_201_CREATED,
)
def override_projection_route(
    projection_version_id: uuid.UUID,
    body: OverrideRequest,
    session: SessionDep,
    actor: ActorDep,
) -> OverrideResult:
    """Override one course's sections; creates a new version referencing this one."""
    require_capability(actor, Capability.PROJECTION_OVERRIDE)
    try:
        version = override_projection(
            session,
            projection_version_id,
            course_id=body.course_id,
            sections=body.sections,
            reason=body.reason,
            actor=actor,
        )
    except ProjectionVersionNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown projection version {projection_version_id}"
        ) from exc
    except ProjectionCourseNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return OverrideResult(projection_version_id_new=version.id)


@router.get("/projections/{projection_version_id}", response_model=ProjectionVersionView)
def read_projection(
    projection_version_id: uuid.UUID, session: SessionDep
) -> ProjectionVersionView:
    """One projection version, exactly as it was frozen, with its assumptions.

    A frozen projection is reviewable as-is: reading one takes no capability and
    no actor (creating or overriding one does).
    """
    try:
        version = get_projection_version(session, projection_version_id)
    except ProjectionVersionNotFound as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown projection version {projection_version_id}"
        ) from exc
    return to_version_view(version)

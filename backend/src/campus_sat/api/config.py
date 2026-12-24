"""Institute configuration endpoints: constraint configuration and weight profiles.

- `GET /api/config/constraints` - the draft being edited, the current published
  version and the version history (`constraints`, `current`, `versions`).
- `PUT /api/config/constraints` - validate and store the whole draft; nothing is
  saved when the configuration is invalid (`422 {"errors": [...]}`).
- `POST /api/config/constraints/publish` - freeze the draft into a new immutable,
  effective-dated, audited version (`CONSTRAINT_CONFIG_PUBLISHED`).
- `GET /api/config/weight-profiles` - the effective weight-profile set (the
  built-in defaults until one is saved).
- `PUT /api/config/weight-profiles` - validate and save the set as a new version
  (`WEIGHT_PROFILES_UPDATED`).

Editing configuration is a Registrar action (`SETUP_EDIT`), the same capability
that guards the one-time setup master data.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from campus_sat.api.deps import ActorDep, SessionDep
from campus_sat.config.constraint_config import (
    ConstraintConfigRejected,
    ConstraintConfigVersionView,
    ConstraintConfigView,
    ConstraintDef,
    constraint_config_draft,
    constraint_config_version_row,
    constraint_config_view,
    publish_constraint_config,
    save_constraint_config_draft,
    to_version_view,
)
from campus_sat.config.weight_profiles import (
    WeightProfile,
    WeightProfileRejected,
    WeightProfilesView,
    current_weight_profiles_view,
    save_weight_profiles,
)
from campus_sat.rbac.capabilities import Capability, require_capability

router = APIRouter(prefix="/api/config", tags=["config"])

#: The 422 body for a configuration rejected by its own validation rules.
_STATUS_UNPROCESSABLE = status.HTTP_422_UNPROCESSABLE_CONTENT


class ConstraintConfigDraftRequest(BaseModel):
    """The constraint draft being saved: the whole taxonomy, every key once."""

    model_config = ConfigDict(extra="forbid")

    constraints: list[ConstraintDef]


class WeightProfilesRequest(BaseModel):
    """The weight-profile set being saved (replaces the previous set)."""

    model_config = ConfigDict(extra="forbid")

    profiles: list[WeightProfile]


def _rejected(errors) -> JSONResponse:
    """422 body: every reason the configuration was rejected."""
    return JSONResponse(
        status_code=_STATUS_UNPROCESSABLE,
        content={"errors": [error.model_dump() for error in errors]},
    )


@router.get("/constraints", response_model=ConstraintConfigView)
def read_constraints(session: SessionDep, actor: ActorDep) -> ConstraintConfigView:
    """The draft being edited, the current published version and the history."""
    require_capability(actor, Capability.SETUP_EDIT)
    return constraint_config_view(session)


@router.put("/constraints", response_model=None)
def write_constraints(
    body: ConstraintConfigDraftRequest, session: SessionDep, actor: ActorDep
) -> ConstraintConfigView | JSONResponse:
    """Validate and store the whole constraint draft; nothing is saved when invalid."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        save_constraint_config_draft(session, body.constraints, actor)
    except ConstraintConfigRejected as exc:
        return _rejected(exc.errors)
    return constraint_config_view(session)


@router.post(
    "/constraints/publish",
    response_model=ConstraintConfigVersionView,
    status_code=status.HTTP_201_CREATED,
)
def publish_constraints(
    session: SessionDep, actor: ActorDep
) -> ConstraintConfigVersionView | JSONResponse:
    """Freeze the stored draft (or the default taxonomy) into a new immutable version."""
    require_capability(actor, Capability.SETUP_EDIT)
    definitions = constraint_config_draft(session)
    try:
        published = publish_constraint_config(session, definitions, actor)
    except ConstraintConfigRejected as exc:
        return _rejected(exc.errors)
    # The row just published, not the version in force: a future-dated version
    # is recorded now and only becomes current on its effective date.
    row = (
        constraint_config_version_row(session, published.version_id)
        if published.version_id is not None
        else None
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="the published constraint configuration version was not stored",
        )
    return to_version_view(row)


@router.get("/weight-profiles", response_model=WeightProfilesView)
def read_weight_profiles(session: SessionDep, actor: ActorDep) -> WeightProfilesView:
    """The effective weight-profile set (built-in defaults until one is saved)."""
    require_capability(actor, Capability.SETUP_EDIT)
    return current_weight_profiles_view(session)


@router.put("/weight-profiles", response_model=None)
def write_weight_profiles(
    body: WeightProfilesRequest, session: SessionDep, actor: ActorDep
) -> WeightProfilesView | JSONResponse:
    """Validate and save the whole weight-profile set as a new immutable version."""
    require_capability(actor, Capability.SETUP_EDIT)
    try:
        return save_weight_profiles(session, body.profiles, actor)
    except WeightProfileRejected as exc:
        return _rejected(exc.errors)

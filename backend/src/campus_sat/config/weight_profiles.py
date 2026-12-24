"""Named weight profiles: the institute's editable soft-objective weight sets.

Each profile is a separate solver pass over the same snapshot (PRD §9.5), so
the Registrar compares what the term looks like under different institute
preferences. A profile carries two kinds of configuration:

- **soft-objective weights** (`OBJECTIVE_WEIGHT_KEYS`): the kernel's preference,
  spread and drift penalties. Heavier drift weights mean a schedule that moves
  students less; heavier spread weights mean a schedule that avoids consecutive
  teaching days for faculty.
- **`overload_allowed`**: whether a contact-hour overload may ever be used
  (1, the kernel default) or the contact-hour limits are hard (0). A profile
  that refuses overloads is `INFEASIBLE` on a term that can only be staffed by
  overloading an instructor, and says so in place - the comparison of the other
  profiles is not blocked.

The Phase 1 built-in profiles below are the **initial/default set**: every save
through `PUT /api/config/weight-profiles` replaces the set as a new immutable
`WeightProfileVersionRow` (audited `WEIGHT_PROFILES_UPDATED`), and the options
comparison resolves its profile ids from the latest saved version, falling back
to the built-ins when none was saved yet.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, DateTime, String, Uuid, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from campus_sat.audit.ledger import append_audit
from campus_sat.config.constraint_config import ValidationIssue
from campus_sat.db.models import Base, utcnow
from campus_sat.rbac.capabilities import Actor
from campus_sat.solver.models import ObjectiveWeights
from campus_sat.timeutil import iso_utc

#: The soft-objective weight keys a profile may set, mapped to the kernel's
#: `ObjectiveWeights` fields. They are integer-valued because the CP-SAT
#: objective is integer.
OBJECTIVE_WEIGHT_KEYS: dict[str, str] = {
    "preference": "preference",
    "spread": "spread",
    "time_shift_per_student": "time_shift_per_student",
    "day_change_per_student": "day_change_per_student",
}

#: Whether the profile tolerates a contact-hour overload (1) or makes every
#: contact-hour limit hard (0).
OVERLOAD_ALLOWED_KEY = "overload_allowed"


class UnknownWeightProfile(LookupError):
    """No built-in weight profile has that id."""


class WeightProfile(BaseModel):
    """One named weight profile: an id, a display name and its weights."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    weights: dict[str, float]

    def weight(self, key: str, default: float = 0.0) -> float:
        return self.weights.get(key, default)


def _profile(profile_id: str, name: str, weights: dict[str, float]) -> WeightProfile:
    return WeightProfile(id=profile_id, name=name, weights=dict(weights))


#: The Phase 1 built-in profiles (PRD §9.5).
BUILT_IN_PROFILES: dict[str, WeightProfile] = {
    "least-disruption": _profile(
        "least-disruption",
        "Least Student Disruption",
        {
            # Moves matter, preferences hardly: keep students where they were.
            "preference": 1,
            "spread": 1,
            "time_shift_per_student": 40,
            "day_change_per_student": 200,
            OVERLOAD_ALLOWED_KEY: 1,
        },
    ),
    "faculty-friendly": _profile(
        "faculty-friendly",
        "Faculty-Friendly",
        {
            # Faculty time preferences and spread outweigh student movement, and
            # no instructor is ever pushed past their contact-hour limit.
            "preference": 50,
            "spread": 50,
            "time_shift_per_student": 5,
            "day_change_per_student": 2,
            OVERLOAD_ALLOWED_KEY: 0,
        },
    ),
    "balanced": _profile(
        "balanced",
        "Balanced",
        {
            "preference": 10,
            "spread": 10,
            "time_shift_per_student": 20,
            "day_change_per_student": 100,
            OVERLOAD_ALLOWED_KEY: 1,
        },
    ),
}

#: The profiles an options request names when it names none.
DEFAULT_PROFILE_IDS: tuple[str, ...] = ("least-disruption", "faculty-friendly")


def get_weight_profile(
    profile_id: str, profiles: Mapping[str, WeightProfile] | None = None
) -> WeightProfile:
    """The profile with that id from `profiles` (default: the built-ins).

    Raises `UnknownWeightProfile` when no profile has that id.
    """
    available = BUILT_IN_PROFILES if profiles is None else profiles
    profile = available.get(profile_id)
    if profile is None:
        known = ", ".join(sorted(available))
        raise UnknownWeightProfile(
            f"unknown weight profile {profile_id!r} (configured profiles: {known})"
        )
    return profile


def _whole_number(profile: WeightProfile, key: str, value: float) -> int:
    """A weight as the integer the kernel's objective needs, with validation."""
    if value < 0:
        raise ValueError(f"weight profile {profile.id!r}: {key} must not be negative")
    rounded = int(value)
    if rounded != value:
        raise ValueError(
            f"weight profile {profile.id!r}: {key} must be a whole number, got {value!r}"
        )
    return rounded


def objective_weights(profile: WeightProfile) -> ObjectiveWeights:
    """The kernel weights a profile sets; unset keys take the kernel's defaults."""
    unknown = set(profile.weights) - set(OBJECTIVE_WEIGHT_KEYS) - {OVERLOAD_ALLOWED_KEY}
    if unknown:
        raise ValueError(
            f"weight profile {profile.id!r} sets unknown weights: {sorted(unknown)}"
        )
    defaults = ObjectiveWeights()
    values = {
        field: _whole_number(profile, key, profile.weights[key])
        for key, field in OBJECTIVE_WEIGHT_KEYS.items()
        if key in profile.weights
    }
    return defaults.model_copy(update=values)


def allows_overload(profile: WeightProfile) -> bool:
    """Whether the profile lets a solve exceed a contact-hour limit at a penalty.

    `overload_allowed` defaults to 1 (the kernel's own default); 0 makes every
    contact-hour limit hard, so a term that needs an overload is infeasible for
    this profile.
    """
    allowed = _whole_number(
        profile, OVERLOAD_ALLOWED_KEY, profile.weight(OVERLOAD_ALLOWED_KEY, 1)
    )
    return bool(allowed)


# --- validation ---------------------------------------------------------------------


class WeightProfileRejected(ValueError):
    """The weight-profile set failed validation; `errors` says why."""

    def __init__(self, errors: list[ValidationIssue]) -> None:
        self.errors = errors
        super().__init__("; ".join(error.reason for error in errors))


def validate_weight_profiles(profiles: Sequence[WeightProfile]) -> list[ValidationIssue]:
    """Every reason `profiles` is not a valid weight-profile set. Empty = valid."""
    issues: list[ValidationIssue] = []
    if not profiles:
        issues.append(
            ValidationIssue(
                path="profiles", reason="at least one weight profile is required"
            )
        )
    seen: set[str] = set()
    for profile in profiles:
        path = f"profiles.{profile.id}"
        if not profile.id.strip():
            issues.append(ValidationIssue(path=path, reason="a weight profile id is required"))
            continue
        if profile.id in seen:
            issues.append(
                ValidationIssue(
                    path=path, reason=f"weight profile {profile.id!r} is defined twice"
                )
            )
            continue
        seen.add(profile.id)
        if not profile.name.strip():
            issues.append(
                ValidationIssue(
                    path=path, reason=f"weight profile {profile.id!r} has no display name"
                )
            )
        for key, value in profile.weights.items():
            if key not in OBJECTIVE_WEIGHT_KEYS and key != OVERLOAD_ALLOWED_KEY:
                issues.append(
                    ValidationIssue(
                        path=f"{path}.{key}",
                        reason=f"weight profile {profile.id!r} sets unknown weight {key!r}",
                    )
                )
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                issues.append(
                    ValidationIssue(
                        path=f"{path}.{key}",
                        reason=f"weight profile {profile.id!r}: {key} must be a number",
                    )
                )
                continue
            if value < 0:
                issues.append(
                    ValidationIssue(
                        path=f"{path}.{key}",
                        reason=f"weight profile {profile.id!r}: {key} must not be negative",
                    )
                )
                continue
            if int(value) != value:
                issues.append(
                    ValidationIssue(
                        path=f"{path}.{key}",
                        reason=(
                            f"weight profile {profile.id!r}: {key} must be a whole number, "
                            f"got {value!r}"
                        ),
                    )
                )
            elif key == OVERLOAD_ALLOWED_KEY and int(value) not in (0, 1):
                issues.append(
                    ValidationIssue(
                        path=f"{path}.{key}",
                        reason=(
                            f"weight profile {profile.id!r}: overload_allowed must be 0 or 1"
                        ),
                    )
                )
    return issues


# --- persistence: immutable versions --------------------------------------------------


class WeightProfileVersionRow(Base):
    """A saved weight-profile set: immutable once written, only inserted.

    The Phase 1 built-ins are the default whenever no row exists; each save
    appends a new version so the options comparison always reads one frozen set.
    """

    __tablename__ = "weight_profile_versions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(unique=True, nullable=False, index=True)
    profiles: Mapped[list] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)


class WeightProfilesView(BaseModel):
    """The weight-profile editor's view: the current set, its version and author."""

    model_config = ConfigDict(frozen=True)

    version: int | None = None
    updated_at: str | None = None
    updated_by: str | None = None
    profiles: list[WeightProfile]


def _dump(profiles: Sequence[WeightProfile]) -> list[dict]:
    return [profile.model_dump(mode="json") for profile in profiles]


def _load(rows: Sequence[dict]) -> list[WeightProfile]:
    return [WeightProfile.model_validate(row) for row in rows]


def current_weight_profile_version(session: Session) -> WeightProfileVersionRow | None:
    return session.scalar(
        select(WeightProfileVersionRow)
        .order_by(WeightProfileVersionRow.version.desc())
        .limit(1)
    )


def current_weight_profiles(session: Session) -> dict[str, WeightProfile]:
    """The effective profile set keyed by id: the latest save, else the built-ins."""
    row = current_weight_profile_version(session)
    if row is None:
        return dict(BUILT_IN_PROFILES)
    return {profile.id: profile for profile in _load(row.profiles)}


def current_weight_profiles_view(session: Session) -> WeightProfilesView:
    row = current_weight_profile_version(session)
    if row is None:
        return WeightProfilesView(profiles=list(BUILT_IN_PROFILES.values()))
    return WeightProfilesView(
        version=row.version,
        updated_at=iso_utc(row.updated_at),
        updated_by=row.updated_by,
        profiles=_load(row.profiles),
    )


def save_weight_profiles(
    session: Session, profiles: Sequence[WeightProfile], actor: Actor
) -> WeightProfilesView:
    """Validate and store the set as a new immutable version; audit the before/after."""
    stored = list(profiles)
    issues = validate_weight_profiles(stored)
    if issues:
        raise WeightProfileRejected(issues)

    before = current_weight_profiles_view(session)
    latest = current_weight_profile_version(session)
    row = WeightProfileVersionRow(
        id=uuid.uuid4(),
        version=(latest.version + 1) if latest else 1,
        profiles=_dump(stored),
        updated_by=actor.actor_id,
    )
    session.add(row)
    session.flush()
    append_audit(
        session,
        actor=actor,
        action="WEIGHT_PROFILES_UPDATED",
        entity="weight_profile_config",
        entity_id=str(row.id),
        before={"version": before.version, "profiles": _dump(before.profiles)},
        after={"version": row.version, "profiles": _dump(stored)},
    )
    session.commit()
    return WeightProfilesView(
        version=row.version,
        updated_at=iso_utc(row.updated_at),
        updated_by=row.updated_by,
        profiles=stored,
    )

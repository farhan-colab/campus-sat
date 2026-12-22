"""Named weight profiles: the Phase 1 built-ins the options comparison runs.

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

Profiles are configuration data (PRD P3); Task 10 moves them into the versioned,
effective-dated institute configuration edited through
`GET/PUT /api/config/weight-profiles`.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from campus_sat.solver.models import ObjectiveWeights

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

    model_config = ConfigDict(frozen=True)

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


def get_weight_profile(profile_id: str) -> WeightProfile:
    """The built-in profile with that id; `UnknownWeightProfile` when there is none."""
    profile = BUILT_IN_PROFILES.get(profile_id)
    if profile is None:
        known = ", ".join(sorted(BUILT_IN_PROFILES))
        raise UnknownWeightProfile(
            f"unknown weight profile {profile_id!r} (built-in profiles: {known})"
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
    return bool(_whole_number(profile, OVERLOAD_ALLOWED_KEY, profile.weight(OVERLOAD_ALLOWED_KEY, 1)))

"""Institute configuration: weight profiles (named soft-objective weight sets).

A weight profile is a named set of solver weights (PRD §9.5): the options
comparison runs the re-optimisation once per profile over the same snapshot, so
the Registrar sees how the term would be scheduled under each institute
preference. Profiles are configuration data, not code: the Phase 1 built-ins
live here and Task 10 turns them into an editable, versioned configuration.
"""

from .weight_profiles import (
    BUILT_IN_PROFILES,
    DEFAULT_PROFILE_IDS,
    OBJECTIVE_WEIGHT_KEYS,
    OVERLOAD_ALLOWED_KEY,
    WeightProfile,
    UnknownWeightProfile,
    allows_overload,
    get_weight_profile,
    objective_weights,
)

__all__ = [
    "BUILT_IN_PROFILES",
    "DEFAULT_PROFILE_IDS",
    "OBJECTIVE_WEIGHT_KEYS",
    "OVERLOAD_ALLOWED_KEY",
    "WeightProfile",
    "UnknownWeightProfile",
    "allows_overload",
    "get_weight_profile",
    "objective_weights",
]

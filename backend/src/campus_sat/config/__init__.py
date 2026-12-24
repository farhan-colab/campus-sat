"""Institute configuration: constraint configuration and weight profiles.

Every institute-specific rule the solver reads is configuration (PRD P3):
`constraint_config` freezes the per-constraint taxonomy (hard/soft, weight,
enabled, parameters, effective dates) into immutable audited versions, and
`weight_profiles` holds the named soft-objective weight sets the options
comparison runs.
"""

from .constraint_config import (
    TAXONOMY_KEYS,
    ConstraintConfig,
    ConstraintConfigNotFound,
    ConstraintConfigRejected,
    ConstraintConfigVersionRow,
    ConstraintDef,
    ValidationIssue,
    constraint_audit_map,
    constraint_config_draft,
    constraint_config_view,
    current_constraint_config,
    current_constraint_config_version_id,
    default_constraints,
    get_constraint_config,
    publish_constraint_config,
    save_constraint_config_draft,
    term_grid_parameters,
    validate_constraints,
)
from .weight_profiles import (
    BUILT_IN_PROFILES,
    DEFAULT_PROFILE_IDS,
    OBJECTIVE_WEIGHT_KEYS,
    OVERLOAD_ALLOWED_KEY,
    UnknownWeightProfile,
    WeightProfile,
    WeightProfileRejected,
    WeightProfilesView,
    allows_overload,
    current_weight_profiles,
    current_weight_profiles_view,
    get_weight_profile,
    objective_weights,
    save_weight_profiles,
)

__all__ = [
    "BUILT_IN_PROFILES",
    "TAXONOMY_KEYS",
    "ConstraintConfig",
    "ConstraintConfigNotFound",
    "ConstraintConfigRejected",
    "ConstraintConfigVersionRow",
    "ConstraintDef",
    "DEFAULT_PROFILE_IDS",
    "OBJECTIVE_WEIGHT_KEYS",
    "OVERLOAD_ALLOWED_KEY",
    "UnknownWeightProfile",
    "ValidationIssue",
    "WeightProfile",
    "WeightProfileRejected",
    "WeightProfilesView",
    "allows_overload",
    "constraint_audit_map",
    "constraint_config_draft",
    "constraint_config_view",
    "current_constraint_config",
    "current_constraint_config_version_id",
    "current_weight_profiles",
    "current_weight_profiles_view",
    "default_constraints",
    "get_constraint_config",
    "get_weight_profile",
    "objective_weights",
    "publish_constraint_config",
    "save_constraint_config_draft",
    "save_weight_profiles",
    "term_grid_parameters",
    "validate_constraints",
]


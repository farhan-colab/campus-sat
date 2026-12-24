"""The acceptance replay report: criteria, measurements, effort, gaps, budget.

Every value here is read from a real run of the Phase 1 chain: the five
acceptance criteria from the outputs the chain produced, the measurements from
the solver's own `SolveMetrics`, the effort from a supplied manual baseline and
the budget recommendation from those measurements. Nothing is prose and nothing
is filled in for a missing input: a criterion blocked on missing real data is
`None` (never faked to a pass) and `signoff_ready` is true only for a real
dataset with a manual baseline whose criteria all pass.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from campus_sat.solver.models import SolveMetrics

#: The five acceptance criteria, in the exact order the report lists them.
CRITERIA_NAMES: tuple[str, ...] = (
    "hard_violations",
    "demand_matched",
    "no_silent_overloads",
    "registrar_effort",
    "accepted_without_manual_edits",
)

#: The institute scales the budget recommendation names, in sections per term.
INSTITUTE_SCALES: dict[str, int] = {"small": 50, "medium": 200, "large": 600}

#: The dataset sources a replay can name: `fixture` is synthetic test data and
#: can never produce a go/no-go; `real` is a real term extract.
DATA_SOURCE_FIXTURE = "fixture"
DATA_SOURCE_REAL = "real"

#: How serious a hand edit's solver gap is (read from the local re-solve).
GAP_SEVERITY_HIGH = "high"
GAP_SEVERITY_MEDIUM = "medium"
GAP_SEVERITY_LOW = "low"


class CriterionResult(BaseModel):
    """One acceptance criterion: its verdict and the evidence it was read from.

    `passed` is `True`/`False` when the criterion was measured, and `None` when
    it is blocked on missing real data - a blocked criterion is never reported
    as a pass.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    passed: bool | None
    evidence: str


class JobMeasurement(BaseModel):
    """One measured solver run: how long it took and the quality it reached.

    `runtime_seconds` and `proven_optimal` are the run's measurement (the
    kernel's `measurement=True` run: single worker, fixed seed, no time limit,
    so the runtime is the time to the proven optimum); `sections` is the term
    size the run solved, which is what the budget recommendation scales by.
    """

    model_config = ConfigDict(frozen=True)

    #: Which run this measured: `provisional_solve`, `reoptimisation`, or
    #: `profile:<id>` for one weight-profile pass.
    job: str
    sections: int
    runtime_seconds: float
    proven_optimal: bool | None
    hard_violations: int
    soft_penalty: float


class EffortComparison(BaseModel):
    """The replay's measured solver effort against the Registrar's manual baseline.

    `baseline_minutes` is the supplied manual baseline (the Registrar's time
    building the same term by hand); `replay_seconds` is the total measured
    solver runtime of the replay's runs; `saved_minutes` is what the replay
    saves against that baseline, and `saved_fraction` is the share of it saved.
    """

    model_config = ConfigDict(frozen=True)

    baseline_minutes: float
    replay_seconds: float
    replay_minutes: float
    saved_minutes: float
    saved_fraction: float


class GapRecord(BaseModel):
    """One manual edit captured as a solver gap: scenario, severity, human action.

    `scenario` is the input scenario the solver was given when the human took
    over, `severity` how serious the edit is for the solver's own check (see
    `gap_severity`), and `human_action` what the human changed. `gap_log_id`
    names the persisted `SolverGapRecord` the replay wrote through the exception
    editor's gap log.
    """

    model_config = ConfigDict(frozen=True)

    scenario: dict
    severity: str
    human_action: dict = Field(default_factory=dict)
    gap_log_id: uuid.UUID | None = None


class ReplayReport(BaseModel):
    """One replay run's acceptance report: criteria, measurements and gaps.

    `quality_by_profile` is the measured `SolveMetrics` of each weight profile's
    measurement run, `time_to_optimal` the measurements behind it,
    `budget_recommendation` the per-institute-scale solver budget derived from
    those measurements, `solver_gaps` every manual edit captured as a gap, and
    `effort` the comparison against a supplied manual baseline (`None` when no
    baseline was provided, so `registrar_effort` is blocked).
    """

    model_config = ConfigDict(frozen=True)

    term_id: str
    data_source: str
    criteria: list[CriterionResult]
    time_to_optimal: list[JobMeasurement]
    quality_by_profile: dict[str, SolveMetrics]
    effort: EffortComparison | None = None
    solver_gaps: list[GapRecord] = Field(default_factory=list)
    budget_recommendation: dict[str, int] = Field(default_factory=dict)
    signoff_ready: bool = False


# --- derivations from the measured runs ---------------------------------------------


def derive_budget_recommendation(measurements: Sequence[JobMeasurement]) -> dict[str, int]:
    """Per-institute-scale solver budgets (seconds per run) from measured runs.

    Each measured run says how many sections it solved and how long it took; the
    worst measured seconds per section is scaled to each institute scale
    (sections per term) and rounded up to whole seconds, never below one. Only
    real measurements feed it: no usable measurement yields no recommendation.
    """
    rates = [
        measurement.runtime_seconds / measurement.sections
        for measurement in measurements
        if measurement.sections > 0 and measurement.runtime_seconds > 0
    ]
    if not rates:
        return {}
    seconds_per_section = max(rates)
    return {
        scale: max(1, math.ceil(seconds_per_section * sections))
        for scale, sections in INSTITUTE_SCALES.items()
    }


def gap_severity(solver: Mapping) -> str:
    """How serious a hand edit's solver gap is, read from the local re-solve.

    `high` when the edited schedule is not hard feasible for the kernel's own
    local check, `medium` when it is feasible but carries overloads, unplaced
    sections or unresolved override exceptions, and `low` otherwise.
    """
    if solver.get("hard_feasible") is False:
        return GAP_SEVERITY_HIGH
    if solver.get("overloads") or solver.get("unmet") or solver.get("exceptions"):
        return GAP_SEVERITY_MEDIUM
    return GAP_SEVERITY_LOW

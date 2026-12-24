"""The acceptance replay report: criteria, measurements, effort, gaps, budget.

Every value here is read from a real run of the Phase 1 chain: the five
acceptance criteria from the outputs the chain produced, the measurements from
the solver's own `SolveMetrics`, the effort from a supplied manual baseline and
the budget recommendation from those measurements. Nothing is prose and nothing
is filled in for a missing input: a criterion blocked on missing real data is
`None` (never faked to a pass) and `signoff_ready` is true only for a dataset the
replay verified as real (see `campus_sat.replay.pipeline.data_source_verdict`)
with a manual baseline whose criteria all pass. `signoff_blocked` says why a
run is not ready whenever `signoff_ready` is false.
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


class ProvenanceRecord(BaseModel):
    """The extract attestation a real dataset carried, as the report discloses it.

    `source`, `extracted_at` and `extracted_by` say who took the extract and
    when; `content_sha256` is the digest of the dataset's canonical content the
    attestation was verified against.
    """

    model_config = ConfigDict(frozen=True)

    source: str
    extracted_at: str
    extracted_by: str
    content_sha256: str


class ReplayReport(BaseModel):
    """One replay run's acceptance report: criteria, measurements and gaps.

    `quality_by_profile` is the measured `SolveMetrics` of each weight profile's
    measurement run, `time_to_optimal` the measurements behind it,
    `budget_recommendation` the per-institute-scale solver budget derived from
    those measurements (with `budget_driver` naming the measured run that set
    each scale), `solver_gaps` every manual edit captured as a gap, and
    `effort` the comparison against a supplied manual baseline (`None` when no
    baseline was provided, so `registrar_effort` is blocked).

    Data provenance: `label` is the dataset's own free label (surfaced here and
    in the audit entry), `declared_data_source` what the uploader wrote,
    `data_source` what the replay *verified* the dataset to be (`real` only for
    a real extract attested against a content digest that is not the synthetic
    fixture's), `dataset_sha256` the dataset's content digest, `provenance` the
    attestation it was verified against, and `signoff_blocked` why the run is
    not `signoff_ready` (`None` when it is).
    """

    model_config = ConfigDict(frozen=True)

    term_id: str
    data_source: str
    declared_data_source: str = DATA_SOURCE_FIXTURE
    label: str | None = None
    dataset_sha256: str = ""
    provenance: ProvenanceRecord | None = None
    criteria: list[CriterionResult]
    time_to_optimal: list[JobMeasurement]
    quality_by_profile: dict[str, SolveMetrics]
    effort: EffortComparison | None = None
    solver_gaps: list[GapRecord] = Field(default_factory=list)
    budget_recommendation: dict[str, int] = Field(default_factory=dict)
    #: Institute scale -> the measured run whose seconds/section set that scale.
    budget_driver: dict[str, str] = Field(default_factory=dict)
    #: The throwaway warm-up solve's runtime before the measured runs started.
    warmup_seconds: float | None = None
    signoff_ready: bool = False
    signoff_blocked: str | None = None


# --- derivations from the measured runs ---------------------------------------------


def _usable_measurements(
    measurements: Sequence[JobMeasurement],
) -> list[JobMeasurement]:
    """The measurements a budget can be derived from: solved sections, timed."""
    return [
        measurement
        for measurement in measurements
        if measurement.sections > 0 and measurement.runtime_seconds > 0
    ]


def _seconds_per_section(measurement: JobMeasurement) -> float:
    return measurement.runtime_seconds / measurement.sections


def derive_budget_recommendation(measurements: Sequence[JobMeasurement]) -> dict[str, int]:
    """Per-institute-scale solver budgets (seconds per run) from measured runs.

    Each measured run says how many sections it solved and how long it took; the
    worst measured seconds per section is scaled to each institute scale
    (sections per term) and rounded up to whole seconds, never below one. Only
    real measurements feed it: no usable measurement yields no recommendation.
    """
    usable = _usable_measurements(measurements)
    if not usable:
        return {}
    seconds_per_section = max(_seconds_per_section(measurement) for measurement in usable)
    return {
        scale: max(1, math.ceil(seconds_per_section * sections))
        for scale, sections in INSTITUTE_SCALES.items()
    }


def budget_drivers(measurements: Sequence[JobMeasurement]) -> dict[str, str]:
    """Institute scale -> the measured run whose seconds/section sized that scale.

    The recommendation is the worst measured seconds per section scaled, so one
    measured run drives every scale; naming it per scale says which run a budget
    figure came from.
    """
    usable = _usable_measurements(measurements)
    if not usable:
        return {}
    driver = max(usable, key=_seconds_per_section)
    return {scale: driver.job for scale in INSTITUTE_SCALES}


def gap_severity(solver: Mapping) -> str:
    """How serious a hand edit's solver gap is, read from the local re-solve.

    `high` when the edited schedule is not hard feasible for the kernel's own
    local check, `medium` when it is feasible but carries overloads, unplaced
    sections or *unresolved* Registrar-override exceptions, and `low` otherwise.
    An override pair the kernel resolved is a checked, clear pair: only the
    pairs left for the Registrar's decision make an edit a medium gap.
    """
    if solver.get("hard_feasible") is False:
        return GAP_SEVERITY_HIGH
    unresolved = [
        exception
        for exception in solver.get("exceptions") or ()
        if isinstance(exception, Mapping) and not exception.get("resolved", True)
    ]
    if solver.get("overloads") or solver.get("unmet") or unresolved:
        return GAP_SEVERITY_MEDIUM
    return GAP_SEVERITY_LOW

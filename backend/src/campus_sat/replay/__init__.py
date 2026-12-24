"""Acceptance replay: run the whole Phase 1 chain on a term dataset, report it.

`run_replay(session, ib, term_dataset, manual_baseline, actor)` runs projection
-> provisional solve -> enrolment snapshot -> re-optimisation -> options ->
approval -> fake export and returns the `ReplayReport`: the five acceptance
criteria, the solver measurements, the per-profile quality, the effort against
a manual baseline, the manual edits captured as solver gaps, the derived budget
recommendation and whether the run is fit for final sign-off (only real data
with a manual baseline can be).
"""

from campus_sat.replay.pipeline import (
    ManualBaseline,
    ReplayDataset,
    ReplayFailed,
    ReplayRun,
    ReplayRunStatus,
    run_replay,
)
from campus_sat.replay.report import (
    CRITERIA_NAMES,
    CriterionResult,
    EffortComparison,
    GapRecord,
    JobMeasurement,
    ReplayReport,
)

__all__ = [
    "CRITERIA_NAMES",
    "CriterionResult",
    "EffortComparison",
    "GapRecord",
    "JobMeasurement",
    "ManualBaseline",
    "ReplayDataset",
    "ReplayFailed",
    "ReplayReport",
    "ReplayRun",
    "ReplayRunStatus",
    "run_replay",
]

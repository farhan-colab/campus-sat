"""CP-SAT solver kernel: `SolveInput` in, schedule + metrics (+ diagnostic) out.

Pure kernel: no database, no HTTP, no PeopleSoft. It guarantees:

- **Hard constraints** (room eligibility and capacity, room and faculty
  no-overlap, faculty qualification and unavailability, section exactly one
  placement, linked components sharing a cohort slot, enrolled-student
  no-clash, the term grid, the drift rules) hold on every schedule returned as
  FEASIBLE. The schedule is re-verified independently before it is returned, so
  `hard_violations` is always 0.
- **Contact-hour limits** are soft at a high, lexicographically protected
  penalty: zero overload beats every other consideration, so an overload is
  flagged only when no feasible alternative exists.
- **Registrar-override enrollment exceptions** are decision variables: a pair
  of sections one student holds that includes a Registrar-override section may
  clash at a high penalty, and the kernel reports every such pair resolved or
  unresolved. A clash is never silently accepted as valid, and never makes the
  term infeasible on its own.
- **Drift** against the schedule the input replaces (`drift_reference`) is
  hard where the institute forbids it and soft where it is permitted: a section
  keeps its teaching days unless the Registrar listed it in
  `allow_day_changes_for`, its start time moves at most `drift_window_minutes`
  inside the same day, and room and faculty changes are free. What moved is
  reported in `metrics.drift` and penalised per moved section, weighted by the
  students enrolled in it.
- **Infeasibility** yields a diagnostic, never a broken schedule: a
  minimal-relaxation pass names the conflicting constraint families and the
  courses they touch.
- **Weights** are configuration: `solve(inp, config)` reads the institute's
  `ConstraintConfig` for every constraint - whether it is on, hard or soft,
  what a violation costs and its parameters (the drift window among them), so
  no constraint status or weight is hardcoded. Absent a configuration the
  frozen default taxonomy applies (`config.constraint_config.default_constraints`),
  and a solve with no configuration behaves exactly as Phase 1 always did. A
  `SolveInput.weights` (a named weight profile's numbers) replaces the
  configured soft-objective weights for that one solve; the configured on/off
  and hard/soft status still apply. The faculty-preference component of the
  blended score is reported on its own as `SolveMetrics.preference_violations`.

Modelling: one boolean `x[section, room, faculty, day_slot]` per candidate
placement (a section's `meetings_per_week` days share one start/end time).
"""

from __future__ import annotations

import itertools
import math
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ortools.sat.python import cp_model

from campus_sat.config.constraint_config import (
    ConstraintConfig,
    ConstraintDef,
    default_constraints,
)
from campus_sat.solver.models import (
    ComponentLink,
    Diagnostic,
    DriftKind,
    DriftSummary,
    Faculty,
    ObjectiveWeights,
    Overload,
    OverrideException,
    Placement,
    SectionRequirement,
    SolveInput,
    SolveMetrics,
    SolveOutput,
    TermGrid,
    Unmet,
    drift_kind,
)

# --- configuration -------------------------------------------------------------

#: The Phase 1 default soft-objective weights, kept here as the documented
#: defaults `constraint_config.default_constraints()` also carries and as the
#: `ObjectiveWeights` defaults a weight profile starts from. What a solve is
#: actually scored with comes from its `ConstraintConfig` (or a weight profile's
#: `SolveInput.weights`), never from these constants: they are read only as the
#: fallback a missing configuration value names.
DEFAULT_WEIGHTS = ObjectiveWeights()
PREFERENCE_WEIGHT = DEFAULT_WEIGHTS.preference  # per meeting on a non-preferred day
SPREAD_WEIGHT = DEFAULT_WEIGHTS.spread  # per pair of consecutive teaching days
#: Drift weights, per student enrolled in the moved section (the penalty is the
#: moved section's weight x its students). A changed teaching day outweighs a
#: same-day start-time move; neither outweighs an unresolved override clash.
TIME_SHIFT_WEIGHT_PER_STUDENT = DEFAULT_WEIGHTS.time_shift_per_student
DAY_CHANGE_WEIGHT_PER_STUDENT = DEFAULT_WEIGHTS.day_change_per_student
#: Reported soft penalty of one Registrar-override pair left clashing, and the
#: documented default of one overloaded hour (the `contact_hour_limit` weight).
#: Both are lexicographically protected in the objective.
OVERRIDE_CLASH_PENALTY = 1_000_000.0
OVERLOAD_PENALTY_PER_HOUR = 1000.0  # default reported penalty per overloaded hour

# --- constraint families, named as the diagnostic reports them ---------------

SECTION_EXACTLY_ONE = "section_exactly_one"
ROOM_ELIGIBILITY = "room_eligibility"
ROOM_CAPACITY = "room_capacity"
ROOM_NO_OVERLAP = "room_no_overlap"
FACULTY_QUALIFICATION = "faculty_qualification"
FACULTY_NO_OVERLAP = "faculty_no_overlap"
FACULTY_UNAVAILABILITY = "faculty_unavailability"
COMPONENT_LINK = "component_link"
STUDENT_NO_CLASH = "student_no_clash"
FACULTY_TIME_PREFERENCE = "faculty_time_preference"
TIME_SPREAD = "time_spread"
DRIFT_RULES = "drift_rules"
TERM_GRID = "term_grid"
CONTACT_HOURS = "contact_hours"

#: Families the diagnostic may relax, in a fixed order so the diagnostic is
#: deterministic. `CONTACT_HOURS` is the overload allowance: relaxing it lets
#: limits be exceeded, which only matters when `SolveInput.allow_overload` is
#: False. `DRIFT_RULES` relaxes the no-day-change rule and the drift window, so
#: a reference day the term grid no longer allows is named as the conflict.
#: `FACULTY_TIME_PREFERENCE` and `TIME_SPREAD` are relaxable because the
#: configuration may run them hard (candidate exclusion); relaxing them drops
#: that exclusion so a term they alone block is diagnosed as them.
#: `SECTION_EXACTLY_ONE` is never relaxed: dropping sections is not a
#: relaxation, it is not solving the term.
RELAXABLE_FAMILIES: tuple[str, ...] = (
    TERM_GRID,
    ROOM_ELIGIBILITY,
    ROOM_CAPACITY,
    FACULTY_QUALIFICATION,
    FACULTY_UNAVAILABILITY,
    FACULTY_NO_OVERLAP,
    ROOM_NO_OVERLAP,
    COMPONENT_LINK,
    STUDENT_NO_CLASH,
    FACULTY_TIME_PREFERENCE,
    TIME_SPREAD,
    DRIFT_RULES,
    CONTACT_HOURS,
)

Relaxed = frozenset[str]

# --- constraint configuration keys --------------------------------------------
#
# Every kernel constraint family is governed by one configuration key of the
# frozen taxonomy (`config.constraint_config`). `room_eligibility` also carries
# the room's exclusivity (one section at a time); a room's seat capacity is
# `room_capacity`. `section_ceiling` is enforced by the projection, which reads
# its configured kind/enabled/weight (`projection.engine.project`).

ROOM_CAPACITY_CONFIG = "room_capacity"
ROOM_ELIGIBILITY_CONFIG = "room_eligibility"
FACULTY_QUALIFICATION_CONFIG = "faculty_qualification"
FACULTY_NO_DOUBLE_BOOKING_CONFIG = "faculty_no_double_booking"
FACULTY_UNAVAILABILITY_CONFIG = "faculty_unavailability"
STUDENT_NO_CLASH_CONFIG = "student_no_clash"
LECTURE_LAB_LINKAGE_CONFIG = "lecture_lab_linkage"
TERM_DATES_CONFIG = "term_dates"
FACULTY_TIME_PREFERENCE_CONFIG = "faculty_time_preference"
TIME_SPREAD_CONFIG = "time_spread"
DRIFT_CONFIG = "drift"
CONTACT_HOUR_LIMIT_CONFIG = "contact_hour_limit"

#: Kernel constraint family -> the configuration key that governs it.
FAMILY_CONFIG_KEYS: dict[str, str] = {
    ROOM_CAPACITY: ROOM_CAPACITY_CONFIG,
    ROOM_ELIGIBILITY: ROOM_ELIGIBILITY_CONFIG,
    ROOM_NO_OVERLAP: ROOM_ELIGIBILITY_CONFIG,
    FACULTY_QUALIFICATION: FACULTY_QUALIFICATION_CONFIG,
    FACULTY_NO_OVERLAP: FACULTY_NO_DOUBLE_BOOKING_CONFIG,
    FACULTY_UNAVAILABILITY: FACULTY_UNAVAILABILITY_CONFIG,
    STUDENT_NO_CLASH: STUDENT_NO_CLASH_CONFIG,
    COMPONENT_LINK: LECTURE_LAB_LINKAGE_CONFIG,
    TERM_GRID: TERM_DATES_CONFIG,
    FACULTY_TIME_PREFERENCE: FACULTY_TIME_PREFERENCE_CONFIG,
    TIME_SPREAD: TIME_SPREAD_CONFIG,
    DRIFT_RULES: DRIFT_CONFIG,
    CONTACT_HOURS: CONTACT_HOUR_LIMIT_CONFIG,
}

#: A constraint's mode as the kernel applies it: enforced hard, run soft (a
#: penalised violation) or off (not applied at all).
Hard = "hard"
Soft = "soft"
Off = "off"


class _Policy:
    """The institute's constraint configuration as the kernel reads it.

    Every constraint status, weight and parameter comes from here: the given
    `ConstraintConfig` when there is one, else the frozen default taxonomy (and
    the input's own `drift_window_minutes`). No weight or hard/soft status is
    hardcoded in the model.
    """

    def __init__(self, config: ConstraintConfig | None, inp: SolveInput) -> None:
        definitions = config.constraints if config is not None else default_constraints()
        self._defs: dict[str, ConstraintDef] = {
            definition.key: definition for definition in definitions
        }
        # A configuration that leaves a taxonomy key out still reads the default
        # for it (the published versions always carry every key; validation
        # enforces that).
        for definition in default_constraints():
            self._defs.setdefault(definition.key, definition)
        self._config = config
        self._inp = inp
        self._weights = inp.weights
        self._inp_window = inp.drift_window_minutes

    def definition(self, key: str) -> ConstraintDef:
        return self._defs[key]

    def mode(self, key: str) -> str:
        definition = self._defs.get(key)
        if definition is None or not definition.enabled:
            return Off
        return Hard if definition.kind == "hard" else Soft

    def soft_weight(self, key: str) -> int:
        """The per-violation penalty of a soft constraint; 0 when hard or off."""
        if self.mode(key) != Soft:
            return 0
        return int(self.definition(key).weight)

    def parameter(self, key: str, name: str, default):
        definition = self._defs.get(key)
        if definition is None:
            return default
        return definition.parameters.get(name, default)

    def family_mode(self, family: str) -> str:
        key = FAMILY_CONFIG_KEYS.get(family)
        return self.mode(key) if key is not None else Hard

    def family_is_relaxable(self, family: str) -> bool:
        """Whether a family is a hard constraint the diagnostic may relax.

        Matches exactly what `_build` enforces hard: the contact-hour limit is
        hard when configured hard or when the input disallows overloads, the
        drift rules are hard whenever the drift constraint is on (its `soft`
        kind prices moves, but the no-day-change rule and the window are hard),
        and every other family (the preference and spread families among them)
        is hard exactly when its configuration runs it hard. `SECTION_EXACTLY_ONE`
        is never relaxable: `_build` always enforces it and has no relaxed path.
        """
        if family not in RELAXABLE_FAMILIES:
            return False
        if family == CONTACT_HOURS:
            return self.contact_mode() == Hard
        if family == DRIFT_RULES:
            return self.mode(DRIFT_CONFIG) != Off
        return self.family_mode(family) == Hard

    # --- soft-objective weights (a weight profile overrides the numbers) -----

    def preference_weight(self) -> int:
        if self.mode(FACULTY_TIME_PREFERENCE_CONFIG) != Soft:
            return 0
        if self._weights is not None:
            return self._weights.preference
        return int(self.definition(FACULTY_TIME_PREFERENCE_CONFIG).weight)

    def spread_weight(self) -> int:
        if self.mode(TIME_SPREAD_CONFIG) != Soft:
            return 0
        if self._weights is not None:
            return self._weights.spread
        return int(self.definition(TIME_SPREAD_CONFIG).weight)

    def drift_weight(self, field_name: str, default: int) -> int:
        """Per-student drift penalty for one kind of move; 0 when not priced."""
        if self.mode(DRIFT_CONFIG) != Soft:
            return 0
        if self._weights is not None:
            return getattr(self._weights, field_name)
        definition = self.definition(DRIFT_CONFIG)
        raw = definition.parameters.get(field_name, default)
        return int(definition.weight) * int(raw)

    def time_shift_weight(self) -> int:
        return self.drift_weight("time_shift_per_student", DEFAULT_TIME_SHIFT)

    def day_change_weight(self) -> int:
        return self.drift_weight("day_change_per_student", DEFAULT_DAY_CHANGE)

    def drift_window(self) -> int:
        """Minutes a start may move inside the same day (the config parameter wins).

        The configured `drift.same_day_window_minutes` is the same-day window
        whether the drift constraint is soft (a priced move inside it) or hard
        (a forbidden move outside it): a hard drift rule keeps the reference day
        and the window, it does not silently close the window to zero minutes.
        """
        if self._config is None:
            # No configuration pinned: the input carries its own window (Phase 1's
            # 60 minutes by default, 0 in a hand-edit's fixed local re-solve).
            return self._inp_window
        mode = self.mode(DRIFT_CONFIG)
        if mode == Off:
            return self._inp_window
        return int(self.parameter(DRIFT_CONFIG, "same_day_window_minutes", self._inp_window))

    def overload_penalty(self) -> int:
        """Reported penalty per overloaded contact hour (the constraint's weight)."""
        return int(self.definition(CONTACT_HOUR_LIMIT_CONFIG).weight)

    def contact_mode(self) -> str:
        """`hard` (no overload), `soft` (penalised excess) or `off`."""
        mode = self.mode(CONTACT_HOUR_LIMIT_CONFIG)
        if mode == Off:
            return Off
        if mode == Hard or not self._inp.allow_overload:
            return Hard
        return Soft


#: The Phase 1 drift defaults a catalogued configuration reads when a parameter
#: is missing (matching `ObjectiveWeights` defaults).
DEFAULT_TIME_SHIFT = ObjectiveWeights().time_shift_per_student
DEFAULT_DAY_CHANGE = ObjectiveWeights().day_change_per_student


# --- internal CP-SAT model -----------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    """One legal placement of one section, and its soft objective cost."""

    section_id: str
    room_id: str
    faculty_id: str
    days: tuple[str, ...]
    start_min: int
    end_min: int
    cost: int


@dataclass
class _Built:
    """A CP-SAT model plus the handles needed to read its solution back."""

    model: cp_model.CpModel
    entries: list[tuple[_Candidate, cp_model.IntVar]]
    #: faculty id -> excess-minutes variable, for contact hours over the limit
    excess: dict[str, cp_model.IntVar]
    #: (student id, first section, second section) Registrar-override pairs
    override_pairs: list[tuple[str, str, str]] = field(default_factory=list)
    #: (weight, slack variable) for constraints the configuration runs soft
    soft_slacks: list[tuple[int, cp_model.IntVar]] = field(default_factory=list)
    #: constant soft penalty for a soft constraint violated whatever is chosen
    soft_constants: float = 0.0


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def _placements_clash(first: Placement | None, second: Placement | None) -> bool:
    """Whether two placements meet at an overlapping time (a student clash)."""
    if first is None or second is None:
        return False
    if not set(first.days) & set(second.days):
        return False
    return _overlaps(first.start_min, first.end_min, second.start_min, second.end_min)


def _day_sets(
    term: TermGrid, section: SectionRequirement, *, hard_grid: bool
) -> list[tuple[str, ...]]:
    """The weekly day patterns a section may use (distinct days, in grid order).

    A hard term-dates constraint allows only the grid's teaching days (holidays
    removed); a soft or off one allows every grid day (a soft one prices the
    holiday meetings).
    """
    days = term.teaching_days if hard_grid else term.days
    meetings = section.meetings_per_week
    if meetings < 1 or meetings > len(days):
        return []
    return list(itertools.combinations(days, meetings))


def _session_patterns(
    term: TermGrid, section: SectionRequirement, *, hard_grid: bool
) -> list[tuple[int, int]]:
    """The (start, end) session patterns a section may use.

    A hard term-dates constraint admits only slots long enough for the section;
    a soft or off one admits every slot start (a soft one prices the overrun).
    """
    patterns = []
    for slot_start, slot_end in term.slots_per_day_minutes:
        if not hard_grid or slot_end - slot_start >= section.session_minutes:
            patterns.append((slot_start, slot_start + section.session_minutes))
    return patterns


def _slot_overruns(term: TermGrid, start_min: int, end_min: int) -> int:
    """How many grid slots starting at `start_min` the meeting runs past."""
    return sum(
        1
        for slot_start, slot_end in term.slots_per_day_minutes
        if slot_start == start_min and end_min > slot_end
    )


def _drift_day_sets(
    term: TermGrid,
    section: SectionRequirement,
    reference: Placement,
    day_sets: list[tuple[str, ...]],
    *,
    hard_grid: bool,
) -> list[tuple[str, ...]]:
    """The day patterns left after the no-day-change rule (PRD §4).

    A section holds its reference days: changing the day pattern needs an
    explicit Registrar exception, which `_build` checks before calling this.
    """
    days = term.teaching_days if hard_grid else term.days
    wanted = set(reference.days)
    reference_days = tuple(day for day in days if day in wanted)
    if len(wanted) != section.meetings_per_week or len(reference_days) != len(wanted):
        return []
    if reference_days not in day_sets:
        return []
    return [reference_days]


def _drift_session_patterns(
    patterns: list[tuple[int, int]], reference: Placement, window: int
) -> list[tuple[int, int]]:
    """The session patterns whose start stays inside the same-day drift window."""
    return [
        (start_min, end_min)
        for start_min, end_min in patterns
        if abs(start_min - reference.start_min) <= window
    ]


def _drift_cost(
    reference: Placement | None,
    days: tuple[str, ...],
    start_min: int,
    end_min: int,
    students: int,
    policy: _Policy,
) -> int:
    """The soft drift a candidate costs: its kind's weight x the students in it."""
    if reference is None or students < 1:
        return 0
    moved = drift_kind(
        reference,
        Placement(
            room_id=reference.room_id,
            faculty_id=reference.faculty_id,
            days=list(days),
            start_min=start_min,
            end_min=end_min,
        ),
    )
    if moved is DriftKind.DAY_CHANGE:
        return policy.day_change_weight() * students
    if moved is DriftKind.TIME_SHIFT:
        return policy.time_shift_weight() * students
    return 0


def _students_by_section(inp: SolveInput) -> dict[str, set[str]]:
    """The students enrolled in each section."""
    enrolled: dict[str, set[str]] = defaultdict(set)
    for student in inp.enrolled_students:
        for section_id in student.section_ids:
            enrolled[section_id].add(student.student_id)
    return enrolled


def _student_pairs(
    inp: SolveInput, known: Iterable[str]
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """A student's section pairs, split into hard ones and Registrar-override ones.

    A pair holding a section the Registrar force-enrolled the student into is an
    override pair: the clash is a decision variable the kernel resolves or
    reports. Every other pair is a plain hard no-clash requirement.
    """
    known_sections = set(known)
    hard: list[tuple[str, str, str]] = []
    override: list[tuple[str, str, str]] = []
    for student in inp.enrolled_students:
        sections = list(
            dict.fromkeys(s for s in student.section_ids if s in known_sections)
        )
        forced = set(student.override_sections)
        for index, first in enumerate(sections):
            for second in sections[index + 1 :]:
                pair = (student.student_id, first, second)
                if first in forced or second in forced:
                    override.append(pair)
                else:
                    hard.append(pair)
    return hard, override


def _add_pair_no_overlap(
    model: cp_model.CpModel,
    first: list[tuple[_Candidate, cp_model.IntVar]],
    second: list[tuple[_Candidate, cp_model.IntVar]],
    slack: cp_model.IntVar | None = None,
) -> None:
    """Two sections never meet at the same time (unless `slack` is set to 1).

    Each section chooses exactly one candidate, so "at most one of the two at
    every time point" is exactly a non-overlap: any two overlapping placements
    overlap at one of their own time points. `slack` makes the pair a decision
    variable: at 1 the pair may clash, which is how a Registrar-override pair is
    resolved or reported unresolved instead of making the whole term infeasible.
    """
    points = {
        (day, candidate.start_min, candidate.end_min)
        for candidate, _ in (*first, *second)
        for day in candidate.days
    }
    constrained = False
    for day, start_min, end_min in sorted(points):
        one = [
            var
            for candidate, var in first
            if day in candidate.days
            and _overlaps(candidate.start_min, candidate.end_min, start_min, end_min)
        ]
        other = [
            var
            for candidate, var in second
            if day in candidate.days
            and _overlaps(candidate.start_min, candidate.end_min, start_min, end_min)
        ]
        if not one or not other:
            continue
        constrained = True
        bound = 1 if slack is None else 1 + slack
        model.Add(sum(one) + sum(other) <= bound)
    if slack is not None and not constrained:
        # The pair can never meet at a common time: no clash is possible.
        model.Add(slack == 0)


def _preference_and_spread(
    faculty: Faculty, days: tuple[str, ...], positions: dict[str, int], policy: _Policy
) -> tuple[int, int, int]:
    """A candidate's (preference violations, adjacent-day pairs, priced cost).

    A meeting on a day the faculty member did not prefer is one preference
    violation; a pair of consecutive teaching days is one spread violation.
    Both are priced by the configuration (or the weight profile's numbers) and
    the counts are returned so a hard configuration can exclude the candidate.
    """
    pref_violations = 0
    if faculty.preferred_days:
        pref_violations = sum(1 for day in days if day not in faculty.preferred_days)
    adjacent = sum(
        1
        for before, after in itertools.pairwise(days)
        if positions[after] == positions[before] + 1
    )
    cost = (
        policy.preference_weight() * pref_violations
        + policy.spread_weight() * adjacent
    )
    return pref_violations, adjacent, cost


def _add_time_exclusivity(
    model: cp_model.CpModel,
    entries: list[tuple[_Candidate, cp_model.IntVar]],
    key: Callable[[_Candidate], str],
    *,
    label: str,
    slack: bool = False,
) -> list[cp_model.IntVar]:
    """At most one section at a time per resource (a room, a faculty member).

    For every time point (day, interval) that appears in the resource's
    candidates, the placements overlapping it must sum to at most one. Any two
    overlapping placements overlap at one of their own time points, so this is
    exactly a non-overlap constraint. With `slack` every conflicting time point
    gets a boolean slack variable costing the configured soft weight, so a
    constraint configured soft is a penalty rather than a hard rule; the slack
    variables are returned for the objective.
    """
    groups: dict[str, list[tuple[_Candidate, cp_model.IntVar]]] = defaultdict(list)
    for candidate, var in entries:
        groups[key(candidate)].append((candidate, var))

    slacks: list[cp_model.IntVar] = []
    for resource, members in groups.items():
        if len({candidate.section_id for candidate, _ in members}) < 2:
            continue
        points = {
            (day, candidate.start_min, candidate.end_min)
            for candidate, _ in members
            for day in candidate.days
        }
        for day, start_min, end_min in sorted(points):
            overlapping = [
                (candidate, var)
                for candidate, var in members
                if day in candidate.days
                and _overlaps(candidate.start_min, candidate.end_min, start_min, end_min)
            ]
            if len({candidate.section_id for candidate, _ in overlapping}) < 2:
                continue
            if slack:
                over = model.NewBoolVar(
                    f"over[{label},{resource},{day},{start_min},{end_min}]"
                )
                model.Add(sum(var for _, var in overlapping) <= 1 + over)
                slacks.append(over)
            else:
                model.Add(sum(var for _, var in overlapping) <= 1)
    return slacks


def _add_component_link(
    model: cp_model.CpModel,
    link_index: int,
    link: ComponentLink,
    by_section: dict[str, list[tuple[_Candidate, cp_model.IntVar]]],
) -> None:
    """Linked components share at least one cohort slot: a common (day, start).

    The linked sections need not have the same weekly duration profile (a 2x90
    min lecture and a 1x180 min lab are the common real case): each section
    keeps its own meeting count and `end_min`, and they meet together at one
    day and start time. A link with no slot every member could take is stated
    as an infeasible model, so it is diagnosed as `component_link`.
    """
    members = [section_id for section_id in link.section_ids if section_id in by_section]
    if len(members) < 2:
        return
    per_section_points = [
        {
            (day, candidate.start_min)
            for candidate, _ in by_section[section_id]
            for day in candidate.days
        }
        for section_id in members
    ]
    shared = sorted(set.intersection(*per_section_points))
    if not shared:
        model.Add(0 == 1)  # no cohort slot exists that every linked member can take
        return
    points = {
        point: model.NewBoolVar(f"link[{link_index},{index}]")
        for index, point in enumerate(shared)
    }
    model.Add(sum(points.values()) == 1)
    for section_id in members:
        for candidate, var in by_section[section_id]:
            supporting = [
                points[point]
                for point in shared
                if candidate.start_min == point[1] and point[0] in candidate.days
            ]
            if supporting:
                model.Add(var <= sum(supporting))
            else:
                model.Add(var == 0)


def _add_component_link_soft(
    model: cp_model.CpModel,
    link_index: int,
    link: ComponentLink,
    by_section: dict[str, list[tuple[_Candidate, cp_model.IntVar]]],
    weight: int,
) -> tuple[list[tuple[int, cp_model.IntVar]], float]:
    """A soft lecture-lab link: returns (slack terms, constant penalty).

    `common[point]` is a boolean that can be 1 only when every linked member has
    a chosen placement meeting on that (day, start); `linked` is 1 when some
    common slot exists. A link that can never be common (or that has no slot
    every member can take) costs `weight` whichever placement is chosen, so it
    is returned as a constant penalty.
    """
    members = [section_id for section_id in link.section_ids if section_id in by_section]
    if len(members) < 2:
        return [], 0.0
    shared = sorted(
        set.intersection(
            *(
                {
                    (day, candidate.start_min)
                    for candidate, _ in by_section[section_id]
                    for day in candidate.days
                }
                for section_id in members
            )
        )
    )
    if not shared:
        return [], float(weight)
    common: list[cp_model.IntVar] = []
    for point in shared:
        flag = model.NewBoolVar(f"linked[{link_index},{point[0]},{point[1]}]")
        supported = True
        for section_id in members:
            supporters = [
                var
                for candidate, var in by_section[section_id]
                if candidate.start_min == point[1] and point[0] in candidate.days
            ]
            if not supporters:
                model.Add(flag == 0)
                supported = False
                break
            model.Add(flag <= sum(supporters))
        if supported:
            common.append(flag)
    if not common:
        return [], float(weight)
    linked = model.NewBoolVar(f"link[{link_index}]")
    model.Add(linked <= sum(common))
    unlinked = model.NewBoolVar(f"unlinked[{link_index}]")
    model.Add(linked + unlinked == 1)
    return [(weight, unlinked)], 0.0


def _build(inp: SolveInput, policy: _Policy, *, relaxed: Relaxed = frozenset()) -> _Built | None:
    """Build the CP-SAT model, or None when a section has no legal placement.

    Every constraint's status (hard, soft or off), weight and parameters come
    from `policy`: a hard constraint is enforced; a soft one is a penalty in the
    objective (a slack variable where the constraint is not a per-candidate
    property); an off one is not applied. `relaxed` (the diagnostic's minimal
    relaxation pass) drops the hard families it names, so the diagnosis names
    only configured hard conflicts.
    """
    model = cp_model.CpModel()
    positions = {day: index for index, day in enumerate(inp.term.days)}
    entries: list[tuple[_Candidate, cp_model.IntVar]] = []
    by_section: dict[str, list[tuple[_Candidate, cp_model.IntVar]]] = {}
    references = inp.drift_reference or {}
    enrolled = _students_by_section(inp)

    room_capacity_mode = policy.mode(ROOM_CAPACITY_CONFIG)
    room_eligibility_mode = policy.mode(ROOM_ELIGIBILITY_CONFIG)
    faculty_qualification_mode = policy.mode(FACULTY_QUALIFICATION_CONFIG)
    faculty_unavailability_mode = policy.mode(FACULTY_UNAVAILABILITY_CONFIG)
    preference_mode = policy.mode(FACULTY_TIME_PREFERENCE_CONFIG)
    spread_mode = policy.mode(TIME_SPREAD_CONFIG)
    term_dates_mode = policy.mode(TERM_DATES_CONFIG)
    drift_active = policy.mode(DRIFT_CONFIG) != Off and DRIFT_RULES not in relaxed

    hard_room_capacity = room_capacity_mode == Hard and ROOM_CAPACITY not in relaxed
    hard_room_eligibility = room_eligibility_mode == Hard and ROOM_ELIGIBILITY not in relaxed
    hard_faculty_qualification = (
        faculty_qualification_mode == Hard and FACULTY_QUALIFICATION not in relaxed
    )
    hard_faculty_unavailability = (
        faculty_unavailability_mode == Hard and FACULTY_UNAVAILABILITY not in relaxed
    )
    hard_term_dates = term_dates_mode == Hard and TERM_GRID not in relaxed
    hard_preference = (
        preference_mode == Hard and FACULTY_TIME_PREFERENCE not in relaxed
    )
    hard_spread = spread_mode == Hard and TIME_SPREAD not in relaxed

    soft_room_capacity = policy.soft_weight(ROOM_CAPACITY_CONFIG)
    soft_room_eligibility = policy.soft_weight(ROOM_ELIGIBILITY_CONFIG)
    soft_faculty_qualification = policy.soft_weight(FACULTY_QUALIFICATION_CONFIG)
    soft_faculty_unavailability = policy.soft_weight(FACULTY_UNAVAILABILITY_CONFIG)
    soft_term_dates = policy.soft_weight(TERM_DATES_CONFIG)

    for section in inp.sections:
        effective = inp.effective(section)
        rooms = [
            room
            for room in inp.rooms
            if (not hard_room_eligibility or room.matches_type(effective))
            and (not hard_room_capacity or room.fits_capacity(effective))
        ]
        qualified = set(inp.qualified_for(section))
        members = [
            faculty
            for faculty in inp.faculty
            if not hard_faculty_qualification or faculty.faculty_id in qualified
        ]
        reference = references.get(section.section_id)
        day_sets = _day_sets(inp.term, section, hard_grid=hard_term_dates)
        sessions = _session_patterns(inp.term, section, hard_grid=hard_term_dates)
        if reference is not None and drift_active:
            if section.section_id not in inp.allow_day_changes_for:
                day_sets = _drift_day_sets(
                    inp.term, section, reference, day_sets, hard_grid=hard_term_dates
                )
            sessions = _drift_session_patterns(sessions, reference, policy.drift_window())
        students = len(enrolled.get(section.section_id, ()))

        candidates: list[tuple[_Candidate, cp_model.IntVar]] = []
        for room in rooms:
            room_penalty = 0
            if not room.fits_capacity(effective):
                room_penalty += soft_room_capacity
            if not room.matches_type(effective):
                room_penalty += soft_room_eligibility
            for faculty in members:
                faculty_penalty = room_penalty + (
                    soft_faculty_qualification
                    if faculty.faculty_id not in qualified
                    else 0
                )
                for days in day_sets:
                    holiday_penalty = soft_term_dates * sum(
                        1 for day in days if day in inp.term.holidays
                    )
                    for start_min, end_min in sessions:
                        missed = sum(
                            1
                            for day in days
                            if not faculty.is_available(day, start_min, end_min)
                        )
                        if hard_faculty_unavailability and missed:
                            continue
                        pref_violations, adjacent, preference_cost = _preference_and_spread(
                            faculty, days, positions, policy
                        )
                        if hard_preference and pref_violations:
                            continue
                        if hard_spread and adjacent:
                            continue
                        cost = (
                            faculty_penalty
                            + preference_cost
                            + soft_faculty_unavailability * missed
                            + holiday_penalty
                            + soft_term_dates * _slot_overruns(inp.term, start_min, end_min)
                            + _drift_cost(
                                reference if drift_active else None,
                                days,
                                start_min,
                                end_min,
                                students,
                                policy,
                            )
                        )
                        candidates.append(
                            (
                                _Candidate(
                                    section_id=section.section_id,
                                    room_id=room.room_id,
                                    faculty_id=faculty.faculty_id,
                                    days=days,
                                    start_min=start_min,
                                    end_min=end_min,
                                    cost=cost,
                                ),
                                model.NewBoolVar(f"x[{section.section_id},{len(candidates)}]"),
                            )
                        )
        if not candidates:
            return None
        by_section[section.section_id] = candidates
        entries.extend(candidates)

    # Hard: every section gets exactly one placement. This is the problem's own
    # definition, not an institute policy: there is no configuration key for it.
    for candidates in by_section.values():
        model.Add(sum(var for _, var in candidates) == 1)

    soft_terms: list = [var * candidate.cost for candidate, var in entries]
    soft_slacks: list[tuple[int, cp_model.IntVar]] = []
    soft_constants = 0.0
    #: An upper bound on the entire soft cost, so the lexicographic overload and
    #: override rungs still dominate every soft saving.
    slack_bound = 0

    # Room exclusivity (a room hosts at most one section at a time) is part of
    # room eligibility: hard as configured by default, or a priced slack.
    if room_eligibility_mode == Hard and ROOM_NO_OVERLAP not in relaxed:
        _add_time_exclusivity(model, entries, key=lambda c: c.room_id, label="room")
    elif room_eligibility_mode == Soft:
        slacks = _add_time_exclusivity(
            model, entries, key=lambda c: c.room_id, label="room", slack=True
        )
        weight = policy.soft_weight(ROOM_ELIGIBILITY_CONFIG)
        for var in slacks:
            soft_terms.append(var * weight)
            soft_slacks.append((weight, var))
        slack_bound += weight * len(slacks)

    # Faculty double-booking: hard, or a priced slack.
    faculty_exclusivity_mode = policy.mode(FACULTY_NO_DOUBLE_BOOKING_CONFIG)
    if faculty_exclusivity_mode == Hard and FACULTY_NO_OVERLAP not in relaxed:
        _add_time_exclusivity(model, entries, key=lambda c: c.faculty_id, label="faculty")
    elif faculty_exclusivity_mode == Soft:
        slacks = _add_time_exclusivity(
            model, entries, key=lambda c: c.faculty_id, label="faculty", slack=True
        )
        weight = policy.soft_weight(FACULTY_NO_DOUBLE_BOOKING_CONFIG)
        for var in slacks:
            soft_terms.append(var * weight)
            soft_slacks.append((weight, var))
        slack_bound += weight * len(slacks)

    # Linked components share one cohort slot: hard, or a priced penalty.
    link_mode = policy.mode(LECTURE_LAB_LINKAGE_CONFIG)
    if link_mode == Hard and COMPONENT_LINK not in relaxed:
        for index, link in enumerate(inp.links):
            _add_component_link(model, index, link, by_section)
    elif link_mode == Soft:
        link_weight = policy.soft_weight(LECTURE_LAB_LINKAGE_CONFIG)
        for index, link in enumerate(inp.links):
            terms, constant = _add_component_link_soft(
                model, index, link, by_section, link_weight
            )
            for term_weight, var in terms:
                soft_terms.append(var * term_weight)
                soft_slacks.append((term_weight, var))
                slack_bound += term_weight
            soft_constants += constant
            slack_bound += int(constant)

    # Student no-clash: a hard pair never overlaps; configured soft it is a
    # priced clash. A pair holding a Registrar-override section is always a
    # decision variable the kernel resolves or reports (PRD §8.3).
    hard_pairs, override_pairs = _student_pairs(inp, by_section)
    student_mode = policy.mode(STUDENT_NO_CLASH_CONFIG)
    if student_mode == Hard and STUDENT_NO_CLASH not in relaxed:
        for _, first, second in hard_pairs:
            _add_pair_no_overlap(model, by_section[first], by_section[second])
    elif student_mode == Soft:
        student_penalty = policy.soft_weight(STUDENT_NO_CLASH_CONFIG)
        for index, (_, first, second) in enumerate(hard_pairs):
            clash = model.NewBoolVar(f"student_clash[{index},{first},{second}]")
            _add_pair_no_overlap(model, by_section[first], by_section[second], clash)
            soft_terms.append(clash * student_penalty)
            soft_slacks.append((student_penalty, clash))
            slack_bound += student_penalty
    clash_vars: list[cp_model.IntVar] = []
    for student_id, first, second in override_pairs:
        clash = model.NewBoolVar(f"override[{student_id},{first},{second}]")
        _add_pair_no_overlap(model, by_section[first], by_section[second], clash)
        clash_vars.append(clash)

    # Contact hours: hard (no overload), soft at the configured per-hour penalty,
    # or off. `relaxed` names the family only in the diagnostic's feasibility
    # probe, where the limit is dropped outright.
    section_minutes = {
        section.section_id: section.meetings_per_week * section.session_minutes
        for section in inp.sections
    }
    total_excess: list[cp_model.IntVar] = []
    excess_bounds: list[int] = []
    excess: dict[str, cp_model.IntVar] = {}
    contact_mode = Off if CONTACT_HOURS in relaxed else policy.contact_mode()
    if contact_mode != Off:
        for faculty in inp.faculty:
            taught = [
                (candidate, var)
                for candidate, var in entries
                if candidate.faculty_id == faculty.faculty_id
            ]
            if not taught or faculty.contact_hour_limit is None:
                continue
            load = sum(
                var * section_minutes[candidate.section_id] for candidate, var in taught
            )
            limit_minutes = faculty.contact_hour_limit * 60
            if contact_mode == Soft:
                upper = sum(
                    section_minutes[candidate.section_id] for candidate, _ in taught
                )
                excess[faculty.faculty_id] = model.NewIntVar(
                    0, upper, f"excess[{faculty.faculty_id}]"
                )
                model.Add(excess[faculty.faculty_id] >= load - limit_minutes)
                total_excess.append(excess[faculty.faculty_id])
                excess_bounds.append(upper)
            else:
                model.Add(load <= limit_minutes)

    soft_cost = sum(soft_terms)
    if soft_constants:
        soft_cost = soft_cost + int(soft_constants)
    objective = soft_cost
    # Lexicographic: one minute less overload beats every soft saving, and
    # resolving one more Registrar-override pair beats any overload and any
    # soft saving. `max_soft_cost` bounds the whole soft objective (candidate
    # costs plus the soft-constraint slacks) so neither rung can be traded off.
    max_soft_cost = (
        sum(
            max((candidate.cost for candidate, _ in candidates), default=0)
            for candidates in by_section.values()
        )
        + slack_bound
    )
    if total_excess:
        objective = (max_soft_cost + 1) * sum(total_excess) + soft_cost
    if clash_vars:
        objective = (
            (max_soft_cost + 1) * (sum(excess_bounds) + 1) * sum(clash_vars) + objective
        )
    model.Minimize(objective)
    return _Built(
        model=model,
        entries=entries,
        excess=excess,
        override_pairs=override_pairs,
        soft_slacks=soft_slacks,
        soft_constants=soft_constants,
    )


def _make_solver(*, measurement: bool) -> cp_model.CpSolver:
    """CP-SAT pinned to the harness's deterministic, unbounded settings.

    One worker and a fixed seed make a schedule reproducible; a measurement
    run additionally states the absence of a time limit explicitly, so its
    runtime is the time to a proven optimum and nothing else.
    """
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    if measurement:
        solver.parameters.max_time_in_seconds = math.inf
    return solver


def _run(built: _Built, *, measurement: bool = False) -> tuple[int, cp_model.CpSolver]:
    solver = _make_solver(measurement=measurement)
    status = solver.Solve(built.model)
    if status == cp_model.MODEL_INVALID:
        raise RuntimeError("the solver kernel built an invalid CP-SAT model")
    return status, solver


def _is_feasible(inp: SolveInput, policy: _Policy, relaxed: Relaxed) -> bool:
    built = _build(inp, policy, relaxed=relaxed)
    if built is None:
        return False
    status, _ = _run(built)
    return status in (cp_model.OPTIMAL, cp_model.FEASIBLE)


# --- verification --------------------------------------------------------------


def _verify(
    inp: SolveInput, assignment: dict[str, Placement], policy: _Policy | None = None
) -> int:
    """Count hard-constraint violations, independently of how they were found.

    Only constraints the configuration runs hard are counted: a soft constraint
    is priced, not a hard violation, and an off (or not configured) one is not
    enforced. The families checked here are the configured-hard ones:

    - room capacity and room eligibility (room type), room no-overlap (one
      section per room at a time), faculty qualification, faculty unavailability,
      faculty no-overlap (one section per faculty member at a time);
    - the term grid (teaching days, daily slots, holidays), lecture-lab linkage
      (linked components share one cohort slot);
    - student no-clash for every pair not holding a Registrar-override section
      (an override pair is reported, not forbidden);
    - `faculty_time_preference` and `time_spread` when configured hard (a
      candidate on a non-preferred day, or a pair of consecutive teaching days);
    - the drift rules while the drift constraint is on: no day change without a
      Registrar exemption, and no start outside the configured same-day window.

    A schedule the kernel presents as FEASIBLE must score 0 here.
    """
    policy = policy if policy is not None else _Policy(None, inp)
    room_capacity_hard = policy.mode(ROOM_CAPACITY_CONFIG) == Hard
    room_eligibility_hard = policy.mode(ROOM_ELIGIBILITY_CONFIG) == Hard
    faculty_qualification_hard = policy.mode(FACULTY_QUALIFICATION_CONFIG) == Hard
    faculty_unavailability_hard = policy.mode(FACULTY_UNAVAILABILITY_CONFIG) == Hard
    faculty_no_double_booking_hard = (
        policy.mode(FACULTY_NO_DOUBLE_BOOKING_CONFIG) == Hard
    )
    term_dates_hard = policy.mode(TERM_DATES_CONFIG) == Hard
    lecture_lab_linkage_hard = policy.mode(LECTURE_LAB_LINKAGE_CONFIG) == Hard
    student_no_clash_hard = policy.mode(STUDENT_NO_CLASH_CONFIG) == Hard
    faculty_time_preference_hard = policy.mode(FACULTY_TIME_PREFERENCE_CONFIG) == Hard
    time_spread_hard = policy.mode(TIME_SPREAD_CONFIG) == Hard
    drift_active = policy.mode(DRIFT_CONFIG) != Off
    drift_window = policy.drift_window()
    positions = {day: index for index, day in enumerate(inp.term.days)}

    violations = 0
    for section in inp.sections:
        place = assignment.get(section.section_id)
        if place is None:
            violations += 1
            continue
        effective = inp.effective(section)
        room = next((room for room in inp.rooms if room.room_id == place.room_id), None)
        if room is None:
            violations += 1
        else:
            if room_capacity_hard and not room.fits_capacity(effective):
                violations += 1
            if room_eligibility_hard and not room.matches_type(effective):
                violations += 1
        if faculty_qualification_hard and place.faculty_id not in inp.qualified_for(section):
            violations += 1
        faculty = next(
            (member for member in inp.faculty if member.faculty_id == place.faculty_id), None
        )
        if term_dates_hard:
            in_grid = (
                len(set(place.days)) == len(place.days) == section.meetings_per_week
                and all(day in inp.term.teaching_days for day in place.days)
                and any(
                    place.start_min == slot_start
                    and place.end_min == place.start_min + section.session_minutes
                    and place.end_min <= slot_end
                    for slot_start, slot_end in inp.term.slots_per_day_minutes
                )
            )
            if not in_grid:
                violations += 1
        if faculty_unavailability_hard and (
            faculty is None
            or not all(
                faculty.is_available(day, place.start_min, place.end_min)
                for day in place.days
            )
        ):
            violations += 1
        if faculty_time_preference_hard and (
            faculty is not None
            and faculty.preferred_days
            and any(day not in faculty.preferred_days for day in place.days)
        ):
            violations += 1
        if time_spread_hard and any(
            day in positions
            and following in positions
            and positions[following] == positions[day] + 1
            for day, following in itertools.pairwise(place.days)
        ):
            violations += 1

    placements = list(assignment.items())
    for index, (_, first) in enumerate(placements):
        for _, second in placements[index + 1 :]:
            if not set(first.days) & set(second.days):
                continue
            if not _overlaps(first.start_min, first.end_min, second.start_min, second.end_min):
                continue
            if room_eligibility_hard and first.room_id == second.room_id:
                violations += 1
            if faculty_no_double_booking_hard and first.faculty_id == second.faculty_id:
                violations += 1

    if lecture_lab_linkage_hard:
        for link in inp.links:
            points = [
                {(day, place.start_min) for day in place.days}
                for place in (assignment.get(section_id) for section_id in link.section_ids)
                if place is not None
            ]
            if len(points) > 1 and not set.intersection(*points):
                violations += 1

    # Hard: a student's enrolled sections never clash unless the pair holds a
    # Registrar-override section (that clash is reported, not forbidden).
    if student_no_clash_hard:
        hard_pairs, _ = _student_pairs(inp, assignment)
        for _, first_id, second_id in hard_pairs:
            if _placements_clash(assignment.get(first_id), assignment.get(second_id)):
                violations += 1

    # Hard: no day change without an exception, and no start outside the window.
    if drift_active:
        for section_id, reference in (inp.drift_reference or {}).items():
            place = assignment.get(section_id)
            if place is None:
                continue
            if (
                section_id not in inp.allow_day_changes_for
                and set(place.days) != set(reference.days)
            ):
                violations += 1
            if abs(place.start_min - reference.start_min) > drift_window:
                violations += 1
    return violations


# --- reading the solution back ---------------------------------------------------


def _extract(built: _Built, solver: cp_model.CpSolver) -> dict[str, Placement]:
    assignment: dict[str, Placement] = {}
    for candidate, var in built.entries:
        if solver.Value(var):
            assignment[candidate.section_id] = Placement(
                room_id=candidate.room_id,
                faculty_id=candidate.faculty_id,
                days=list(candidate.days),
                start_min=candidate.start_min,
                end_min=candidate.end_min,
            )
    return assignment


def _overloads(inp: SolveInput, built: _Built, solver: cp_model.CpSolver) -> list[Overload]:
    overloads = []
    for faculty in inp.faculty:
        excess = built.excess.get(faculty.faculty_id)
        if excess is None:
            continue
        minutes = solver.Value(excess)
        if minutes > 0:
            overloads.append(Overload(faculty_id=faculty.faculty_id, excess_hours=minutes / 60))
    return overloads


def _drift(inp: SolveInput, assignment: dict[str, Placement]) -> DriftSummary | None:
    """What the schedule moved against the one it replaces, and who it touches.

    No reference schedule means no drift to report. A section whose only change
    is its room or its faculty did not move: those change freely (PRD §4).
    """
    if inp.drift_reference is None:
        return None
    enrolled = _students_by_section(inp)
    moved: dict[str, DriftKind] = {}
    affected: set[str] = set()
    for section_id in sorted(inp.drift_reference):
        place = assignment.get(section_id)
        if place is None:
            continue
        kind = drift_kind(inp.drift_reference[section_id], place)
        if kind is None:
            continue
        moved[section_id] = kind
        affected |= enrolled.get(section_id, set())
    return DriftSummary(sections_moved=moved, students_affected=len(affected))


def _exceptions(
    pairs: Iterable[tuple[str, str, str]], assignment: dict[str, Placement]
) -> list[OverrideException]:
    """Every Registrar-override pair, resolved when the emitted schedule is clear.

    A pair is resolved only when both sections are placed and their placements do
    not overlap; with no schedule at all (or a section left out) it is unresolved.
    """
    exceptions = []
    for student_id, first_id, second_id in sorted(pairs):
        first = assignment.get(first_id)
        second = assignment.get(second_id)
        resolved = (
            first is not None
            and second is not None
            and not _placements_clash(first, second)
        )
        exceptions.append(
            OverrideException(
                student_id=student_id, sections=[first_id, second_id], resolved=resolved
            )
        )
    return exceptions


def _preference_violations(inp: SolveInput, assignment: dict[str, Placement]) -> int:
    """Meetings the schedule puts on a day their faculty member did not prefer.

    The same count `_preference_and_spread` prices at the configured preference
    weight per meeting, itemised so a reader can see the faculty-preference
    component of the blended soft penalty. A faculty member who states no
    preferred day has no preference to violate.
    """
    preferred = {member.faculty_id: set(member.preferred_days) for member in inp.faculty}
    violations = 0
    for place in assignment.values():
        wanted = preferred.get(place.faculty_id)
        if not wanted:
            continue
        violations += sum(1 for day in place.days if day not in wanted)
    return violations


def _soft_penalty(
    built: _Built,
    solver: cp_model.CpSolver,
    overloads: list[Overload],
    unresolved_overrides: int,
    policy: _Policy,
) -> float:
    """The reported soft penalty: every priced term, plus the flagged penalties."""
    penalty = sum(solver.Value(var) * candidate.cost for candidate, var in built.entries)
    penalty += sum(solver.Value(var) * weight for weight, var in built.soft_slacks)
    penalty += built.soft_constants
    penalty += policy.overload_penalty() * sum(
        overload.excess_hours for overload in overloads
    )
    penalty += OVERRIDE_CLASH_PENALTY * unresolved_overrides
    return float(penalty)


# --- infeasibility diagnostics ----------------------------------------------------


def _courses(sections: Iterable[SectionRequirement]) -> list[str]:
    """Distinct course ids, in section order."""
    seen: list[str] = []
    for section in sections:
        if section.course_id not in seen:
            seen.append(section.course_id)
    return seen


def _validate_input(inp: SolveInput) -> None:
    """Reject an input whose ids cannot unambiguously name what it places.

    A duplicate section, room or faculty id would let one id name two rows and
    silently collapse the kernel's lookups; a link naming a section outside
    `inp.sections` would be silently ignored. Both are caller errors, raised as
    `ValueError` naming the offending id rather than mis-scheduled.
    """
    for label, ids in (
        ("section", [section.section_id for section in inp.sections]),
        ("room", [room.room_id for room in inp.rooms]),
        ("faculty", [faculty.faculty_id for faculty in inp.faculty]),
    ):
        seen: set[str] = set()
        for item in ids:
            if item in seen:
                raise ValueError(f"duplicate {label} id {item!r}")
            seen.add(item)
    known_sections = {section.section_id for section in inp.sections}
    for link in inp.links:
        for section_id in link.section_ids:
            if section_id not in known_sections:
                raise ValueError(
                    f"link names unknown section id {section_id!r}"
                )


def _structural_conflicts(inp: SolveInput) -> list[str]:
    """Relaxable families that leave a section with no placement when relaxed."""
    conflicts: list[str] = []
    if not inp.rooms:
        conflicts.extend([ROOM_ELIGIBILITY, ROOM_CAPACITY])
    if not inp.faculty:
        conflicts.append(FACULTY_QUALIFICATION)
    if any(
        section.meetings_per_week < 1
        or section.meetings_per_week > len(inp.term.days)
        or not inp.term.slots_per_day_minutes
        for section in inp.sections
    ):
        conflicts.append(TERM_GRID)
    return conflicts


def _family_participants(inp: SolveInput, family: str) -> set[str]:
    """Ids of the sections a constraint family actually constrains here."""
    sections = inp.sections
    if family == SECTION_EXACTLY_ONE:
        return {section.section_id for section in sections}
    if family == ROOM_CAPACITY:
        return {
            section.section_id
            for section in sections
            if any(
                room.matches_type(inp.effective(section))
                and not room.fits_capacity(inp.effective(section))
                for room in inp.rooms
            )
        }
    if family == ROOM_ELIGIBILITY:
        return {
            section.section_id
            for section in sections
            if any(
                room.fits_capacity(inp.effective(section))
                and not room.matches_type(inp.effective(section))
                for room in inp.rooms
            )
        }
    if family == FACULTY_QUALIFICATION:
        return {
            section.section_id for section in sections if not inp.qualified_for(section)
        }
    if family == FACULTY_UNAVAILABILITY:
        return {
            section.section_id
            for section in sections
            if any(
                member.unavailable
                for member in inp.faculty
                if member.faculty_id in inp.qualified_for(section)
            )
        }
    if family == FACULTY_NO_OVERLAP:
        qualified = {
            section.section_id: set(inp.qualified_for(section)) for section in sections
        }
        return {
            section_id
            for section_id, faculty_ids in qualified.items()
            if any(
                other != section_id and faculty_ids & other_ids
                for other, other_ids in qualified.items()
            )
        }
    if family == ROOM_NO_OVERLAP:
        allowed = {
            section.section_id: {
                room.room_id for room in inp.rooms if room.allows(inp.effective(section))
            }
            for section in sections
        }
        return {
            section_id
            for section_id, room_ids in allowed.items()
            if any(
                other != section_id and room_ids & other_ids
                for other, other_ids in allowed.items()
            )
        }
    if family == COMPONENT_LINK:
        linked = {section_id for link in inp.links for section_id in link.section_ids}
        return {section.section_id for section in sections if section.section_id in linked}
    if family == STUDENT_NO_CLASH:
        known = {section.section_id for section in sections}
        return {
            section_id
            for student in inp.enrolled_students
            for section_id in student.section_ids
            if section_id in known
            and len({s for s in student.section_ids if s in known}) > 1
        }
    if family == FACULTY_TIME_PREFERENCE:
        return {
            section.section_id
            for section in sections
            if any(
                member.preferred_days
                for member in inp.faculty
                if member.faculty_id in inp.qualified_for(section)
            )
        }
    if family == TIME_SPREAD:
        return {
            section.section_id
            for section in sections
            if section.meetings_per_week > 1 and len(inp.term.days) > 1
        }
    if family == DRIFT_RULES:
        references = inp.drift_reference or {}
        # Every section with a drift reference is caught by the drift rules: a
        # day-change exemption (allow_day_changes_for) only lifts the
        # no-day-change rule, it leaves the same-day start window in force, so
        # an exempted section is a participant too.
        return {
            section.section_id
            for section in sections
            if section.section_id in references
        }
    if family == CONTACT_HOURS:
        return {
            section.section_id
            for section in sections
            if any(
                member.contact_hour_limit is not None
                for member in inp.faculty
                if member.faculty_id in inp.qualified_for(section)
            )
        }
    if family == TERM_GRID:
        term = inp.term
        grid_bites = bool(term.holidays) or any(
            slot_end - slot_start < section.session_minutes
            for section in sections
            for slot_start, slot_end in term.slots_per_day_minutes
        )
        if not grid_bites and all(
            section.meetings_per_week <= len(term.teaching_days) for section in sections
        ):
            return set()
        return {section.section_id for section in sections}
    return set()


def _affected_sections(inp: SolveInput, families: Iterable[str]) -> list[SectionRequirement]:
    """The sections caught in the conflict; all of them if none can be singled out."""
    ids: set[str] = set()
    for family in families:
        ids |= _family_participants(inp, family)
    picked = [section for section in inp.sections if section.section_id in ids]
    return picked or list(inp.sections)


def _diagnose(inp: SolveInput, policy: _Policy) -> tuple[Diagnostic, list[SectionRequirement]]:
    """A deletion-pass relaxation search over the configured hard families.

    Only families the configuration runs hard are relaxable: a soft constraint
    is a priced penalty and an off one is not enforced, so neither can be a
    hard conflict. If relaxing every configured-hard family still leaves a
    section unplaceable, the instance lacks a resource outright and the
    structural conflicts are named. Otherwise a deletion pass finds a *minimal*
    set of families whose relaxation makes the term schedulable: relaxing
    exactly those, and no fewer, suffices, and they are the conflicting
    constraints. Minimal means irreducible, not minimum-cardinality - the
    deletion pass keeps each family it cannot drop, so the reported
    `minimum_relaxations` is one irreducible set, not the smallest one.
    """
    relaxable = tuple(family for family in RELAXABLE_FAMILIES if policy.family_is_relaxable(family))
    if not _is_feasible(inp, policy, frozenset(relaxable)):
        structural = _structural_conflicts(inp)
        conflicts = [family for family in structural if policy.family_is_relaxable(family)] or (
            structural
        )
        affected = list(inp.sections)
        return (
            Diagnostic(
                conflicting_constraints=conflicts,
                affected_courses=_courses(affected),
                minimum_relaxations=[
                    f"relax {name}"
                    for name in conflicts
                    if policy.family_is_relaxable(name)
                ],
            ),
            affected,
        )

    relaxed = list(relaxable)
    index = 0
    while index < len(relaxed):
        trial = frozenset(relaxed[:index] + relaxed[index + 1 :])
        if _is_feasible(inp, policy, trial):
            relaxed = relaxed[:index] + relaxed[index + 1 :]  # this family is not needed
        else:
            index += 1  # without this family relaxed the term stays infeasible
    affected = _affected_sections(inp, relaxed)
    return (
        Diagnostic(
            conflicting_constraints=list(relaxed),
            affected_courses=_courses(affected),
            minimum_relaxations=[f"relax {name}" for name in relaxed],
        ),
        affected,
    )


def _infeasible(inp: SolveInput, policy: _Policy, started: float) -> SolveOutput:
    diagnostic, affected = _diagnose(inp, policy)
    _, override_pairs = _student_pairs(inp, [section.section_id for section in inp.sections])
    metrics = SolveMetrics(
        hard_violations=0,
        soft_penalty=0.0,
        overloads=[],
        drift=None,
        unmet=[
            Unmet(
                section_id=section.section_id,
                course_id=section.course_id,
                reason="no feasible placement",
            )
            for section in affected
        ],
        runtime_seconds=time.perf_counter() - started,
        proven_optimal=None,
    )
    return SolveOutput(
        status="INFEASIBLE",
        assignment=None,
        metrics=metrics,
        diagnostic=diagnostic,
        # No schedule exists, so no override pair can be called resolved.
        exceptions=_exceptions(override_pairs, {}),
    )


# --- the kernel's one entry point --------------------------------------------------


def solve(
    inp: SolveInput,
    config: ConstraintConfig | None = None,
    *,
    measurement: bool = False,
) -> SolveOutput:
    """Timetable one term: a verified schedule, or a diagnostic when impossible.

    `config` is the institute's constraint configuration the kernel reads: which
    constraints are on, hard or soft, what a violation costs and the parameters
    (the drift window among them). `None` reads the frozen default taxonomy,
    which reproduces the Phase 1 defaults exactly.

    `measurement=True` marks a run whose `runtime_seconds` and `proven_optimal`
    are the measurement: CP-SAT runs single-worker, with a fixed seed and no
    time limit, which ordinary runs share so every mode solves an input the
    same way.
    """
    started = time.perf_counter()
    _validate_input(inp)
    policy = _Policy(config, inp)
    if not inp.sections:
        return SolveOutput(
            status="FEASIBLE",
            assignment={},
            metrics=SolveMetrics(
                hard_violations=0,
                soft_penalty=0.0,
                runtime_seconds=time.perf_counter() - started,
                proven_optimal=True,
            ),
        )

    built = _build(inp, policy)
    if built is None:
        return _infeasible(inp, policy, started)

    status, solver = _run(built, measurement=measurement)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        assignment = _extract(built, solver)
        # A plain `solve(inp)` verifies through the two-argument seam it always
        # used; a configured solve verifies against the configured hard set.
        violations = (
            _verify(inp, assignment)
            if config is None
            else _verify(inp, assignment, policy)
        )
        if violations:
            # A schedule that breaks a hard constraint is a kernel defect: fail
            # loudly (as for an invalid model) rather than diagnose it as
            # INFEASIBLE, which would invent conflicting constraints.
            raise RuntimeError(
                f"kernel emitted a schedule with {violations} hard violations"
            )
        overloads = _overloads(inp, built, solver)
        exceptions = _exceptions(built.override_pairs, assignment)
        unresolved = sum(1 for exception in exceptions if not exception.resolved)
        return SolveOutput(
            status="FEASIBLE",
            assignment=assignment,
            metrics=SolveMetrics(
                hard_violations=0,
                soft_penalty=_soft_penalty(built, solver, overloads, unresolved, policy),
                overloads=overloads,
                drift=_drift(inp, assignment),
                unmet=[],
                preference_violations=_preference_violations(inp, assignment),
                runtime_seconds=time.perf_counter() - started,
                proven_optimal=status == cp_model.OPTIMAL,
            ),
            exceptions=exceptions,
        )
    if status == cp_model.INFEASIBLE:
        return _infeasible(inp, policy, started)

    # UNKNOWN: reachable only if the search was cancelled from outside.
    return SolveOutput(
        status="CANCELLED",
        assignment=None,
        metrics=SolveMetrics(
            hard_violations=0,
            soft_penalty=0.0,
            runtime_seconds=time.perf_counter() - started,
            proven_optimal=None,
        ),
    )

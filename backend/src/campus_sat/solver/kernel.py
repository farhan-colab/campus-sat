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
- **Weights** are configuration: `SolveInput.weights` carries the soft-objective
  weights a schedule is scored with (a named weight profile's numbers), so two
  profiles over the same term can score - and choose - different schedules. An
  input without weights is scored with the Phase 1 defaults below, unchanged.
  The faculty-preference component of that blended score is reported on its own
  as `SolveMetrics.preference_violations`.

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

#: Soft objective weights, the Phase 1 defaults: institute variance is
#: configuration, so these are named and in one place rather than buried. A
#: solve may carry its own `SolveInput.weights` (a weight profile's numbers);
#: the defaults below are what an input without weights is scored with.
DEFAULT_WEIGHTS = ObjectiveWeights()
PREFERENCE_WEIGHT = DEFAULT_WEIGHTS.preference  # per meeting on a non-preferred day
SPREAD_WEIGHT = DEFAULT_WEIGHTS.spread  # per pair of consecutive teaching days
#: Drift weights, per student enrolled in the moved section (the penalty is the
#: moved section's weight x its students). A changed teaching day outweighs a
#: same-day start-time move; neither outweighs an unresolved override clash.
TIME_SHIFT_WEIGHT_PER_STUDENT = DEFAULT_WEIGHTS.time_shift_per_student
DAY_CHANGE_WEIGHT_PER_STUDENT = DEFAULT_WEIGHTS.day_change_per_student
#: Reported soft penalty of one Registrar-override pair left clashing, and of
#: one overloaded hour. Both are lexicographically protected in the objective.
OVERRIDE_CLASH_PENALTY = 1_000_000.0
OVERLOAD_PENALTY_PER_HOUR = 1000.0  # reported soft penalty per overloaded hour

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
DRIFT_RULES = "drift_rules"
TERM_GRID = "term_grid"
CONTACT_HOURS = "contact_hours"

#: Families the diagnostic may relax, in a fixed order so the diagnostic is
#: deterministic. `CONTACT_HOURS` is the overload allowance: relaxing it lets
#: limits be exceeded, which only matters when `SolveInput.allow_overload` is
#: False. `DRIFT_RULES` relaxes the no-day-change rule and the drift window, so
#: a reference day the term grid no longer allows is named as the conflict.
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
    DRIFT_RULES,
    CONTACT_HOURS,
)

Relaxed = frozenset[str]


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
    term: TermGrid, section: SectionRequirement, relaxed: Relaxed
) -> list[tuple[str, ...]]:
    """The weekly day patterns a section may use (distinct days, in grid order)."""
    days = term.days if TERM_GRID in relaxed else term.teaching_days
    meetings = section.meetings_per_week
    if meetings < 1 or meetings > len(days):
        return []
    return list(itertools.combinations(days, meetings))


def _session_patterns(
    term: TermGrid, section: SectionRequirement, relaxed: Relaxed
) -> list[tuple[int, int]]:
    """The (start, end) session patterns that fit a daily slot."""
    patterns = []
    for slot_start, slot_end in term.slots_per_day_minutes:
        if TERM_GRID in relaxed or slot_end - slot_start >= section.session_minutes:
            patterns.append((slot_start, slot_start + section.session_minutes))
    return patterns


def _drift_day_sets(
    term: TermGrid,
    section: SectionRequirement,
    reference: Placement,
    day_sets: list[tuple[str, ...]],
    relaxed: Relaxed,
) -> list[tuple[str, ...]]:
    """The day patterns left after the no-day-change rule (PRD §4).

    A section holds its reference days: changing the day pattern needs an
    explicit Registrar exception, which `_build` checks before calling this.
    """
    days = term.days if TERM_GRID in relaxed else term.teaching_days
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
    weights: ObjectiveWeights,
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
        return weights.day_change_per_student * students
    if moved is DriftKind.TIME_SHIFT:
        return weights.time_shift_per_student * students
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


def _candidate_cost(
    faculty: Faculty, days: tuple[str, ...], positions: dict[str, int], weights: ObjectiveWeights
) -> int:
    cost = 0
    if faculty.preferred_days:
        cost += weights.preference * sum(1 for day in days if day not in faculty.preferred_days)
    adjacent = sum(
        1
        for before, after in itertools.pairwise(days)
        if positions[after] == positions[before] + 1
    )
    return cost + weights.spread * adjacent


def _add_time_exclusivity(
    model: cp_model.CpModel,
    entries: list[tuple[_Candidate, cp_model.IntVar]],
    key: Callable[[_Candidate], str],
) -> None:
    """At most one section at a time per resource (a room, a faculty member).

    For every time point (day, interval) that appears in the resource's
    candidates, the placements overlapping it must sum to at most one. Any two
    overlapping placements overlap at one of their own time points, so this is
    exactly a non-overlap constraint.
    """
    groups: dict[str, list[tuple[_Candidate, cp_model.IntVar]]] = defaultdict(list)
    for candidate, var in entries:
        groups[key(candidate)].append((candidate, var))

    for members in groups.values():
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
            model.Add(sum(var for _, var in overlapping) <= 1)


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


def _build(inp: SolveInput, *, relaxed: Relaxed = frozenset()) -> _Built | None:
    """Build the CP-SAT model, or None when a section has no legal placement."""
    model = cp_model.CpModel()
    positions = {day: index for index, day in enumerate(inp.term.days)}
    entries: list[tuple[_Candidate, cp_model.IntVar]] = []
    by_section: dict[str, list[tuple[_Candidate, cp_model.IntVar]]] = {}
    references = inp.drift_reference or {}
    enrolled = _students_by_section(inp)
    drift_rules = DRIFT_RULES in relaxed
    weights = inp.weights if inp.weights is not None else DEFAULT_WEIGHTS

    for section in inp.sections:
        effective = inp.effective(section)
        rooms = [
            room
            for room in inp.rooms
            if (ROOM_ELIGIBILITY in relaxed or room.matches_type(effective))
            and (ROOM_CAPACITY in relaxed or room.fits_capacity(effective))
        ]
        qualified = set(inp.qualified_for(section))
        members = [
            faculty
            for faculty in inp.faculty
            if FACULTY_QUALIFICATION in relaxed or faculty.faculty_id in qualified
        ]
        reference = references.get(section.section_id)
        day_sets = _day_sets(inp.term, section, relaxed)
        sessions = _session_patterns(inp.term, section, relaxed)
        if reference is not None and not drift_rules:
            if section.section_id not in inp.allow_day_changes_for:
                day_sets = _drift_day_sets(inp.term, section, reference, day_sets, relaxed)
            sessions = _drift_session_patterns(
                sessions, reference, inp.drift_window_minutes
            )
        students = len(enrolled.get(section.section_id, ()))

        candidates: list[tuple[_Candidate, cp_model.IntVar]] = []
        for room in rooms:
            for faculty in members:
                for days in day_sets:
                    for start_min, end_min in sessions:
                        if FACULTY_UNAVAILABILITY not in relaxed and not all(
                            faculty.is_available(day, start_min, end_min) for day in days
                        ):
                            continue
                        candidate = _Candidate(
                            section_id=section.section_id,
                            room_id=room.room_id,
                            faculty_id=faculty.faculty_id,
                            days=days,
                            start_min=start_min,
                            end_min=end_min,
                            cost=_candidate_cost(faculty, days, positions, weights)
                            + _drift_cost(
                                reference, days, start_min, end_min, students, weights
                            ),
                        )
                        candidates.append(
                            (
                                candidate,
                                model.NewBoolVar(f"x[{section.section_id},{len(candidates)}]"),
                            )
                        )
        if not candidates:
            return None
        by_section[section.section_id] = candidates
        entries.extend(candidates)

    # Hard: every section gets exactly one placement.
    for candidates in by_section.values():
        model.Add(sum(var for _, var in candidates) == 1)

    # Hard: a room and a faculty member each host at most one section at a time.
    if ROOM_NO_OVERLAP not in relaxed:
        _add_time_exclusivity(model, entries, key=lambda candidate: candidate.room_id)
    if FACULTY_NO_OVERLAP not in relaxed:
        _add_time_exclusivity(model, entries, key=lambda candidate: candidate.faculty_id)

    # Hard: linked components meet in the same cohort slot.
    if COMPONENT_LINK not in relaxed:
        for index, link in enumerate(inp.links):
            _add_component_link(model, index, link, by_section)

    # Hard: a student's enrolled sections never clash - except a pair holding a
    # Registrar-override section, which is a decision variable the kernel
    # resolves or reports unresolved.
    hard_pairs, override_pairs = _student_pairs(inp, by_section)
    if STUDENT_NO_CLASH not in relaxed:
        for _, first, second in hard_pairs:
            _add_pair_no_overlap(model, by_section[first], by_section[second])
    clash_vars: list[cp_model.IntVar] = []
    for student_id, first, second in override_pairs:
        clash = model.NewBoolVar(f"override[{student_id},{first},{second}]")
        _add_pair_no_overlap(model, by_section[first], by_section[second], clash)
        clash_vars.append(clash)

    # Soft: faculty preferences and spread, plus contact hours over the limit
    # and drift against the reference schedule.
    section_minutes = {
        section.section_id: section.meetings_per_week * section.session_minutes
        for section in inp.sections
    }
    soft_cost = sum(var * candidate.cost for candidate, var in entries)
    total_excess: list[cp_model.IntVar] = []
    excess_bounds: list[int] = []
    excess: dict[str, cp_model.IntVar] = {}
    allow_overload = inp.allow_overload or CONTACT_HOURS in relaxed
    for faculty in inp.faculty:
        taught = [
            (candidate, var)
            for candidate, var in entries
            if candidate.faculty_id == faculty.faculty_id
        ]
        if not taught or faculty.contact_hour_limit is None:
            continue
        load = sum(var * section_minutes[candidate.section_id] for candidate, var in taught)
        limit_minutes = faculty.contact_hour_limit * 60
        if allow_overload:
            upper = sum(section_minutes[candidate.section_id] for candidate, _ in taught)
            excess[faculty.faculty_id] = model.NewIntVar(
                0, upper, f"excess[{faculty.faculty_id}]"
            )
            model.Add(excess[faculty.faculty_id] >= load - limit_minutes)
            total_excess.append(excess[faculty.faculty_id])
            excess_bounds.append(upper)
        else:
            model.Add(load <= limit_minutes)

    objective = soft_cost
    # Lexicographic: one minute less overload beats every soft saving, and
    # resolving one more Registrar-override pair beats any overload and any
    # soft saving.
    max_soft_cost = sum(
        max((candidate.cost for candidate, _ in candidates), default=0)
        for candidates in by_section.values()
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


def _is_feasible(inp: SolveInput, relaxed: Relaxed) -> bool:
    built = _build(inp, relaxed=relaxed)
    if built is None:
        return False
    status, _ = _run(built)
    return status in (cp_model.OPTIMAL, cp_model.FEASIBLE)


# --- verification --------------------------------------------------------------


def _verify(inp: SolveInput, assignment: dict[str, Placement]) -> int:
    """Count hard-constraint violations, independently of how they were found.

    A schedule the kernel presents as FEASIBLE must score 0 here.
    """
    violations = 0
    for section in inp.sections:
        place = assignment.get(section.section_id)
        if place is None:
            violations += 1
            continue
        effective = inp.effective(section)
        room = next((room for room in inp.rooms if room.room_id == place.room_id), None)
        if room is None or not room.allows(effective):
            violations += 1
        if place.faculty_id not in inp.qualified_for(section):
            violations += 1
        faculty = next(
            (member for member in inp.faculty if member.faculty_id == place.faculty_id), None
        )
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
        if faculty is None or not all(
            faculty.is_available(day, place.start_min, place.end_min) for day in place.days
        ):
            violations += 1

    placements = list(assignment.items())
    for index, (_, first) in enumerate(placements):
        for _, second in placements[index + 1 :]:
            if not set(first.days) & set(second.days):
                continue
            if not _overlaps(first.start_min, first.end_min, second.start_min, second.end_min):
                continue
            if first.room_id == second.room_id:
                violations += 1
            if first.faculty_id == second.faculty_id:
                violations += 1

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
    hard_pairs, _ = _student_pairs(inp, assignment)
    for _, first_id, second_id in hard_pairs:
        if _placements_clash(assignment.get(first_id), assignment.get(second_id)):
            violations += 1

    # Hard: no day change without an exception, and no start outside the window.
    for section_id, reference in (inp.drift_reference or {}).items():
        place = assignment.get(section_id)
        if place is None:
            continue
        if (
            section_id not in inp.allow_day_changes_for
            and set(place.days) != set(reference.days)
        ):
            violations += 1
        if abs(place.start_min - reference.start_min) > inp.drift_window_minutes:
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

    The same count `_candidate_cost` prices at `ObjectiveWeights.preference` per
    meeting, itemised so a reader can see the faculty-preference component of
    the blended soft penalty. A faculty member who states no preferred day has
    no preference to violate.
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
) -> float:
    penalty = sum(solver.Value(var) * candidate.cost for candidate, var in built.entries)
    penalty += OVERLOAD_PENALTY_PER_HOUR * sum(overload.excess_hours for overload in overloads)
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


def _structural_conflicts(inp: SolveInput) -> list[str]:
    """Families that leave a section with no placement even fully relaxed."""
    conflicts = [SECTION_EXACTLY_ONE]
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
    if family == DRIFT_RULES:
        references = inp.drift_reference or {}
        return {
            section.section_id
            for section in sections
            if section.section_id in references
            and section.section_id not in inp.allow_day_changes_for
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


def _diagnose(inp: SolveInput) -> tuple[Diagnostic, list[SectionRequirement]]:
    """A minimal-relaxation pass over the hard constraint families.

    If relaxing every relaxable family still leaves a section unplaceable, the
    instance lacks a resource outright and the structural conflicts are named.
    Otherwise a deletion pass finds a minimal set of families whose relaxation
    makes the term schedulable: relaxing exactly those, and no fewer, is the
    minimum relaxation, and they are the conflicting constraints.
    """
    if not _is_feasible(inp, frozenset(RELAXABLE_FAMILIES)):
        conflicts = _structural_conflicts(inp)
        affected = list(inp.sections)
        return (
            Diagnostic(
                conflicting_constraints=conflicts,
                affected_courses=_courses(affected),
                minimum_relaxations=[f"relax {name}" for name in conflicts],
            ),
            affected,
        )

    relaxed = list(RELAXABLE_FAMILIES)
    index = 0
    while index < len(relaxed):
        trial = frozenset(relaxed[:index] + relaxed[index + 1 :])
        if _is_feasible(inp, trial):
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


def _infeasible(inp: SolveInput, started: float) -> SolveOutput:
    diagnostic, affected = _diagnose(inp)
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


def solve(inp: SolveInput, *, measurement: bool = False) -> SolveOutput:
    """Timetable one term: a verified schedule, or a diagnostic when impossible.

    `measurement=True` marks a run whose `runtime_seconds` and `proven_optimal`
    are the measurement: CP-SAT runs single-worker, with a fixed seed and no
    time limit, which ordinary runs share so every mode solves an input the
    same way.
    """
    started = time.perf_counter()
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

    built = _build(inp)
    if built is None:
        return _infeasible(inp, started)

    status, solver = _run(built, measurement=measurement)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        assignment = _extract(built, solver)
        violations = _verify(inp, assignment)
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
                soft_penalty=_soft_penalty(built, solver, overloads, unresolved),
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
        return _infeasible(inp, started)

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

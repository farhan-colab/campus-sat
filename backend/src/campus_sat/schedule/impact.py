"""Impact reports: what a schedule option - or a Registrar hand edit - costs.

Every number here comes from the solver: the kernel's own metrics for what the
solve cost (soft penalty, overloads, unmet demand, diagnostic, the
Registrar-override exceptions it resolved or left open) and a plain diff of the
option's assignment against the schedule it replaces for who and what it moves
(student clashes created or resolved, students/faculty/rooms affected, drift,
room utilisation by building). Nothing is prose and nothing is invented: a
report that cannot be computed from a solve or a diff stays at zero.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

from pydantic import BaseModel, ConfigDict, Field, computed_field

from campus_sat.solver.models import (
    Diagnostic,
    DriftKind,
    DriftSummary,
    Overload,
    OverrideException,
    Placement,
    Room,
    SolveMetrics,
    StudentEnrollment,
    TermGrid,
    Unmet,
)


class ImpactReport(BaseModel):
    """One schedule option's (or hand edit's) quantified impact.

    Two halves, both solver-derived:

    - **what the solve cost**: `section_count`, `hard_violations`,
      `soft_penalty`, `overloads`, `unmet_demand`, `diagnostic` and the
      Registrar-override enrolment exceptions `resolved_exceptions` /
      `unresolved_exceptions` (with their counts `exceptions_resolved` /
      `exceptions_unresolved`), straight from the kernel's metrics; and
    - **what it changes**: `clashes_created` / `clashes_resolved` (student
      section pairs), `students_affected` (students holding a section whose
      teaching pattern moved, or whose clash status changed), `faculty_affected`
      and `rooms_affected` (who teaches and where the moved sections now meet),
      `utilisation_by_building` and `drift` - all diffed from the assignment the
      option writes against the schedule it replaces. Room and faculty changes
      are free (PRD §4), so they are not movement and do not by themselves make
      anyone "affected".

    A proposal without an impact report cannot be approved, so every solver
    option and every hand edit carries one.
    """

    model_config = ConfigDict(frozen=True)

    # --- what the solve cost (kernel metrics) -----------------------------------
    section_count: int = 0
    hard_violations: int = 0
    soft_penalty: float = 0.0
    overloads: list[Overload] = Field(default_factory=list)
    unmet_demand: list[Unmet] = Field(default_factory=list)
    diagnostic: Diagnostic | None = None

    # --- what it changes (diff against the schedule it replaces) ----------------
    clashes_created: int = 0
    clashes_resolved: int = 0
    students_affected: int = 0
    faculty_affected: int = 0
    rooms_affected: int = 0
    #: Building -> share of its rooms' weekly teaching minutes the schedule uses.
    utilisation_by_building: dict[str, float] = Field(default_factory=dict)
    drift: DriftSummary | None = None

    # --- Registrar-override enrolment exceptions (PRD §8.3) ---------------------
    resolved_exceptions: list[OverrideException] = Field(default_factory=list)
    unresolved_exceptions: list[OverrideException] = Field(default_factory=list)

    @computed_field
    @property
    def exceptions_resolved(self) -> int:
        """How many Registrar-override enrolment pairs the schedule resolved."""
        return len(self.resolved_exceptions)

    @computed_field
    @property
    def exceptions_unresolved(self) -> int:
        """How many Registrar-override enrolment pairs are left for a decision."""
        return len(self.unresolved_exceptions)

    @classmethod
    def from_solve(
        cls,
        metrics: SolveMetrics | dict | None,
        diagnostic: Diagnostic | dict | None = None,
        *,
        section_count: int = 0,
        resolved_exceptions: list[OverrideException] | None = None,
        unresolved_exceptions: list[OverrideException] | None = None,
    ) -> ImpactReport:
        """The report for a solve outcome (metrics JSON or model) on its own.

        No diff: this is the minimal report a proposal carries from the solver's
        metrics and diagnostic alone. `compute_impact` adds the diffed half.
        """
        parsed_metrics = _coerce(SolveMetrics, metrics)
        parsed_diagnostic = _coerce(Diagnostic, diagnostic)
        exceptions = {
            "resolved_exceptions": list(resolved_exceptions or []),
            "unresolved_exceptions": list(unresolved_exceptions or []),
        }
        if parsed_metrics is None:
            return cls(
                section_count=section_count, diagnostic=parsed_diagnostic, **exceptions
            )
        return cls(
            section_count=section_count,
            hard_violations=parsed_metrics.hard_violations,
            soft_penalty=parsed_metrics.soft_penalty,
            overloads=list(parsed_metrics.overloads),
            unmet_demand=list(parsed_metrics.unmet),
            diagnostic=parsed_diagnostic,
            drift=parsed_metrics.drift,
            **exceptions,
        )


def _coerce(model, value):
    if value is None or isinstance(value, model):
        return value
    return model.model_validate(value)


# --- the diff half ------------------------------------------------------------------


def compute_impact(
    *,
    reference: Mapping[str, Placement] | None,
    option: Mapping[str, Placement],
    students: Iterable[StudentEnrollment] = (),
    metrics: SolveMetrics | None = None,
    diagnostic: Diagnostic | None = None,
    exceptions: Iterable[OverrideException] = (),
    section_count: int = 0,
    rooms: Iterable[Room] = (),
    building_by_room: Mapping[str, str] | None = None,
    grid: TermGrid | None = None,
) -> ImpactReport:
    """The full impact report of `option` against the `reference` schedule.

    `reference` is the schedule the option replaces, keyed by kernel section id
    (`None` = there is no reference schedule, so the diff half stays at zero).
    The metrics half comes straight from the kernel's `metrics`, `diagnostic`
    and exceptions; the diff half is computed here from the two placements and
    the students' enrolled sections.
    """
    enrolled = list(students)
    exceptions = list(exceptions)
    rooms = list(rooms)
    buildings = building_by_room or {}

    if reference is None:
        clashes_created = clashes_resolved = 0
        drift: DriftSummary | None = None
        moved_sections: set[str] = set()
        students_touched: set[str] = set()
    else:
        before = dict(reference)
        clashes_created = clashes_resolved = 0
        clash_changed: set[str] = set()
        for student in enrolled:
            sections = list(dict.fromkeys(student.section_ids))
            for index, first_id in enumerate(sections):
                for second_id in sections[index + 1 :]:
                    was = _clash(before.get(first_id), before.get(second_id))
                    now = _clash(option.get(first_id), option.get(second_id))
                    if was and not now:
                        clashes_resolved += 1
                    elif now and not was:
                        clashes_created += 1
                    if was != now:
                        clash_changed.add(student.student_id)
        # A room or faculty change is free (PRD §4) and is not movement: what
        # affects people is a section's teaching pattern moving, or the section
        # appearing in / disappearing from the schedule.
        moved_sections = {
            section_id
            for section_id in set(before) | set(option)
            if _moved(before.get(section_id), option.get(section_id))
        }
        drift = _drift(before, option, enrolled)
        students_touched = clash_changed | {
            student.student_id
            for student in enrolled
            if set(student.section_ids) & moved_sections
        }

    affected_faculty = {
        option[section_id].faculty_id for section_id in moved_sections if section_id in option
    }
    affected_rooms = {
        option[section_id].room_id for section_id in moved_sections if section_id in option
    }
    resolved = [exception for exception in exceptions if exception.resolved]
    unresolved = [exception for exception in exceptions if not exception.resolved]

    parsed_metrics = _coerce(SolveMetrics, metrics)
    return ImpactReport(
        section_count=section_count,
        hard_violations=parsed_metrics.hard_violations if parsed_metrics else 0,
        soft_penalty=parsed_metrics.soft_penalty if parsed_metrics else 0.0,
        overloads=list(parsed_metrics.overloads) if parsed_metrics else [],
        unmet_demand=list(parsed_metrics.unmet) if parsed_metrics else [],
        diagnostic=_coerce(Diagnostic, diagnostic),
        clashes_created=clashes_created,
        clashes_resolved=clashes_resolved,
        students_affected=len(students_touched),
        faculty_affected=len(affected_faculty),
        rooms_affected=len(affected_rooms),
        utilisation_by_building=_utilisation_by_building(
            option, rooms, buildings, grid
        ),
        drift=drift,
        resolved_exceptions=resolved,
        unresolved_exceptions=unresolved,
    )


def _clash(first: Placement | None, second: Placement | None) -> bool:
    """Whether two placements meet at an overlapping time (a student clash)."""
    if first is None or second is None:
        return False
    if not set(first.days) & set(second.days):
        return False
    return first.start_min < second.end_min and second.start_min < first.end_min


def _moved(before: Placement | None, after: Placement | None) -> bool:
    """Whether a section's teaching pattern moved, or it appeared/disappeared.

    A room-only or faculty-only change is free (PRD §4) and is not movement, so
    it does not make the section's students, faculty or rooms "affected".
    """
    if before is None or after is None:
        return before is not after
    return _move_kind(before, after) is not None


def _move_kind(reference: Placement, place: Placement) -> DriftKind | None:
    """How a placement moved from its reference; None when only room/faculty did."""
    if set(place.days) != set(reference.days):
        return DriftKind.DAY_CHANGE
    if (place.start_min, place.end_min) != (reference.start_min, reference.end_min):
        return DriftKind.TIME_SHIFT
    return None


def _drift(
    before: Mapping[str, Placement],
    option: Mapping[str, Placement],
    enrolled: list[StudentEnrollment],
) -> DriftSummary:
    """What the option moved against its reference, and who it touches.

    The kernel's drift rule: a different set of teaching days is a `DAY_CHANGE`,
    a moved start time on the same days a `TIME_SHIFT`, and a room or faculty
    change is not movement (PRD §4). The students affected are the distinct
    students enrolled in a moved section.
    """
    students_by_section: dict[str, set[str]] = defaultdict(set)
    for student in enrolled:
        for section_id in student.section_ids:
            students_by_section[section_id].add(student.student_id)
    moved: dict[str, DriftKind] = {}
    affected: set[str] = set()
    for section_id in sorted(before):
        place = option.get(section_id)
        if place is None:
            continue
        kind = _move_kind(before[section_id], place)
        if kind is None:
            continue
        moved[section_id] = kind
        affected |= students_by_section.get(section_id, set())
    return DriftSummary(sections_moved=moved, students_affected=len(affected))


def _utilisation_by_building(
    option: Mapping[str, Placement],
    rooms: list[Room],
    building_by_room: Mapping[str, str],
    grid: TermGrid | None,
) -> dict[str, float]:
    """Each building's share of its rooms' weekly teaching minutes the option uses.

    Scheduled minutes are the option's contact minutes in that building's rooms;
    available minutes are the building's rooms times the weekly grid's teaching
    minutes (teaching days x daily slot minutes). A room with no known building
    stands under its own room id rather than being dropped.
    """
    if grid is None or not rooms:
        return {}
    available_per_room = len(grid.teaching_days) * sum(
        end_min - start_min for start_min, end_min in grid.slots_per_day_minutes
    )
    if available_per_room <= 0:
        return {}
    scheduled: dict[str, int] = defaultdict(int)
    for place in option.values():
        building = building_by_room.get(place.room_id, place.room_id)
        scheduled[building] += (place.end_min - place.start_min) * len(place.days)
    rooms_per_building: dict[str, int] = defaultdict(int)
    for room in rooms:
        rooms_per_building[building_by_room.get(room.room_id, room.room_id)] += 1
    return {
        building: round(scheduled.get(building, 0) / (count * available_per_room), 4)
        for building, count in sorted(rooms_per_building.items())
    }

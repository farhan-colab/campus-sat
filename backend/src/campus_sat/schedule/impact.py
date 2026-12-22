"""Impact reports: what a schedule option - or a Registrar hand edit - costs.

Every number here comes from the solver or from the pinned projection: the
kernel's own metrics for what the solve cost (soft penalty, its itemised faculty
preference violations, overloads, diagnostic, the Registrar-override exceptions
it resolved or left open), the projection's per-course unmet demand, and a
plain diff of the option's assignment against the schedule it replaces for who
and what it moves (student clashes created or resolved, students/faculty/rooms
affected, drift, room utilisation by building). Nothing is prose and nothing is
invented: a report that cannot be computed from a solve or a diff stays at zero.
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
    drift_kind,
)


class UnmetDemand(BaseModel):
    """One course's projected demand its projected sections cannot seat.

    Read from the pinned projection's per-course `unmet_by_tier` (PRD §7.3), so
    an option's impact report says what the projection says is left without a
    seat - not the kernel's list of sections it could not place, which is a
    different thing (`ImpactReport.unplaced_sections`).
    """

    model_config = ConfigDict(frozen=True)

    course_id: str
    #: Demand tier -> students that tier could not seat.
    unmet_by_tier: dict[str, int] = Field(default_factory=dict)

    @computed_field
    @property
    def students(self) -> int:
        """How many students of every tier the projection leaves unseated."""
        return sum(self.unmet_by_tier.values())


def projection_unmet_demand(payload: Mapping | None) -> list[UnmetDemand]:
    """The unmet demand a pinned projection's payload carries, by course.

    `payload` is a `ProjectionVersion.payload`: `courses[course_id].unmet_by_tier`
    is the tier-allocated demand its projected sections cannot seat. A course
    whose projected sections seat everyone carries no entry.
    """
    courses = (payload or {}).get("courses") or {}
    unmet: list[UnmetDemand] = []
    for course_id in sorted(courses):
        by_tier = courses[course_id].get("unmet_by_tier") or {}
        unseated = {
            str(tier): int(count) for tier, count in by_tier.items() if int(count) > 0
        }
        if unseated:
            unmet.append(UnmetDemand(course_id=course_id, unmet_by_tier=unseated))
    return unmet


class ImpactReport(BaseModel):
    """One schedule option's (or hand edit's) quantified impact.

    Two halves, both solver-derived:

    - **what the solve cost**: `section_count`, `hard_violations`,
      `soft_penalty` with its itemised `preference_violations` (meetings placed
      on a day their faculty member did not prefer), `overloads`,
      `unplaced_sections` (the kernel's own list of sections it could not
      place), `diagnostic` and the Registrar-override enrolment exceptions
      `resolved_exceptions` / `unresolved_exceptions` (with their counts
      `exceptions_resolved` / `exceptions_unresolved`), straight from the
      kernel's metrics; plus `unmet_demand`, the pinned projection's per-course
      demand its projected sections cannot seat; and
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
    #: Meetings on a day their faculty member did not prefer (priced inside
    #: `soft_penalty`; reported on its own so a reader can see how many).
    preference_violations: int = 0
    overloads: list[Overload] = Field(default_factory=list)
    #: Sections the kernel could not place (filled on an infeasible solve only).
    unplaced_sections: list[Unmet] = Field(default_factory=list)
    #: Demand the pinned projection's sections cannot seat, per course and tier.
    unmet_demand: list[UnmetDemand] = Field(default_factory=list)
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
        unmet_demand: Iterable[UnmetDemand] = (),
    ) -> ImpactReport:
        """The report for a solve outcome (metrics JSON or model) on its own.

        No diff: this is the minimal report a proposal carries from the solver's
        metrics and diagnostic alone. `compute_impact` adds the diffed half.
        `unmet_demand` is the pinned projection's unmet demand, which no solve
        can produce: pass it in from the projection the solve was pinned to.
        """
        parsed_metrics = _coerce(SolveMetrics, metrics)
        parsed_diagnostic = _coerce(Diagnostic, diagnostic)
        exceptions = {
            "resolved_exceptions": list(resolved_exceptions or []),
            "unresolved_exceptions": list(unresolved_exceptions or []),
        }
        unmet = list(unmet_demand)
        if parsed_metrics is None:
            return cls(
                section_count=section_count,
                diagnostic=parsed_diagnostic,
                unmet_demand=unmet,
                **exceptions,
            )
        return cls(
            section_count=section_count,
            hard_violations=parsed_metrics.hard_violations,
            soft_penalty=parsed_metrics.soft_penalty,
            preference_violations=parsed_metrics.preference_violations,
            overloads=list(parsed_metrics.overloads),
            unplaced_sections=list(parsed_metrics.unmet),
            unmet_demand=unmet,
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
    unmet_demand: Iterable[UnmetDemand] = (),
    section_count: int = 0,
    rooms: Iterable[Room] = (),
    building_by_room: Mapping[str, str] | None = None,
    grid: TermGrid | None = None,
    drift: DriftSummary | None = None,
) -> ImpactReport:
    """The full impact report of `option` against the `reference` schedule.

    `reference` is the schedule the option replaces, keyed by kernel section id
    (`None` = there is no reference schedule, so the diff half stays at zero).
    The metrics half comes straight from the kernel's `metrics`, `diagnostic`
    and exceptions; `unmet_demand` is the pinned projection's unmet demand (no
    solve produces it) and the diff half is computed here from the two
    placements and the students' enrolled sections.

    `drift` is the kernel's own drift summary when it measured this same
    `reference` (a solver-produced option takes `metrics.drift`); left as None,
    the report diffs the two placements with the kernel's own `drift_kind`
    rule, which is what a hand edit - measured against the schedule in force,
    not against the re-solve's own fixed placements - needs.
    """
    enrolled = list(students)
    exceptions = list(exceptions)
    rooms = list(rooms)
    buildings = building_by_room or {}

    if reference is None:
        clashes_created = clashes_resolved = 0
        drift_summary: DriftSummary | None = drift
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
        drift_summary = drift if drift is not None else _drift(before, option, enrolled)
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
        preference_violations=(
            parsed_metrics.preference_violations if parsed_metrics else 0
        ),
        overloads=list(parsed_metrics.overloads) if parsed_metrics else [],
        unplaced_sections=list(parsed_metrics.unmet) if parsed_metrics else [],
        unmet_demand=list(unmet_demand),
        diagnostic=_coerce(Diagnostic, diagnostic),
        clashes_created=clashes_created,
        clashes_resolved=clashes_resolved,
        students_affected=len(students_touched),
        faculty_affected=len(affected_faculty),
        rooms_affected=len(affected_rooms),
        utilisation_by_building=_utilisation_by_building(
            option, rooms, buildings, grid
        ),
        drift=drift_summary,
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
    return drift_kind(before, after) is not None


def _drift(
    before: Mapping[str, Placement],
    option: Mapping[str, Placement],
    enrolled: list[StudentEnrollment],
) -> DriftSummary:
    """What the option moved against its reference, and who it touches.

    The kernel's drift rule (`solver.models.drift_kind`): a different set of
    teaching days is a `DAY_CHANGE`, a moved start time on the same days a
    `TIME_SHIFT`, and a room or faculty change is not movement (PRD §4). The
    students affected are the distinct students enrolled in a moved section.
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
        kind = drift_kind(before[section_id], place)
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

"""CP-SAT solver kernel input/output data model.

Pure data: no database, no HTTP, no PeopleSoft. Every field an input carries is
a hard requirement, a soft preference or configuration the kernel reads as-is;
the kernel invents no institute policy of its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: Ids are opaque strings: the kernel echoes them and never interprets them.
SectionId = str
FacultyId = str
RoomId = str
CourseId = str
Day = str
#: A daily teaching slot as (start_min, end_min), minutes after midnight.
TimeSlot = tuple[int, int]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


# --- input ---------------------------------------------------------------------


class TermGrid(_Model):
    """The weekly grid every placement must fit in.

    `days` are weekday labels ("MON" ...). `slots_per_day_minutes` are the
    daily teaching slots as (start_min, end_min) pairs. Any day label listed in
    `holidays` is removed from the grid: nothing may be scheduled on it.
    """

    days: list[Day]
    slots_per_day_minutes: list[TimeSlot]
    holidays: list[Day] = Field(default_factory=list)

    @property
    def teaching_days(self) -> list[Day]:
        """The days placements may actually use: grid days minus holidays."""
        return [day for day in self.days if day not in self.holidays]


class SectionRequirement(_Model):
    """One section that must be timetabled, and what it needs to be timetabled.

    `meetings_per_week` (>= 1) meetings of `session_minutes` each are placed in
    one daily slot, on distinct days. `expected_enrollment` is the seat count a
    room must hold (an `OverrideEnrollment` can replace it).
    """

    section_id: SectionId
    course_id: CourseId
    meetings_per_week: int = 1
    session_minutes: int = 60
    expected_enrollment: int = 0
    required_room_type: str | None = None


class Room(_Model):
    """A teachable room."""

    room_id: RoomId
    capacity: int
    room_type: str

    def fits_capacity(self, section: SectionRequirement) -> bool:
        return self.capacity >= section.expected_enrollment

    def matches_type(self, section: SectionRequirement) -> bool:
        return section.required_room_type is None or section.required_room_type == self.room_type

    def allows(self, section: SectionRequirement) -> bool:
        """Whether the room satisfies the section's capacity and room-type needs."""
        return self.fits_capacity(section) and self.matches_type(section)


class Unavailability(_Model):
    """A window a faculty member cannot teach in."""

    day: Day
    start_min: int
    end_min: int


class Faculty(_Model):
    """A faculty member: what they may teach, how much, when, and preferences."""

    faculty_id: FacultyId
    qualified_courses: list[CourseId] = Field(default_factory=list)
    #: Weekly contact-hour ceiling. Soft at a high penalty: the kernel exceeds
    #: it only when no schedule exists without exceeding it. `None` = no limit.
    contact_hour_limit: int | None = None
    unavailable: list[Unavailability] = Field(default_factory=list)
    #: Days the faculty member would rather teach on. Empty = no preference.
    preferred_days: list[Day] = Field(default_factory=list)

    def is_available(self, day: Day, start_min: int, end_min: int) -> bool:
        """Whether a [start_min, end_min) meeting on `day` misses every block."""
        return not any(
            block.day == day and start_min < block.end_min and block.start_min < end_min
            for block in self.unavailable
        )


class ComponentLink(_Model):
    """Sections (for example a lecture and its lab) that share one cohort slot.

    The linked sections meet together at one common slot: there is a day and a
    start time that every linked section meets on, in whatever rooms and with
    whatever faculty each one gets. Their weekly profiles may differ - a 2x90
    min lecture and a 1x180 min lab share a slot while keeping their own
    meeting counts and session lengths (`end_min`).
    """

    section_ids: list[SectionId]


class OverrideEnrollment(_Model):
    """An enrollment figure that overrides a section's projected enrollment.

    The enrollment that counts for room capacity is the last matching override,
    or the section's own `expected_enrollment` when there is none.
    """

    section_id: SectionId
    enrolled: int


class StudentEnrollment(_Model):
    """The sections one student is enrolled in, from the enrolment-phase snapshot.

    `override_sections` are the sections the Registrar force-enrolled the
    student into (a Registrar-override enrolment, PRD §8.3). A pair of the
    student's sections that includes one of those is a Registrar-override
    exception: the kernel resolves it or reports it unresolved, and never treats
    the clash as a valid schedule.
    """

    student_id: str
    section_ids: list[SectionId] = Field(default_factory=list)
    override_sections: list[SectionId] = Field(default_factory=list)


class OverrideException(_Model):
    """One Registrar-override enrolment pair, and what the kernel did with it.

    `sections` is the pair of sections the student holds at once; `resolved` is
    True when the schedule the kernel emitted gives them non-overlapping
    placements, False when the pair still clashes and the Registrar must decide.
    """

    student_id: str
    sections: list[SectionId]
    resolved: bool


@dataclass(frozen=True)
class RoomHandle:
    """A room bound to its input; what `SolveInput.room` returns.

    `allows` mirrors exactly what the kernel enforces for that room: room-type
    match and capacity against the enrollment that counts (overrides applied).
    """

    instance: SolveInput
    room: Room

    def allows(self, section: SectionId | SectionRequirement) -> bool:
        requirement = self.instance.section(section) if isinstance(section, str) else section
        return self.room.allows(self.instance.effective(requirement))


class ObjectiveWeights(_Model):
    """The soft-objective weights the kernel reads (weight profiles).

    Institute variance is configuration (PRD P3): a weight profile is a named
    set of these numbers, so two profiles score the same term differently and
    may therefore choose different schedules. The values are integers because
    the CP-SAT objective is integer; every field defaults to the Phase 1
    defaults, so an input without weights solves exactly as before. (Task 10
    moves these into the versioned constraint/weight-profile configuration.)
    """

    #: per meeting on a day the faculty member did not prefer
    preference: int = 1
    #: per pair of consecutive days one section meets on
    spread: int = 1
    #: drift penalty per student in a section whose start time moved
    time_shift_per_student: int = 10
    #: drift penalty per student in a section whose teaching day changed
    day_change_per_student: int = 50


class SolveInput(_Model):
    """Everything the kernel needs to timetable one term."""

    term: TermGrid
    sections: list[SectionRequirement] = Field(default_factory=list)
    rooms: list[Room] = Field(default_factory=list)
    faculty: list[Faculty] = Field(default_factory=list)
    links: list[ComponentLink] = Field(default_factory=list)
    overrides: list[OverrideEnrollment] = Field(default_factory=list)
    #: Whether the kernel may exceed a faculty contact-hour limit (at a high
    #: penalty). `False` makes every contact-hour limit hard.
    allow_overload: bool = True
    #: The students' enrolled sections, from the enrolment-phase snapshot. Two
    #: sections one student holds may not meet at overlapping times; a pair
    #: holding a Registrar-override section is the exception the kernel resolves
    #: or reports (see `StudentEnrollment`).
    enrolled_students: list[StudentEnrollment] = Field(default_factory=list)
    #: The placement each section had in the schedule this one replaces (the
    #: approved provisional), keyed by section id, for drift. `None` = there is
    #: no reference schedule, so the kernel reports no drift. (The kernel is
    #: pure: it takes the reference as its own `Placement` shape rather than the
    #: workflow's `ScheduleAssignment`, which owns the PeopleSoft write fields.)
    drift_reference: dict[SectionId, Placement] | None = None
    #: Sections whose day pattern the Registrar has exempted from the
    #: no-day-change rule. Every other section keeps its reference days.
    allow_day_changes_for: list[SectionId] = Field(default_factory=list)
    #: How far a start time may move inside the same day without an exception.
    drift_window_minutes: int = 60
    #: The soft-objective weights this solve is scored with (a weight profile's
    #: numbers). `None` = the kernel's Phase 1 defaults.
    weights: ObjectiveWeights | None = None

    def section(self, section_id: SectionId) -> SectionRequirement:
        for section in self.sections:
            if section.section_id == section_id:
                return section
        raise KeyError(f"no section {section_id!r}")

    def room(self, room_id: RoomId) -> RoomHandle:
        for room in self.rooms:
            if room.room_id == room_id:
                return RoomHandle(instance=self, room=room)
        raise KeyError(f"no room {room_id!r}")

    def enrolled(self, section: SectionRequirement) -> int:
        """The enrollment that counts for capacity: the last matching override."""
        for override in reversed(self.overrides):
            if override.section_id == section.section_id:
                return override.enrolled
        return section.expected_enrollment

    def effective(self, section: SectionRequirement) -> SectionRequirement:
        """The section as the kernel sees it, with its enrollment override applied."""
        enrolled = self.enrolled(section)
        if enrolled == section.expected_enrollment:
            return section
        return section.model_copy(update={"expected_enrollment": enrolled})

    def qualified_for(self, section: SectionId | SectionRequirement) -> list[FacultyId]:
        """Ids of the faculty qualified to teach a section (or a section id)."""
        requirement = self.section(section) if isinstance(section, str) else section
        return [
            member.faculty_id
            for member in self.faculty
            if requirement.course_id in member.qualified_courses
        ]

    def with_contact_limits_disabled(self) -> SolveInput:
        """This input with the contact-hour overload allowance disabled.

        The overload is the only way the kernel may exceed a contact-hour
        limit; disabling the allowance makes every limit hard, so an instance
        that could only be scheduled with an overload is INFEASIBLE.
        """
        return self.model_copy(update={"allow_overload": False})


# --- output --------------------------------------------------------------------


class Placement(_Model):
    """Where and when one section meets: one room, one faculty, a weekly pattern."""

    room_id: RoomId
    faculty_id: FacultyId
    days: list[Day]
    start_min: int
    end_min: int


class Overload(_Model):
    """Contact hours a faculty member carries above their limit."""

    faculty_id: FacultyId
    excess_hours: float


class Unmet(_Model):
    """A section the kernel could not place, and why."""

    section_id: SectionId
    course_id: CourseId
    reason: str


class DriftKind(StrEnum):
    """How a placement differs from the schedule it replaces.

    `TIME_SHIFT` and `DAY_CHANGE` are the moves `DriftSummary` reports and the
    drift penalty prices; `ROOM_CHANGE` and `FACULTY_CHANGE` name changes that
    are free (PRD §4), so they are permitted and are not movement.
    """

    ROOM_CHANGE = "ROOM_CHANGE"
    FACULTY_CHANGE = "FACULTY_CHANGE"
    TIME_SHIFT = "TIME_SHIFT"
    DAY_CHANGE = "DAY_CHANGE"


def drift_kind(reference: Placement, place: Placement) -> DriftKind | None:
    """How a placement moved from its reference; None when only room/faculty did.

    This is the one drift rule: the kernel uses it to price and report drift and
    the impact report uses it to diff an assignment against the schedule it
    replaces, so the two can never disagree.
    """
    if set(place.days) != set(reference.days):
        return DriftKind.DAY_CHANGE
    if (place.start_min, place.end_min) != (reference.start_min, reference.end_min):
        return DriftKind.TIME_SHIFT
    return None


class DriftSummary(_Model):
    """Drift of a new schedule against the schedule it replaces (the provisional).

    `sections_moved` maps every section whose meeting pattern moved to its kind:
    `DAY_CHANGE` when it teaches on a different set of days, `TIME_SHIFT` when
    the days are the same and the start time moved. Room and faculty changes are
    free (PRD §4) and so are not movement: `DriftKind.ROOM_CHANGE` and
    `DriftKind.FACULTY_CHANGE` name them, and neither is drift.
    `students_affected` counts the distinct students enrolled in a moved
    section; the drift penalty is per moved section, weighted by each one's
    students.
    """

    sections_moved: dict[SectionId, DriftKind] = Field(default_factory=dict)
    students_affected: int = 0


class SolveMetrics(_Model):
    """What the schedule (or its infeasibility) costs."""

    hard_violations: int
    soft_penalty: float
    overloads: list[Overload] = Field(default_factory=list)
    drift: DriftSummary | None = None
    unmet: list[Unmet] = Field(default_factory=list)
    #: Meetings placed on a day their faculty member did not prefer (a faculty
    #: preference violation). Reported on its own so a reader can see how much of
    #: the blended `soft_penalty` is faculty preferences; priced at
    #: `ObjectiveWeights.preference` per violation.
    preference_violations: int = 0
    runtime_seconds: float
    #: True when CP-SAT proved the schedule optimal, False when it is merely
    #: feasible, None when there is no schedule (infeasible or cancelled).
    proven_optimal: bool | None = None


class Diagnostic(_Model):
    """Why no schedule exists: the conflict and one minimal way out of it."""

    #: Hard constraint families that conflict, e.g. "room_no_overlap".
    conflicting_constraints: list[str]
    #: Courses of the sections caught in the conflict.
    affected_courses: list[CourseId]
    #: Relaxations, one per conflicting family, that make the term schedulable:
    #: an irreducible (minimal) set - relaxing exactly these, and no fewer,
    #: suffices - not necessarily one of minimum cardinality.
    minimum_relaxations: list[str]


SolveStatus = Literal["FEASIBLE", "INFEASIBLE", "CANCELLED"]


class SolveOutput(_Model):
    """The kernel's verdict: a verified schedule, or a diagnostic."""

    status: SolveStatus
    assignment: dict[SectionId, Placement] | None
    metrics: SolveMetrics
    diagnostic: Diagnostic | None = None
    #: Every Registrar-override enrolment pair, resolved or not. On an
    #: INFEASIBLE solve (no schedule exists) every pair is reported unresolved:
    #: nothing may be taken as resolved without a schedule to check it against.
    exceptions: list[OverrideException] = Field(default_factory=list)


#: `SolveInput.drift_reference` names `Placement`, which is declared below it
#: with the rest of the output shapes.
SolveInput.model_rebuild()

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

    Declared here because the metrics contract names it; Task 7 fills in the
    drift it summarises.
    """

    ROOM_CHANGE = "ROOM_CHANGE"
    FACULTY_CHANGE = "FACULTY_CHANGE"
    TIME_SHIFT = "TIME_SHIFT"
    DAY_CHANGE = "DAY_CHANGE"


class DriftSummary(_Model):
    """Drift of a new schedule against the previous one.

    Placeholder for the metrics contract: the kernel solves each term from
    scratch, so Task 4 reports `None`; Task 7 extends this shape.
    """


class SolveMetrics(_Model):
    """What the schedule (or its infeasibility) costs."""

    hard_violations: int
    soft_penalty: float
    overloads: list[Overload] = Field(default_factory=list)
    drift: DriftSummary | None = None
    unmet: list[Unmet] = Field(default_factory=list)
    runtime_seconds: float
    #: True when CP-SAT proved the schedule optimal, False when it is merely
    #: feasible, None when there is no schedule (infeasible or cancelled).
    proven_optimal: bool | None = None


class Diagnostic(_Model):
    """Why no schedule exists: the conflict and the minimum way out of it."""

    #: Hard constraint families that conflict, e.g. "room_no_overlap".
    conflicting_constraints: list[str]
    #: Courses of the sections caught in the conflict.
    affected_courses: list[CourseId]
    #: Relaxations, one per conflicting family, that make the term schedulable.
    minimum_relaxations: list[str]


SolveStatus = Literal["FEASIBLE", "INFEASIBLE", "CANCELLED"]


class SolveOutput(_Model):
    """The kernel's verdict: a verified schedule, or a diagnostic."""

    status: SolveStatus
    assignment: dict[SectionId, Placement] | None
    metrics: SolveMetrics
    diagnostic: Diagnostic | None = None

"""Data-transfer objects crossing the IB boundary.

These are the only shapes the rest of the platform sees from PeopleSoft; the
`IBAdapter` port speaks exclusively in them.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _DTO(BaseModel):
    model_config = ConfigDict(frozen=True)


class TermDTO(_DTO):
    term_id: str
    name: str
    starts_on: str | None = None
    ends_on: str | None = None


class StudentDTO(_DTO):
    student_id: str
    program_id: str
    level: int
    cgpa: float
    units_completed: int


class ProgramDTO(_DTO):
    program_id: str
    name: str
    level_count: int


class CourseOfferingDTO(_DTO):
    course_id: str
    title: str
    units: int
    #: PeopleSoft course level (100, 200, 300, 400). `None` means IB does not
    #: publish it: the level gate cannot reject the course, and the projection
    #: discloses LEVEL in `gates_skipped`.
    level: int | None = None
    #: Course ids that must be completed before this one can be taken.
    prerequisites: list[str] = Field(default_factory=list)


class RoomDTO(_DTO):
    room_id: str
    building: str
    capacity: int
    room_type: str


class EnrollmentDTO(_DTO):
    """One student's enrolment in one course, as IB reports it.

    `section` names the section the student sits in, so the enrolment can be
    attributed to a scheduled section (an enrolment without one cannot).
    `override` marks a Registrar-override enrolment: a student force-enrolled
    into a section that clashes with another of their sections (PRD §8.3). An
    override is an explicit exception the scheduler resolves or reports, never a
    clash accepted as valid.
    """

    student_id: str
    course_id: str
    section: str | None = None
    override: bool = False


class FacultyDTO(_DTO):
    faculty_id: str
    name: str
    qualified_courses: list[str] = Field(default_factory=list)
    contact_hour_limit: int


class RequirementProgressDTO(_DTO):
    student_id: str
    program_id: str
    course_id: str
    requirement: str


class SectionKey(_DTO):
    """A section is identified by (Term, Course, Section)."""

    term_id: str
    course_id: str
    section: str


class SectionRecordDTO(_DTO):
    key: SectionKey
    capacity: int
    faculty_id: str | None = None
    room_id: str | None = None
    meeting_times: list[str] = Field(default_factory=list)
    enrolled: int = 0


class SectionWriteDTO(_DTO):
    key: SectionKey
    capacity: int
    faculty_id: str | None = None
    room_id: str | None = None
    meeting_times: list[str] = Field(default_factory=list)


class SectionWriteResultDTO(_DTO):
    key: SectionKey
    status: str
    message: str | None = None

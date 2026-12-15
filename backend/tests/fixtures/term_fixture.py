"""Term fixtures shared by the workflow tests.

`TermFixture` itself lives next to `FakeIB` (it is the fake adapter's seed
shape); this module only builds realistic instances of it.
"""

from __future__ import annotations

from itertools import count

from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    EnrollmentDTO,
    FacultyDTO,
    ProgramDTO,
    RequirementProgressDTO,
    RoomDTO,
    SectionKey,
    SectionRecordDTO,
    StudentDTO,
)
from campus_sat.ib.fake_ib import TermFixture

_student_seq = count(1)


def make_student(student_id: str | None = None, program_id: str = "P1", **overrides) -> StudentDTO:
    if student_id is None:
        student_id = f"S{next(_student_seq):04d}"
    data = {
        "student_id": student_id,
        "program_id": program_id,
        "level": 1,
        "cgpa": 3.0,
        "units_completed": 30,
    }
    data.update(overrides)
    return StudentDTO(**data)


def make_term_fixture(term_id: str = "2026-FALL") -> TermFixture:
    students = [make_student(program_id="P1"), make_student(program_id="P2")]
    return TermFixture(
        term_id=term_id,
        term_name="Fall 2026",
        students=students,
        programs=[
            ProgramDTO(program_id="P1", name="BSc Computer Science", level_count=4),
            ProgramDTO(program_id="P2", name="BSc Physics", level_count=4),
        ],
        course_offerings=[
            CourseOfferingDTO(course_id="CS101", title="Intro to CS", units=3),
            CourseOfferingDTO(course_id="PHY101", title="Intro to Physics", units=4),
        ],
        rooms=[
            RoomDTO(room_id="B01-R1", building="B01", capacity=60, room_type="LECTURE"),
            RoomDTO(room_id="B01-LAB1", building="B01", capacity=30, room_type="LAB"),
        ],
        enrollments=[
            EnrollmentDTO(student_id=students[0].student_id, course_id="CS101"),
        ],
        faculty=[
            FacultyDTO(faculty_id="F1", name="Dr Ada", qualified_courses=["CS101"], contact_hour_limit=12),
            FacultyDTO(faculty_id="F2", name="Dr Ohm", qualified_courses=["PHY101"], contact_hour_limit=10),
        ],
        requirement_progress=[
            RequirementProgressDTO(
                student_id=students[0].student_id,
                program_id="P1",
                course_id="CS101",
                requirement="core",
            ),
        ],
        sections={
            SectionKey(term_id=term_id, course_id="CS101", section="001"): SectionRecordDTO(
                key=SectionKey(term_id=term_id, course_id="CS101", section="001"),
                capacity=60,
                faculty_id="F1",
                room_id="B01-R1",
                meeting_times=["MWF 09:00-09:50"],
                enrolled=1,
            ),
        },
    )

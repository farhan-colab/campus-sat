"""Development wiring: a runnable app with fixture data and a Registrar actor.

The dev server is configuration, not code: environment variables pick the
term, the Registrar identity and the database, so `python -m campus_sat`
works against SQLite for a quick look or PostgreSQL for a full run.
"""

from __future__ import annotations

import os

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
from campus_sat.rbac.capabilities import Actor, ActorDirectory, Capability

#: Default term the dev server serves.
DEV_TERM_ID = "2026-FALL"
#: Default Registrar actor id (sent as `X-Actor-Id`).
DEV_REGISTRAR_ID = "registrar"


def dev_term_id() -> str:
    return os.environ.get("CAMPUS_SAT_DEV_TERM_ID", DEV_TERM_ID)


def dev_registrar_id() -> str:
    return os.environ.get("CAMPUS_SAT_DEV_ACTOR_ID", DEV_REGISTRAR_ID)


def make_dev_fixture(term_id: str | None = None) -> TermFixture:
    """A small, realistic term: enough rows to drive the UI and the workflow."""
    term_id = term_id or dev_term_id()
    students = [
        StudentDTO(
            student_id=f"S{index:04d}",
            program_id="P1" if index % 2 else "P2",
            level=1 + index % 4,
            cgpa=3.0,
            units_completed=30,
        )
        for index in range(1, 7)
    ]
    sections = {
        SectionKey(term_id=term_id, course_id="CS101", section="001"): SectionRecordDTO(
            key=SectionKey(term_id=term_id, course_id="CS101", section="001"),
            capacity=60,
            faculty_id="F1",
            room_id="B01-R1",
            meeting_times=["MWF 09:00-09:50"],
            enrolled=3,
        ),
        SectionKey(term_id=term_id, course_id="PHY101", section="001"): SectionRecordDTO(
            key=SectionKey(term_id=term_id, course_id="PHY101", section="001"),
            capacity=30,
            faculty_id="F2",
            room_id="B01-LAB1",
            meeting_times=["TTh 14:00-15:30"],
            enrolled=2,
        ),
    }
    return TermFixture(
        term_id=term_id,
        term_name="Fall 2026",
        students=students,
        programs=[
            ProgramDTO(program_id="P1", name="BSc Computer Science", level_count=4),
            ProgramDTO(program_id="P2", name="BSc Physics", level_count=4),
        ],
        course_offerings=[
            CourseOfferingDTO(course_id="CS101", title="Intro to CS", units=3, level=100),
            CourseOfferingDTO(course_id="PHY101", title="Intro to Physics", units=4, level=100),
            CourseOfferingDTO(
                course_id="CS301",
                title="Algorithms",
                units=3,
                level=300,
                prerequisites=["CS101"],
            ),
        ],
        rooms=[
            RoomDTO(room_id="B01-R1", building="B01", capacity=60, room_type="LECTURE"),
            RoomDTO(room_id="B01-LAB1", building="B01", capacity=30, room_type="LAB"),
        ],
        enrollments=[
            EnrollmentDTO(student_id=students[0].student_id, course_id="CS101"),
            EnrollmentDTO(student_id=students[1].student_id, course_id="PHY101"),
        ],
        faculty=[
            FacultyDTO(
                faculty_id="F1", name="Dr Ada", qualified_courses=["CS101"], contact_hour_limit=12
            ),
            FacultyDTO(
                faculty_id="F2", name="Dr Ohm", qualified_courses=["PHY101"], contact_hour_limit=10
            ),
            FacultyDTO(
                faculty_id="F3",
                name="Dr Knuth",
                qualified_courses=["CS301"],
                contact_hour_limit=12,
            ),
        ],
        requirement_progress=[
            RequirementProgressDTO(
                student_id=students[0].student_id,
                program_id="P1",
                course_id="CS101",
                requirement="core",
            ),
        ],
        sections=sections,
    )


def make_dev_actors(registrar_id: str | None = None) -> ActorDirectory:
    """The pilot's single role: a Registrar holding every capability."""
    return ActorDirectory(
        [
            Actor(
                actor_id=registrar_id or dev_registrar_id(),
                display_name="Registrar",
                capabilities=frozenset(Capability),
            )
        ]
    )

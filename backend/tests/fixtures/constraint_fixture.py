"""Term builders for Task 10: constraint and weight-profile configuration.

Each builder assembles the real workflow chain a configuration test needs, so
the constraint config is exercised through the same FastAPI + FakeIB seam as
every other workflow test:

- the *preference term*: one faculty member (F1) is the only one qualified for
  both projected courses, prefers MON and is unavailable on MON after 08:00, so
  the only feasible schedule puts one of the two sections on a non-preferred day
  - a faculty-preference penalty the configuration can disable;
- the *tight term*: a single room seats 10 while the projected section needs 30
  seats, so the term is INFEASIBLE until `room_capacity` is configured soft;
- the *re-optimisation term* (`T1`): a provisionally approved schedule with a
  Registrar-override clash, Snapshot 2 after Add/Drop, and an hourly teaching
  grid published through the term-dates constraint - so a same-day start-time
  shift (`drift.same_day_window_minutes`) is what the configuration controls.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    EnrollmentDTO,
    FacultyDTO,
    ProgramDTO,
    RoomDTO,
    SectionKey,
    SectionRecordDTO,
    SectionWriteDTO,
)
from campus_sat.ib.fake_ib import FakeIB, TermFixture
from campus_sat.schedule.reexport import format_meeting_times
from tests.fixtures.term_fixture import make_student

SOLVE_TERM_ID = "2026-CONFIG"
TIGHT_TERM_ID = "2026-TIGHT"
REOPT_TERM_ID = "T1"
PROGRAM_ID = "P1"

#: An hourly teaching grid (08:00-11:00, one-hour slots): a start 60 minutes
#: from the reference is a legal same-day shift under the default drift window.
HOURLY_SLOTS: list[list[int]] = [
    [480, 540],
    [540, 600],
    [600, 660],
    [660, 720],
    [720, 780],
    [780, 840],
    [840, 900],
    [900, 960],
]


# --- the preference term ----------------------------------------------------------


def make_preference_term(term_id: str = SOLVE_TERM_ID) -> TermFixture:
    """Five level-1 students, two courses, one faculty member for both."""
    return TermFixture(
        term_id=term_id,
        term_name="Configuration Term",
        students=[
            make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1)
            for index in range(1, 6)
        ],
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Computer Science", level_count=4)],
        course_offerings=[
            CourseOfferingDTO(course_id="CS101", title="Intro to CS", units=3, level=100),
            CourseOfferingDTO(course_id="MATH101", title="Calculus I", units=3, level=100),
        ],
        rooms=[
            RoomDTO(room_id="B01-R1", building="B01", capacity=60, room_type="LECTURE")
        ],
        faculty=[
            FacultyDTO(
                faculty_id="F1",
                name="Dr Ada",
                qualified_courses=["CS101", "MATH101"],
                contact_hour_limit=12,
            )
        ],
    )


def preference_setup_payload(*, contact_hour_limit: int = 12) -> dict:
    """The Registrar's faculty rules: F1 prefers MON, unavailable MON 09:00-16:00."""
    return {
        "partitions": {},
        "study_plans": {
            PROGRAM_ID: {
                str(level): ["CS101", "MATH101"] for level in (1, 2, 3, 4)
            }
        },
        "faculty": [
            {
                "id": "F1",
                "courses": ["CS101", "MATH101"],
                "contact_hour_limit": contact_hour_limit,
                "preferred_days": ["MON"],
                "unavailable": [{"day": "MON", "start_min": 540, "end_min": 960}],
            }
        ],
        "unit_caps": [{"min_cgpa": 0.0, "max_units": 18}],
    }


# --- the tight term -----------------------------------------------------------------


def make_tight_term(term_id: str = TIGHT_TERM_ID) -> TermFixture:
    """One offering whose projected section outgrows the only room (30 seats vs 10)."""
    return TermFixture(
        term_id=term_id,
        term_name="Tight Term",
        students=[
            make_student(f"T-{index:02d}", program_id=PROGRAM_ID, level=1)
            for index in range(1, 6)
        ],
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Computer Science", level_count=4)],
        course_offerings=[
            CourseOfferingDTO(course_id="CS101", title="Intro to CS", units=3, level=100)
        ],
        rooms=[RoomDTO(room_id="T1-R1", building="B01", capacity=10, room_type="LECTURE")],
        faculty=[
            FacultyDTO(
                faculty_id="F1", name="Dr Ada", qualified_courses=["CS101"], contact_hour_limit=12
            )
        ],
    )


def tight_setup_payload() -> dict:
    return {
        "partitions": {},
        "study_plans": {PROGRAM_ID: {str(level): ["CS101"] for level in (1, 2, 3, 4)}},
        "faculty": [{"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12}],
        "unit_caps": [{"min_cgpa": 0.0, "max_units": 18}],
    }


# --- the re-optimisation term -------------------------------------------------------


@dataclass(frozen=True)
class Planned:
    """One section of the provisionally approved schedule (the drift reference)."""

    course_id: str
    section: str
    room_id: str
    faculty_id: str
    days: tuple[str, ...]
    start_min: int
    capacity: int = 6

    def write(self, key: SectionKey) -> SectionWriteDTO:
        return SectionWriteDTO(
            key=key,
            capacity=self.capacity,
            faculty_id=self.faculty_id,
            room_id=self.room_id,
            meeting_times=[
                format_meeting_times(self.days, self.start_min, self.start_min + 60)
            ],
        )


REOPT_SECTIONS = (
    ("CHEM-101", "001"),
    ("CHEM-101", "002"),
    ("MATH-101", "001"),
    ("MATH-101", "002"),
)
REOPT_FACULTY_IDS = ("F1", "F2", "F3")


def reopt_provisional_plan() -> tuple[Planned, ...]:
    """CHEM-101-001 and CHEM-101-002 both meet MON 08:00 (two rooms, two faculty)."""
    return (
        Planned("CHEM-101", "001", "R1", "F1", ("MON",), 480),
        Planned("CHEM-101", "002", "R2", "F2", ("MON",), 480),
        Planned("MATH-101", "001", "R3", "F3", ("TUE",), 600),
        Planned("MATH-101", "002", "R1", "F1", ("WED",), 480),
    )


def make_reoptimisation_term(term_id: str = REOPT_TERM_ID) -> TermFixture:
    students = [
        make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1)
        for index in range(1, 12)
    ]
    students.append(make_student("S77", program_id=PROGRAM_ID, level=1))
    return TermFixture(
        term_id=term_id,
        term_name="Configuration Re-optimisation Term",
        students=students,
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Scheduling", level_count=1)],
        course_offerings=[
            CourseOfferingDTO(course_id="CHEM-101", title="General Chemistry", units=3, level=100),
            CourseOfferingDTO(course_id="MATH-101", title="Calculus I", units=3, level=100),
        ],
        rooms=[
            RoomDTO(room_id=room_id, building="B01", capacity=30, room_type="LECTURE")
            for room_id in ("R1", "R2", "R3")
        ],
        faculty=[
            FacultyDTO(
                faculty_id=faculty_id,
                name=f"Dr {faculty_id}",
                qualified_courses=["CHEM-101", "MATH-101"],
                contact_hour_limit=12,
            )
            for faculty_id in REOPT_FACULTY_IDS
        ],
        sections={
            SectionKey(term_id=term_id, course_id=course_id, section=section): SectionRecordDTO(
                key=SectionKey(term_id=term_id, course_id=course_id, section=section),
                capacity=30,
                faculty_id="F1",
                room_id="R1",
                meeting_times=["MWF 09:00-09:50"],
                enrolled=0,
            )
            for course_id, section in REOPT_SECTIONS
        },
    )


def reopt_setup_payload() -> dict:
    return {
        "partitions": {},
        "study_plans": {PROGRAM_ID: {"1": ["CHEM-101", "MATH-101"]}},
        "faculty": [
            {
                "id": faculty_id,
                "courses": ["CHEM-101", "MATH-101"],
                "contact_hour_limit": 12,
            }
            for faculty_id in REOPT_FACULTY_IDS
        ],
        "unit_caps": [{"min_cgpa": 0.0, "max_units": 18}],
    }


@dataclass(frozen=True)
class PreparedReoptimisation:
    """A term ready to re-optimise: provisional approved, Snapshot 2 pulled."""

    snapshot_id: uuid.UUID
    provisional_version_id: uuid.UUID


def prepare_reoptimisation(
    session_factory,
    client,
    registrar,
    term_fixture: TermFixture,
    *,
    plan: tuple[Planned, ...],
    enrollments: list[EnrollmentDTO],
) -> PreparedReoptimisation:
    """Snapshot 1 -> setup -> projection -> approved provisional -> Snapshot 2."""
    from campus_sat.export.service import approve, create_proposal
    from campus_sat.schedule.versions import (
        ImpactReport,
        ScheduleAssignment,
        section_key,
    )

    term_id = term_fixture.term_id
    app_ib = client.app.state.ib
    client.app.state.ib = FakeIB(term_fixture)
    try:
        snapshot = client.post(
            f"/api/terms/{term_id}/snapshots", headers=registrar.headers
        )
        assert snapshot.status_code == 201, snapshot.text
        first = snapshot.json()

        draft = client.put(
            "/api/setup/draft",
            json=reopt_setup_payload(),
            params={"term_id": term_id},
            headers=registrar.headers,
        )
        assert draft.status_code == 200, draft.text
        published = client.post(
            "/api/setup/publish", params={"term_id": term_id}, headers=registrar.headers
        )
        assert published.status_code == 201, published.text

        projection = client.post(
            f"/api/terms/{term_id}/projections",
            json={
                "snapshot_id": first["snapshot_id"],
                "setup_version_id": published.json()["setup_version_id"],
                "section_capacity": {"CHEM-101": 6, "MATH-101": 6},
            },
            headers=registrar.headers,
        )
        assert projection.status_code == 201, projection.text

        sections = {
            key: planned.write(key)
            for planned in plan
            for key in [section_key(term_id, planned.course_id, planned.section)]
        }
        assignment = ScheduleAssignment(
            term_id=term_id,
            snapshot_id=uuid.UUID(first["snapshot_id"]),
            sections=sections,
        )
        with session_factory() as session:
            proposal = create_proposal(
                session,
                None,
                assignment,
                ImpactReport(section_count=len(sections)),
                registrar,
            )
            version = approve(session, proposal.id, registrar)
            version_id = version.id

        term_fixture.enrollments = list(enrollments)
        second = client.post(
            f"/api/terms/{term_id}/snapshots",
            params={"phase": "enrollment"},
            headers=registrar.headers,
        )
        assert second.status_code == 201, second.text
        snapshot_id = uuid.UUID(second.json()["snapshot_id"])
    finally:
        client.app.state.ib = app_ib
    return PreparedReoptimisation(
        snapshot_id=snapshot_id, provisional_version_id=version_id
    )


#: Snapshot 2's enrolments: S77 holds CHEM-101-001 and is override-enrolled into
#: CHEM-101-002, the two provisionally-approved sections that share MON 08:00.
REOPT_ENROLLMENTS = [
    EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="001"),
    EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
    EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
    EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
    EnrollmentDTO(student_id="S-02", course_id="MATH-101", section="001"),
]

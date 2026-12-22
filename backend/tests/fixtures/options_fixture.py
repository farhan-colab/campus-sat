"""Term builders for Task 8: weight-profile options and the Registrar exception editor.

Each builder assembles the real workflow chain for term `T1` - Snapshot 1, a
published setup, a projection, an approved provisional schedule hung from a
proposal, then Snapshot 2 after Add/Drop - so the option and hand-edit seams run
against the same pinned inputs a pilot would.

The provisional schedules are hand-built so every test states exactly which
placement the drift reference is, and therefore which moves the impact report
must quantify.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    FacultyDTO,
    ProgramDTO,
    RoomDTO,
    SectionKey,
    SectionRecordDTO,
    SectionWriteDTO,
)
from campus_sat.ib.fake_ib import TermFixture
from campus_sat.schedule.reexport import format_meeting_times
from tests.fixtures.term_fixture import make_student

TERM_ID = "T1"
PROGRAM_ID = "P1"
FACULTY_IDS = ("F1", "F2", "F3", "F4")
ROOM_IDS = ("R1", "R2", "R3", "R4")
#: The sections the projection produces for T1, two per course.
SOLVED_SECTIONS = (
    ("CHEM-101", "001"),
    ("CHEM-101", "002"),
    ("MATH-101", "001"),
    ("MATH-101", "002"),
)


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
    minutes: int = 60

    def write(self, key: SectionKey) -> SectionWriteDTO:
        return SectionWriteDTO(
            key=key,
            capacity=self.capacity,
            faculty_id=self.faculty_id,
            room_id=self.room_id,
            meeting_times=[
                format_meeting_times(self.days, self.start_min, self.start_min + self.minutes)
            ],
        )


# --- the provisional schedules ---------------------------------------------------


def options_plan() -> tuple[Planned, ...]:
    """The provisional schedule the two weight profiles are compared on.

    CHEM-101-002 meets TUE,WED at 09:00 - a start the Phase 1 grid (08:00,
    10:00, ...) does not offer - so the kernel must move it to 08:00 or 10:00 on
    the same days: a TIME_SHIFT every profile pays, weighted by the profile.
    Its two days are consecutive, so the kernel's spread term prices keeping
    them and a profile that values faculty spread can buy a day change instead.
    """
    return (
        Planned("CHEM-101", "001", "R1", "F1", ("MON",), 480),
        Planned("CHEM-101", "002", "R2", "F2", ("TUE", "WED"), 540),
        Planned("MATH-101", "001", "R3", "F3", ("TUE",), 600),
        Planned("MATH-101", "002", "R4", "F4", ("WED",), 600),
    )


def clash_plan() -> tuple[Planned, ...]:
    """A provisional schedule whose two CHEM-101 sections share MON 08:00.

    Three students hold both sections, so the provisional schedule carries three
    student clashes; moving CHEM-101-002 off MON resolves exactly those three.
    """
    return (
        Planned("CHEM-101", "001", "R1", "F1", ("MON",), 480),
        Planned("CHEM-101", "002", "R2", "F2", ("MON",), 480),
        Planned("MATH-101", "001", "R3", "F3", ("TUE",), 600),
        Planned("MATH-101", "002", "R1", "F1", ("WED",), 480),
    )


def single_faculty_plan() -> tuple[Planned, ...]:
    """Four sections, all staffed by the one qualified instructor F1.

    Every section keeps its reference day and start (the drift rules pin both),
    so the term is schedulable only by giving F1 four contact hours against a
    three-hour limit: exactly one hour of overload.
    """
    return (
        Planned("CHEM-101", "001", "R1", "F1", ("MON",), 480),
        Planned("CHEM-101", "002", "R2", "F1", ("TUE",), 480),
        Planned("MATH-101", "001", "R3", "F1", ("WED",), 480),
        Planned("MATH-101", "002", "R1", "F1", ("THU",), 480),
    )


# --- terms and setup ---------------------------------------------------------------


def make_options_term(
    *,
    faculty_ids: tuple[str, ...] = FACULTY_IDS,
    room_ids: tuple[str, ...] = ROOM_IDS,
    contact_hour_limit: int = 12,
) -> TermFixture:
    """A term that projects CHEM-101 x2 and MATH-101 x2 and staffs both."""
    students = [
        make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1) for index in range(1, 12)
    ]
    students.append(make_student("S77", program_id=PROGRAM_ID, level=1))
    return TermFixture(
        term_id=TERM_ID,
        term_name="Options Term",
        students=students,
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Scheduling", level_count=1)],
        course_offerings=[
            CourseOfferingDTO(course_id="CHEM-101", title="General Chemistry", units=3, level=100),
            CourseOfferingDTO(course_id="MATH-101", title="Calculus I", units=3, level=100),
        ],
        rooms=[
            RoomDTO(room_id=room_id, building="B01", capacity=30, room_type="LECTURE")
            for room_id in room_ids
        ],
        faculty=[
            FacultyDTO(
                faculty_id=faculty_id,
                name=f"Dr {faculty_id}",
                qualified_courses=["CHEM-101", "MATH-101"],
                contact_hour_limit=contact_hour_limit,
            )
            for faculty_id in faculty_ids
        ],
        sections={
            SectionKey(term_id=TERM_ID, course_id=course_id, section=section): SectionRecordDTO(
                key=SectionKey(term_id=TERM_ID, course_id=course_id, section=section),
                capacity=30,
                faculty_id=faculty_ids[0],
                room_id=room_ids[0],
                meeting_times=["MWF 09:00-09:50"],
                enrolled=0,
            )
            for course_id, section in SOLVED_SECTIONS
        },
    )


def setup_payload(
    *, faculty_ids: tuple[str, ...] = FACULTY_IDS, contact_hour_limit: int = 12
) -> dict:
    """The published setup master data the projection reads its rules from."""
    return {
        "partitions": {},
        "study_plans": {PROGRAM_ID: {"1": ["CHEM-101", "MATH-101"]}},
        "faculty": [
            {
                "id": faculty_id,
                "courses": ["CHEM-101", "MATH-101"],
                "contact_hour_limit": contact_hour_limit,
            }
            for faculty_id in faculty_ids
        ],
        "unit_caps": [{"min_cgpa": 0.0, "max_units": 18}],
    }


# --- the workflow chain -------------------------------------------------------------


@dataclass(frozen=True)
class PreparedTerm:
    """A term ready for an options comparison: provisional approved, Snapshot 2 pulled."""

    snapshot_id: uuid.UUID | None
    provisional_version_id: uuid.UUID
    provisional_proposal_id: uuid.UUID


def prepare_term(
    session_factory,
    client,
    registrar,
    term_fixture: TermFixture,
    *,
    plan: tuple[Planned, ...],
    enrollments: list,
    setup: dict | None = None,
    instructor_capacity: dict[str, int] | None = None,
    section_capacity: dict[str, int] | None = None,
) -> PreparedTerm:
    """Snapshot 1 -> setup -> projection -> approved provisional -> Snapshot 2."""
    from campus_sat.export.service import approve, create_proposal
    from campus_sat.schedule.versions import ImpactReport, ScheduleAssignment, section_key

    snapshot = client.post(f"/api/terms/{TERM_ID}/snapshots", headers=registrar.headers)
    assert snapshot.status_code == 201, snapshot.text
    first = snapshot.json()
    assert first["phase"] == "provisional"

    draft = client.put(
        "/api/setup/draft",
        json=setup if setup is not None else setup_payload(),
        params={"term_id": TERM_ID},
        headers=registrar.headers,
    )
    assert draft.status_code == 200, draft.text
    published = client.post(
        "/api/setup/publish", params={"term_id": TERM_ID}, headers=registrar.headers
    )
    assert published.status_code == 201, published.text

    projection = client.post(
        f"/api/terms/{TERM_ID}/projections",
        json={
            "snapshot_id": first["snapshot_id"],
            "setup_version_id": published.json()["setup_version_id"],
            "section_capacity": section_capacity or {"CHEM-101": 6, "MATH-101": 6},
            "instructor_capacity": instructor_capacity or {},
        },
        headers=registrar.headers,
    )
    assert projection.status_code == 201, projection.text

    sections = {
        key: planned.write(key)
        for planned in plan
        for key in [section_key(TERM_ID, planned.course_id, planned.section)]
    }
    assignment = ScheduleAssignment(
        term_id=TERM_ID, snapshot_id=uuid.UUID(first["snapshot_id"]), sections=sections
    )
    with session_factory() as session:
        proposal = create_proposal(
            session, None, assignment, ImpactReport(section_count=len(sections)), registrar
        )
        version = approve(session, proposal.id, registrar)
        proposal_id, version_id = proposal.id, version.id

    # Add/Drop closes: the term's actual enrollments reach IB, Snapshot 2 is pulled.
    term_fixture.enrollments = list(enrollments)
    second = client.post(
        f"/api/terms/{TERM_ID}/snapshots", params={"phase": "enrollment"}, headers=registrar.headers
    )
    assert second.status_code == 201, second.text
    assert second.json()["phase"] == "enrollment"
    return PreparedTerm(
        snapshot_id=uuid.UUID(second.json()["snapshot_id"]),
        provisional_version_id=version_id,
        provisional_proposal_id=proposal_id,
    )


@dataclass(frozen=True)
class ApprovedProposal:
    """The approved provisional proposal a Registrar hand edit starts from.

    `id` is the proposal id as the audit ledger holds it (a string), so an
    assertion can compare the ledger's `entity_id` to it directly.
    """

    id: str
    schedule_version_id: uuid.UUID
    snapshot_id: uuid.UUID | None

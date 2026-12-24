"""Seam 1: post-Add/Drop re-optimisation (Snapshot 2) with drift and exceptions.

Term `T1` projects CHEM-101 x2 and MATH-101 x2 for 12 level-1 students on plan.
The provisionally approved schedule is the drift reference; a second pull from
IB after Add/Drop (Snapshot 2) brings the term's actual enrollments, including
the Registrar's override flags. Re-optimising from those inputs must:

- import a Registrar-override clash as an explicit exception, never as a valid
  schedule (the pair is resolved by the solver or reported unresolved);
- keep every section's teaching days unless the Registrar listed that section
  for a day change (`allow_day_changes_for`);
- change rooms and faculty freely, so a room change is not drift.

The provisional schedule used here is hand-built so each test states exactly
which placement the re-optimisation must stay close to; the projection, setup
and snapshot chain around it is the real workflow.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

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
from campus_sat.ib.fake_ib import TermFixture
from campus_sat.solver.models import DriftKind, OverrideException
from tests.fixtures.term_fixture import make_student

if TYPE_CHECKING:
    from campus_sat.rbac.capabilities import Actor
    from campus_sat.schedule.versions import ProposalView

TERM_ID = "T1"
PROGRAM_ID = "P1"
FACULTY_IDS = ("F1", "F2", "F3")
#: The sections the projection produces for T1, two per course.
SOLVED_SECTIONS = (
    ("CHEM-101", "001"),
    ("CHEM-101", "002"),
    ("MATH-101", "001"),
    ("MATH-101", "002"),
)
#: The provisional placement of one section: the drift reference for it.
@dataclass(frozen=True)
class Planned:
    course_id: str
    section: str
    room_id: str
    faculty_id: str
    days: tuple[str, ...]
    start_min: int
    capacity: int = 6
    #: The meeting-time entries as PeopleSoft holds them; empty builds one entry
    #: for `days` starting at `start_min`.
    meeting_times: tuple[str, ...] = ()

    def write(self, key: SectionKey) -> SectionWriteDTO:
        times = list(self.meeting_times) or [
            f"{','.join(self.days)} {_clock(self.start_min)}-{_clock(self.start_min + 60)}"
        ]
        return SectionWriteDTO(
            key=key,
            capacity=self.capacity,
            faculty_id=self.faculty_id,
            room_id=self.room_id,
            meeting_times=times,
        )


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def provisional_plan(*, chem_002_capacity: int = 6) -> tuple[Planned, ...]:
    """The provisionally approved schedule: CHEM-101 x2 in one slot, MATH apart.

    CHEM-101-001 and CHEM-101-002 share MON 08:00 (two rooms, two faculty, so
    the provisional schedule itself breaks no room or faculty rule) - that is
    the slot a Registrar-override student can land in both of.
    """
    return (
        Planned("CHEM-101", "001", "R1", "F1", ("MON",), 480),
        Planned("CHEM-101", "002", "R2", "F2", ("MON",), 480, capacity=chem_002_capacity),
        Planned("MATH-101", "001", "R3", "F3", ("TUE",), 600),
        Planned("MATH-101", "002", "R1", "F1", ("WED",), 480),
    )


def make_reoptimisation_term() -> TermFixture:
    """A term that projects CHEM-101 x2 and MATH-101 x2 and staffs both."""
    students = [
        make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1) for index in range(1, 12)
    ]
    students.append(make_student("S77", program_id=PROGRAM_ID, level=1))
    return TermFixture(
        term_id=TERM_ID,
        term_name="Reoptimisation Term",
        students=students,
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Reoptimisation", level_count=1)],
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
            for faculty_id in FACULTY_IDS
        ],
        sections={
            SectionKey(term_id=TERM_ID, course_id=course_id, section=section): SectionRecordDTO(
                key=SectionKey(term_id=TERM_ID, course_id=course_id, section=section),
                capacity=30,
                faculty_id="F1",
                room_id="R1",
                meeting_times=["MWF 09:00-09:50"],
                enrolled=0,
            )
            for course_id, section in SOLVED_SECTIONS
        },
    )


def setup_payload() -> dict:
    """The published setup master data the projection reads its rules from."""
    return {
        "partitions": {},
        "study_plans": {PROGRAM_ID: {"1": ["CHEM-101", "MATH-101"]}},
        "faculty": [
            {
                "id": faculty_id,
                "courses": ["CHEM-101", "MATH-101"],
                "contact_hour_limit": 12,
            }
            for faculty_id in FACULTY_IDS
        ],
        "unit_caps": [{"min_cgpa": 0.0, "max_units": 18}],
    }


@dataclass(frozen=True)
class Snapshot2:
    """A term ready to re-optimise: provisional approved, Snapshot 2 pulled."""

    #: The enrolment-phase snapshot (Snapshot 2) re-optimisation reads.
    snapshot_id: uuid.UUID | None
    provisional_version_id: uuid.UUID


def prepare(
    session_factory,
    client,
    registrar: "Actor",
    term_fixture: TermFixture,
    *,
    plan: tuple[Planned, ...],
    enrollments: list[EnrollmentDTO],
    rooms: list[RoomDTO] | None = None,
    pull_snapshot2: bool = True,
) -> Snapshot2:
    """Snapshot 1 -> setup -> projection -> approved provisional -> Snapshot 2."""
    from campus_sat.export.service import approve, create_proposal
    from campus_sat.schedule.versions import ImpactReport, ScheduleAssignment, section_key

    if rooms is not None:
        term_fixture.rooms = list(rooms)

    snapshot = client.post(f"/api/terms/{TERM_ID}/snapshots", headers=registrar.headers)
    assert snapshot.status_code == 201, snapshot.text
    first = snapshot.json()
    assert first["phase"] == "provisional"

    draft = client.put(
        "/api/setup/draft",
        json=setup_payload(),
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
            "section_capacity": {"CHEM-101": 6, "MATH-101": 6},
        },
        headers=registrar.headers,
    )
    assert projection.status_code == 201, projection.text
    projected = {course["course_id"]: course["sections"] for course in projection.json()["courses"]}
    assert projected == {"CHEM-101": 2, "MATH-101": 2}, projected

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
        version_id = version.id

    # Add/Drop closes: the term's actual enrollments reach IB, Snapshot 2 is pulled.
    term_fixture.enrollments = list(enrollments)
    if not pull_snapshot2:
        return Snapshot2(snapshot_id=None, provisional_version_id=version_id)
    second = client.post(
        f"/api/terms/{TERM_ID}/snapshots", params={"phase": "enrollment"}, headers=registrar.headers
    )
    assert second.status_code == 201, second.text
    assert second.json()["phase"] == "enrollment"
    return Snapshot2(snapshot_id=uuid.UUID(second.json()["snapshot_id"]), provisional_version_id=version_id)


# --- fixtures -------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_reoptimisation_term()


@pytest.fixture()
def enrolled_snapshot(session_factory, client, registrar, term_fixture) -> Snapshot2:
    """S77 override-enrolled into CHEM-101-002 and also in MATH-101-001 (TUE).

    The two do not meet at the same time, so the exception resolves with no
    movement at all: the Registrar's override is checked, not assumed.
    """
    return prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="MATH-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
        ],
    )


@pytest.fixture()
def snapshot2(session_factory, client, registrar, term_fixture) -> Snapshot2:
    """S77 held in CHEM-101-001 and force-enrolled into CHEM-101-002.

    Both sections meet MON 08:00 in the provisional schedule, so the override
    is a clash the solver can only resolve by moving one of them off MON.
    """
    return prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-02", course_id="MATH-101", section="001"),
        ],
    )


@pytest.fixture()
def unresolvable_snapshot(session_factory, client, registrar, term_fixture) -> Snapshot2:
    """The same clash, plus a second override pair that does not clash at all."""
    return prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
            EnrollmentDTO(student_id="S77", course_id="MATH-101", section="002"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
        ],
    )


@pytest.fixture()
def resolvable_clash_snapshot(session_factory, client, registrar, term_fixture) -> Snapshot2:
    """An override enrolment a room change resolves, with zero time drift.

    CHEM-101-002 seats 2 in room R2 (capacity 2); S77's override makes 3
    enrolled, so the section must be reseated into a room that fits. Its
    teaching day and start time are untouched, and S77's other section
    (MATH-101-001, TUE 10:00) is already clear of it.
    """
    return prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(chem_002_capacity=2),
        rooms=[
            RoomDTO(room_id="R1", building="B01", capacity=30, room_type="LECTURE"),
            RoomDTO(room_id="R2", building="B01", capacity=2, room_type="LECTURE"),
            RoomDTO(room_id="R3", building="B01", capacity=30, room_type="LECTURE"),
        ],
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="MATH-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-04", course_id="CHEM-101", section="002"),
        ],
    )


# --- test helpers ---------------------------------------------------------------


def reoptimise(client, registrar: "Actor", *, allow_day_changes_for=None) -> dict:
    """POST one re-optimisation; override exceptions come back as models."""
    body = {"allow_day_changes_for": list(allow_day_changes_for or [])}
    resp = client.post(
        f"/api/terms/{TERM_ID}/reoptimise", json=body, headers=registrar.headers
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    for field in ("resolved_exceptions", "unresolved_exceptions"):
        payload[field] = [OverrideException.model_validate(row) for row in payload[field]]
    return payload


def get_proposal(client, proposal_id) -> "ProposalView":
    """GET one proposal: status, drift, exceptions and the sections it writes."""
    from campus_sat.schedule.versions import ProposalView

    resp = client.get(f"/api/proposals/{proposal_id}")
    assert resp.status_code == 200, resp.text
    return ProposalView.model_validate(resp.json())


# --- the brief's lifecycle tests ------------------------------------------------


def test_override_clash_imported_as_exception_not_valid(client, registrar, enrolled_snapshot):
    result = reoptimise(client, registrar)
    assert any(
        e.student_id == "S77" for e in result["unresolved_exceptions"] + result["resolved_exceptions"]
    )


def test_room_swap_resolves_clash_with_zero_time_drift(client, registrar, resolvable_clash_snapshot):
    result = reoptimise(client, registrar)
    assert result["drift"]["sections_moved"] == {}          # only rooms changed
    # The override pair is the one resolved exception, and nothing is left for
    # the Registrar to decide: the pair itself is checked clear, not assumed.
    assert [exception.student_id for exception in result["resolved_exceptions"]] == ["S77"]
    assert result["unresolved_exceptions"] == []


def test_no_day_pattern_change_without_exception(client, registrar, snapshot2):
    proposal = get_proposal(client, reoptimise(client, registrar)["proposal_id"])
    for section, kind in proposal.drift.sections_moved.items():
        assert kind != DriftKind.DAY_CHANGE


def test_day_change_requires_explicit_registrar_exception(client, registrar, snapshot2):
    resp = client.post(
        f"/api/terms/{TERM_ID}/reoptimise",
        json={"allow_day_changes_for": ["CHEM-101-002"]},
        headers=registrar.headers,
    )
    proposal = get_proposal(client, resp.json()["proposal_id"])
    assert proposal.drift.sections_moved["CHEM-101-002"] == DriftKind.DAY_CHANGE


def test_unresolvable_clash_is_reported_for_decision(client, registrar, unresolvable_snapshot):
    result = reoptimise(client, registrar)
    assert result["unresolved_exceptions"][0].sections
    assert get_proposal(client, result["proposal_id"]).status == "NEEDS_REGISTRAR_DECISION"


# --- what the workflow must also hold ---------------------------------------------


def test_snapshot_two_is_a_fresh_pull_recorded_as_the_enrolment_phase(
    client, registrar, enrolled_snapshot
):
    resp = client.get(f"/api/snapshots/{enrolled_snapshot.snapshot_id}", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["phase"] == "enrollment"
    # The override enrolment is in the frozen pull, flagged as the Registrar's.
    rows = body["contents"]["rows"]["enrollments"]
    assert [row for row in rows if row["student_id"] == "S77" and row["override"]] == [
        {
            "student_id": "S77",
            "course_id": "CHEM-101",
            "section": "002",
            "override": True,
        }
    ]


def test_reoptimisation_creates_an_unapproved_proposal(client, registrar, enrolled_snapshot):
    result = reoptimise(client, registrar)
    proposal = get_proposal(client, result["proposal_id"])

    assert proposal.status == "PROPOSED"
    assert proposal.approved_by is None
    assert proposal.base_version_id == enrolled_snapshot.provisional_version_id  # diffed against it
    assert proposal.snapshot_id == enrolled_snapshot.snapshot_id
    assert proposal.sections  # the re-optimised schedule it proposes
    assert proposal.section_count == len(SOLVED_SECTIONS)
    # The Registrar's override was checked, not taken on trust.
    assert [e.student_id for e in result["resolved_exceptions"]] == ["S77"]
    assert result["unresolved_exceptions"] == []


def test_an_override_clash_no_one_can_separate_blocks_approval(client, registrar, unresolvable_snapshot):
    result = reoptimise(client, registrar)
    unresolved, resolved = result["unresolved_exceptions"], result["resolved_exceptions"]

    assert unresolved[0].student_id == "S77"
    assert set(unresolved[0].sections) == {"CHEM-101-001", "CHEM-101-002"}
    assert not unresolved[0].resolved
    assert [e.student_id for e in resolved] == ["S77"]  # the pair that is clear stays clear

    denied = client.post(
        f"/api/proposals/{result['proposal_id']}/approve", headers=registrar.headers
    )
    assert denied.status_code == 409, denied.text


def test_a_day_change_exception_is_audited_and_recorded_in_the_proposal(
    client, registrar, snapshot2, audit_rows
):
    result = reoptimise(client, registrar, allow_day_changes_for=["CHEM-101-002"])
    entry = audit_rows.last("REOPTIMISATION_RUN")
    assert entry.after["allow_day_changes_for"] == ["CHEM-101-002"]
    assert entry.after["term_id"] == TERM_ID

    proposal = get_proposal(client, result["proposal_id"])
    assert proposal.drift.sections_moved == {"CHEM-101-002": DriftKind.DAY_CHANGE}
    # The exception is the Registrar's explicit decision: the proposal still
    # waits for their approval, and places the moved section off its old day.
    assert proposal.status == "PROPOSED"
    moved = proposal.sections["T1|CHEM-101|002"]
    assert moved.meeting_times and "MON" not in moved.meeting_times[0].split()[0]


def test_a_day_change_exception_accepts_the_canonical_section_ref(client, registrar, snapshot2):
    result = reoptimise(client, registrar, allow_day_changes_for=["T1|CHEM-101|002"])
    proposal = get_proposal(client, result["proposal_id"])
    assert proposal.drift.sections_moved["CHEM-101-002"] == DriftKind.DAY_CHANGE


def test_a_section_the_registrar_does_not_list_never_changes_day(client, registrar, snapshot2):
    result = reoptimise(client, registrar, allow_day_changes_for=["CHEM-101-002"])
    proposal = get_proposal(client, result["proposal_id"])
    moved_to = proposal.sections["T1|CHEM-101|002"].meeting_times[0]
    stayed = proposal.sections["T1|CHEM-101|001"].meeting_times[0]
    assert "MON" not in moved_to  # the listed section moved off its reference day
    assert stayed.startswith("MON")  # its neighbour was never listed, so it did not


def test_reoptimisation_needs_an_approved_schedule_to_reference(client, registrar, term_fixture):
    resp = client.post(f"/api/terms/{TERM_ID}/reoptimise", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    assert "approved schedule" in resp.json()["detail"]


def test_reoptimisation_requires_solve_run_capability(
    client, non_registrar, registrar, enrolled_snapshot
):
    denied = client.post(f"/api/terms/{TERM_ID}/reoptimise", headers=non_registrar.headers)
    assert denied.status_code == 403, denied.text
    assert reoptimise(client, registrar)["proposal_id"]


def test_reading_an_unknown_proposal_is_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/proposals/{missing}").status_code == 404


def test_reoptimisation_requires_an_actor(client, enrolled_snapshot):
    assert client.post(f"/api/terms/{TERM_ID}/reoptimise").status_code == 401


def test_reoptimisation_pulls_snapshot_two_when_the_term_has_none(
    client, registrar, session_factory, term_fixture, audit_rows
):
    """An approved provisional with no enrolment-phase pull yet: it is pulled."""
    prepared = prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
        ],
        pull_snapshot2=False,
    )
    assert prepared.snapshot_id is None

    result = reoptimise(client, registrar)
    pulled = audit_rows.last("SNAPSHOT_CREATED").after
    assert pulled["phase"] == "enrollment"
    proposal = get_proposal(client, result["proposal_id"])
    assert proposal.snapshot_id is not None  # the fresh pull the proposal is pinned to
    assert [e.student_id for e in result["unresolved_exceptions"]] == ["S77"]


def test_an_approved_reoptimisation_exports_through_the_same_gate(client, registrar, enrolled_snapshot):
    """Approval freezes a version pinned to Snapshot 2; export re-validates it there."""
    result = reoptimise(client, registrar)
    approved = client.post(
        f"/api/proposals/{result['proposal_id']}/approve", headers=registrar.headers
    )
    assert approved.status_code == 201, approved.text
    version = approved.json()
    assert version["snapshot_id"] == str(enrolled_snapshot.snapshot_id)
    assert version["approved_by"] == registrar.actor_id

    exported = client.post(
        f"/api/schedule-versions/{version['schedule_version_id']}/exports",
        headers=registrar.headers,
    )
    assert exported.status_code == 201, exported.text
    assert exported.json()["summary"]["APPLIED"] == version["section_count"]
    assert exported.json()["summary"]["DIVERGED_SKIPPED"] == 0


# --- the drift reference and the enrolments the inputs cannot attribute --------------


def test_parse_meeting_times_reads_every_entry_and_refuses_what_it_cannot_read():
    """Every meeting-time entry is read as one weekly pattern, never just the first."""
    from campus_sat.schedule.reexport import parse_meeting_times

    assert parse_meeting_times(["MON 08:00-09:00"]) == (["MON"], 480, 540)
    # Entries naming the same daily window are one weekly pattern.
    assert parse_meeting_times(["MON 08:00-09:00", "WED 08:00-09:00"]) == (
        ["MON", "WED"],
        480,
        540,
    )
    # No entry, an entry with no time range, and two different windows cannot
    # be read as one placement's pattern.
    assert parse_meeting_times([]) is None
    assert parse_meeting_times(["MWF 09:00"]) is None
    assert parse_meeting_times(["MON 08:00-09:00", "WED 10:00-11:00"]) is None


def test_a_section_whose_meeting_times_cannot_be_read_is_recorded_not_dropped(
    client, registrar, session_factory, term_fixture, audit_rows
):
    """No drift reference for a section is named in the audit row, never silent."""
    plan = provisional_plan()
    unreadable = Planned(
        "CHEM-101",
        "002",
        "R2",
        "F2",
        ("MON",),
        480,
        meeting_times=("MWF 09:00",),  # no time range: no weekly pattern
    )
    prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=(plan[0], unreadable, plan[2], plan[3]),
        enrollments=[EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001")],
    )
    result = reoptimise(client, registrar)

    unmeasured = audit_rows.last("REOPTIMISATION_RUN").after["drift_reference_unmeasured"]
    assert set(unmeasured) == {"CHEM-101-002"}
    assert "weekly" in unmeasured["CHEM-101-002"]
    # The section is still scheduled: it is recorded as unmeasured, not dropped.
    assert "T1|CHEM-101|002" in get_proposal(client, result["proposal_id"]).sections


def test_enrolments_naming_unscheduled_sections_are_counted_in_the_audit(
    client, registrar, session_factory, term_fixture, audit_rows
):
    """An enrolment no section can be attributed to is counted, not dropped silently."""
    prepare(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=provisional_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="009"),
            EnrollmentDTO(student_id="S-03", course_id="PHYS-999", section="001"),
        ],
    )
    result = reoptimise(client, registrar)

    after = audit_rows.last("REOPTIMISATION_RUN").after
    assert after["enrolments_unattributed"] == 2
    assert after["drift_reference_unmeasured"] == {}
    assert result["proposal_id"]


def test_an_allow_day_changes_id_the_term_does_not_schedule_is_rejected(
    client, registrar, snapshot2
):
    """A section the term does not schedule is refused, not echoed as an exemption."""
    resp = client.post(
        f"/api/terms/{TERM_ID}/reoptimise",
        json={"allow_day_changes_for": ["CHEM-101-009"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text
    assert "CHEM-101-009" in resp.json()["detail"]

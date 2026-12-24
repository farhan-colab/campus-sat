"""Seam 1: provisional approval + PeopleSoft export through FastAPI + FakeIB.

The chain a schedule change follows: a solve's assignment becomes a versioned
proposal (`base`, `proposed`, `diff`, `impact report`, `requested by`,
`status`); the Registrar approves it, which creates an immutable schedule
version; export pushes every section to PeopleSoft once, idempotently keyed by
(Term, Course, Section), after re-validating every touched section against the
pinned snapshot.

Term `T1` projects CHEM-101 x2 and MATH-101 x3: 12 level-1 students on plan,
section capacity 6 and 4, three qualified faculty. FakeIB seeds PeopleSoft with
exactly those five sections, so the approved version covers everything
PeopleSoft holds; `approved_version_without_math003` leaves MATH-101 003 out.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.orm import sessionmaker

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
from tests.fixtures.term_fixture import make_student

if TYPE_CHECKING:
    from campus_sat.rbac.capabilities import Actor
    from campus_sat.schedule.versions import ImpactReport, ScheduleAssignment

TERM_ID = "T1"
PROGRAM_ID = "P1"
STUDENT_COUNT = 12

FACULTY_IDS = ("F1", "F2", "F3")
ROOM_IDS = ("R1", "R2", "R3")

#: The sections the projection (and so the solve) produces for T1.
SOLVED_SECTIONS = (
    ("CHEM-101", "001"),
    ("CHEM-101", "002"),
    ("MATH-101", "001"),
    ("MATH-101", "002"),
    ("MATH-101", "003"),
)


def _seed_section(course_id: str, section: str) -> SectionRecordDTO:
    key = SectionKey(term_id=TERM_ID, course_id=course_id, section=section)
    return SectionRecordDTO(
        key=key,
        capacity=30,
        faculty_id="F1",
        room_id="R1",
        meeting_times=["MWF 09:00-09:50"],
        enrolled=0,
    )


def make_export_term() -> TermFixture:
    """A term that projects CHEM-101 x2 and MATH-101 x3 and staffs both."""
    return TermFixture(
        term_id=TERM_ID,
        term_name="Export Term",
        students=[
            make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1)
            for index in range(STUDENT_COUNT)
        ],
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Export", level_count=1)],
        course_offerings=[
            CourseOfferingDTO(course_id="CHEM-101", title="General Chemistry", units=3, level=100),
            CourseOfferingDTO(course_id="MATH-101", title="Calculus I", units=3, level=100),
        ],
        rooms=[
            RoomDTO(room_id=room_id, building="B01", capacity=30, room_type="LECTURE")
            for room_id in ROOM_IDS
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
            SectionKey(term_id=TERM_ID, course_id=course_id, section=section): _seed_section(
                course_id, section
            )
            for course_id, section in SOLVED_SECTIONS
        },
    )


def export_setup_payload() -> dict:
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


# --- fixtures ------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_export_term()


@pytest.fixture()
def run_worker_once(session_factory):
    """Run the solve worker loop once against the shared in-memory database."""

    def run() -> None:
        from campus_sat.solver.job_runner import run_next_job

        with session_factory() as session:
            run_next_job(session)

    return run


@dataclass(frozen=True)
class SolveResult:
    """One solved term, ready to be turned into a proposal or a schedule version."""

    session_factory: sessionmaker
    term_id: str
    snapshot_id: uuid.UUID
    assignment: "ScheduleAssignment"
    impact: "ImpactReport"


def _meeting_times(placement: dict) -> list[str]:
    def clock(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    days = ",".join(placement["days"])
    return [f"{days} {clock(placement['start_min'])}-{clock(placement['end_min'])}"]


def _key_from_section_id(term_id: str, section_id: str) -> SectionKey:
    course_id, _, index = section_id.rpartition("-")
    return section_key(term_id, course_id, f"{int(index):03d}")


@pytest.fixture()
def solve_result(client, registrar, session_factory, run_worker_once) -> SolveResult:
    """Snapshot -> setup -> projection -> solve -> worker: the solved term."""
    from campus_sat.schedule.versions import ImpactReport, ScheduleAssignment

    snapshot = client.post(f"/api/terms/{TERM_ID}/snapshots", headers=registrar.headers)
    assert snapshot.status_code == 201, snapshot.text
    snapshot_id = snapshot.json()["snapshot_id"]

    params = {"term_id": TERM_ID}
    draft = client.put(
        "/api/setup/draft", json=export_setup_payload(), params=params, headers=registrar.headers
    )
    assert draft.status_code == 200, draft.text
    published = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert published.status_code == 201, published.text

    projection = client.post(
        f"/api/terms/{TERM_ID}/projections",
        json={
            "snapshot_id": snapshot_id,
            "setup_version_id": published.json()["setup_version_id"],
            "section_capacity": {"CHEM-101": 6, "MATH-101": 4},
        },
        headers=registrar.headers,
    )
    assert projection.status_code == 201, projection.text
    projected = {
        course["course_id"]: course["sections"] for course in projection.json()["courses"]
    }
    assert projected == {"CHEM-101": 2, "MATH-101": 3}, projected

    submitted = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection.json()["projection_version_id"],
            "weight_profile_id": "balanced",
        },
        headers=registrar.headers,
    )
    assert submitted.status_code == 202, submitted.text
    run_worker_once()
    solved = client.get(f"/api/solves/{submitted.json()['job_id']}")
    assert solved.status_code == 200, solved.text
    view = solved.json()
    assert view["status"] == "FEASIBLE", view
    assert set(view["best_so_far"]) == {
        f"{course}-{section[1:]}" for course, section in SOLVED_SECTIONS
    }

    capacities = projection.json()["assumptions"]["section_capacity"]
    sections = {}
    for section_id, placement in view["best_so_far"].items():
        key = _key_from_section_id(TERM_ID, section_id)
        sections[key] = SectionWriteDTO(
            key=key,
            capacity=int(capacities[key.course_id]["value"]),
            faculty_id=placement["faculty_id"],
            room_id=placement["room_id"],
            meeting_times=_meeting_times(placement),
        )
    assignment = ScheduleAssignment(
        term_id=TERM_ID, snapshot_id=uuid.UUID(snapshot_id), sections=sections
    )
    impact = ImpactReport.from_solve(
        metrics=view["metrics"],
        diagnostic=view["diagnostic"],
        section_count=len(assignment.sections),
    )
    return SolveResult(
        session_factory=session_factory,
        term_id=TERM_ID,
        snapshot_id=uuid.UUID(snapshot_id),
        assignment=assignment,
        impact=impact,
    )


def _approve_assignment(session_factory, solve_result, registrar, assignment):
    """Create a proposal for `assignment` and approve it: the schedule version."""
    from campus_sat.export.service import approve, create_proposal

    with session_factory() as session:
        proposal = create_proposal(session, None, assignment, solve_result.impact, registrar)
        return approve(session, proposal.id, registrar)


@pytest.fixture()
def approved_version(solve_result, registrar, session_factory):
    return _approve_assignment(
        session_factory, solve_result, registrar, solve_result.assignment
    )


@pytest.fixture()
def approved_version_without_math003(solve_result, registrar, session_factory):
    assignment = solve_result.assignment.without(section_key(TERM_ID, "MATH-101", "003"))
    return _approve_assignment(session_factory, solve_result, registrar, assignment)


# --- test helpers --------------------------------------------------------------


def section_key(term: str, course: str, section: str) -> SectionKey:
    """`campus_sat.export.reconciliation.section_key`, imported on use."""
    from campus_sat.export.reconciliation import section_key as make_section_key

    return make_section_key(term, course, section)


def export(client, registrar: Actor, version) -> dict:
    """POST one export batch; outcomes come back keyed by `SectionKey`."""
    from campus_sat.export.reconciliation import parse_section_ref

    resp = client.post(f"/api/schedule-versions/{version.id}/exports", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    body["outcomes"] = {
        parse_section_ref(ref): outcome for ref, outcome in body["outcomes"].items()
    }
    return body


def materialize_unapproved(solve_result: SolveResult):
    """A schedule version with no approving proposal: export must refuse it."""
    from campus_sat.schedule.versions import ScheduleVersion

    version = ScheduleVersion(
        id=uuid.uuid4(),
        term_id=solve_result.term_id,
        version=1,
        proposal_id=None,
        base_version_id=None,
        snapshot_id=solve_result.snapshot_id,
        payload=solve_result.assignment.payload(),
        impact_report=solve_result.impact.model_dump(mode="json"),
        approved_by=None,
        approved_at=None,
    )
    with solve_result.session_factory() as session:
        session.add(version)
        session.commit()
    return version


def create_unapproved_proposal(
    session_factory, solve_result: SolveResult, registrar: Actor, *, with_impact: bool = True
) -> uuid.UUID:
    """Store a proposal for the solved assignment; return its id."""
    from campus_sat.export.service import create_proposal

    with session_factory() as session:
        proposal = create_proposal(
            session,
            None,
            solve_result.assignment,
            solve_result.impact if with_impact else None,
            registrar,
        )
        return proposal.id


class _DelegatingIB:
    """FakeIB behind the core `IBAdapter` port and `SectionDeletion` only.

    It deliberately implements no `SectionKeyReporting`: export has to fall
    back to the pinned snapshot's keys for what PeopleSoft holds.
    """

    def __init__(self, inner: FakeIB) -> None:
        self.inner = inner
        self.deletion_requests: list[SectionKey] = []

    def fetch_term(self, term_id: str):
        return self.inner.fetch_term(term_id)

    def fetch_students(self, term_id: str):
        return self.inner.fetch_students(term_id)

    def fetch_programs(self, term_id: str):
        return self.inner.fetch_programs(term_id)

    def fetch_course_offerings(self, term_id: str):
        return self.inner.fetch_course_offerings(term_id)

    def fetch_rooms(self, term_id: str):
        return self.inner.fetch_rooms(term_id)

    def fetch_enrollments(self, term_id: str):
        return self.inner.fetch_enrollments(term_id)

    def fetch_faculty(self, term_id: str):
        return self.inner.fetch_faculty(term_id)

    def fetch_requirement_progress(self, term_id: str):
        return self.inner.fetch_requirement_progress(term_id)

    def read_sections(self, term_id: str, keys: list[SectionKey]):
        return self.inner.read_sections(term_id, keys)

    def write_sections(self, term_id: str, writes: list[SectionWriteDTO]):
        return self.inner.write_sections(term_id, writes)

    def delete_sections(self, term_id: str, keys: list[SectionKey]):
        self.deletion_requests.extend(keys)
        return self.inner.delete_sections(term_id, keys)


class _AdapterWithAnUnreadSection(_DelegatingIB):
    """An adapter whose section listing names a section its read omits.

    `section_keys` and `read_sections` are two calls and can disagree: the
    listed section cannot be confirmed enrollment-free. The read leaves the
    listed section out explicitly, so the two calls disagree by construction.
    """

    def __init__(self, inner: FakeIB, unread: SectionKey) -> None:
        super().__init__(inner)
        self.unread = unread

    def section_keys(self, term_id: str) -> list[SectionKey]:
        return [*self.inner.section_keys(term_id), self.unread]

    def read_sections(self, term_id: str, keys: list[SectionKey]):
        return {
            key: record
            for key, record in self.inner.read_sections(term_id, keys).items()
            if key != self.unread
        }


class _RaisingIB(_DelegatingIB):
    """An adapter whose PeopleSoft read raises: a broken IB call in re-validation."""

    def __init__(self, inner: FakeIB, *, on: str) -> None:
        super().__init__(inner)
        self.on = on

    def section_keys(self, term_id: str) -> list[SectionKey]:
        if self.on == "section_keys":
            raise RuntimeError("PeopleSoft section listing failed")
        return self.inner.section_keys(term_id)

    def read_sections(self, term_id: str, keys: list[SectionKey]):
        if self.on == "read_sections":
            raise RuntimeError("PeopleSoft section read failed")
        return self.inner.read_sections(term_id, keys)


def export_via(ib, session_factory, actors, registrar: Actor, version) -> dict:
    """POST one export batch through an app wired to another adapter."""
    from fastapi.testclient import TestClient

    from campus_sat.export.reconciliation import parse_section_ref
    from campus_sat.main import create_app

    app = create_app(ib=ib, session_factory=session_factory, actors=actors)
    resp = TestClient(app).post(
        f"/api/schedule-versions/{version.id}/exports", headers=registrar.headers
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    body["outcomes"] = {
        parse_section_ref(ref): outcome for ref, outcome in body["outcomes"].items()
    }
    return body


# --- the brief's lifecycle tests ------------------------------------------------


def test_export_requires_approval(client, registrar, solve_result):
    version = materialize_unapproved(solve_result)
    assert client.post(f"/api/schedule-versions/{version.id}/exports", headers=registrar.headers).status_code == 409


def test_export_is_idempotent(client, registrar, approved_version, fake_ib):
    first = export(client, registrar, approved_version)
    second = export(client, registrar, approved_version)
    assert all(o == "APPLIED" for o in first["outcomes"].values())
    assert all(o == "ALREADY_APPLIED" for o in second["outcomes"].values())
    assert fake_ib.write_count_for(approved_version) == len(approved_version.sections)  # no duplicate writes


def test_partial_failure_is_reported_not_retried(client, registrar, approved_version, fake_ib):
    fake_ib.fail_keys = {section_key("T1","CHEM-101","002")}
    batch = export(client, registrar, approved_version)
    assert batch["outcomes"][section_key("T1","CHEM-101","002")] == "FAILED"
    assert batch["outcomes"][section_key("T1","CHEM-101","001")] == "APPLIED"


def test_divergence_aborts_before_any_write(client, registrar, approved_version, fake_ib):
    fake_ib.diverge_keys = {section_key("T1","CHEM-101","001")}
    batch = export(client, registrar, approved_version)
    assert all(o == "DIVERGED_SKIPPED" for o in batch["outcomes"].values())
    assert fake_ib.writes == []


def test_section_with_enrollments_is_never_auto_deleted(
    client, registrar, approved_version, fake_ib, approved_version_without_math003
):
    fake_ib.sections_with_enrollments = {section_key("T1","MATH-101","003")}
    batch = export(client, registrar, approved_version_without_math003)
    assert batch["outcomes"][section_key("T1","MATH-101","003")] == "PENDING_REMOVAL"


def test_export_chain_is_auditable(client, registrar, approved_version, audit_rows):
    export(client, registrar, approved_version)
    assert audit_rows.last("EXPORT_RUN").after["approver"] == "registrar"


# --- the approval gate ----------------------------------------------------------


def test_approve_refuses_a_proposal_without_an_impact_report(
    client, registrar, solve_result, session_factory
):
    proposal_id = create_unapproved_proposal(
        session_factory, solve_result, registrar, with_impact=False
    )
    resp = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert resp.status_code == 409, resp.text


def test_approve_creates_an_approved_schedule_version(
    client, registrar, solve_result, session_factory, audit_rows
):
    proposal_id = create_unapproved_proposal(session_factory, solve_result, registrar)
    resp = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["approved_by"] == registrar.actor_id
    assert body["proposal_id"] == str(proposal_id)
    assert body["term_id"] == TERM_ID
    assert body["section_count"] == len(solve_result.assignment.sections)
    entry = audit_rows.last("PROPOSAL_APPROVED")
    assert entry.after["schedule_version_id"] == body["schedule_version_id"]
    assert entry.actor_id == registrar.actor_id


def test_approving_an_already_approved_proposal_is_conflict(
    client, registrar, solve_result, session_factory
):
    proposal_id = create_unapproved_proposal(session_factory, solve_result, registrar)
    first = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert first.status_code == 201, first.text
    again = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert again.status_code == 409, again.text


def test_approve_of_an_unknown_proposal_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.post(f"/api/proposals/{missing}/approve", headers=registrar.headers).status_code
        == 404
    )


def test_export_of_an_unknown_schedule_version_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.post(
            f"/api/schedule-versions/{missing}/exports", headers=registrar.headers
        ).status_code
        == 404
    )


# --- reconciliation -------------------------------------------------------------


def test_reconciliation_report_is_readable(client, registrar, approved_version):
    from campus_sat.export.reconciliation import parse_section_ref

    batch = export(client, registrar, approved_version)
    resp = client.get(f"/api/exports/{batch['export_batch_id']}")
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["export_batch_id"] == batch["export_batch_id"]
    assert report["schedule_version_id"] == str(approved_version.id)
    assert report["approver"] == registrar.actor_id
    assert {parse_section_ref(ref) for ref in report["outcomes"]} == set(batch["outcomes"])
    assert report["summary"]["APPLIED"] == len(approved_version.sections)
    assert report["summary"]["FAILED"] == 0
    assert report["summary"]["PENDING_REMOVAL"] == 0


def test_reading_an_unknown_export_is_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/exports/{missing}").status_code == 404


def test_partial_failure_names_the_failed_section_and_reason(
    client, registrar, approved_version, fake_ib
):
    failed = section_key(TERM_ID, "CHEM-101", "002")
    fake_ib.fail_keys = {failed}
    batch = export(client, registrar, approved_version)
    report = client.get(f"/api/exports/{batch['export_batch_id']}").json()
    assert report["summary"]["FAILED"] == 1
    assert report["summary"]["APPLIED"] == len(approved_version.sections) - 1
    assert report["summary"]["DIVERGED_SKIPPED"] == 0


def test_divergence_marks_every_section_skipped_with_a_reason(
    client, registrar, approved_version, fake_ib
):
    fake_ib.diverge_keys = {section_key(TERM_ID, "MATH-101", "001")}
    batch = export(client, registrar, approved_version)
    report = client.get(f"/api/exports/{batch['export_batch_id']}").json()
    assert report["summary"]["DIVERGED_SKIPPED"] == len(approved_version.sections)
    assert report["summary"]["APPLIED"] == 0
    assert report["reasons"] and all(report["reasons"].values())
    assert fake_ib.writes == []


def test_a_failed_section_is_retried_only_by_an_explicit_new_export(
    client, registrar, approved_version, fake_ib
):
    failed = section_key(TERM_ID, "CHEM-101", "002")
    settled = section_key(TERM_ID, "CHEM-101", "001")
    fake_ib.fail_keys = {failed}

    first = export(client, registrar, approved_version)
    assert first["outcomes"][failed] == "FAILED"
    assert first["outcomes"][settled] == "APPLIED"
    assert fake_ib.write_count_for(approved_version) == len(approved_version.sections)

    # No blind retry inside a batch: a second export while the cause persists
    # leaves the settled sections alone and reports the same failure again.
    second = export(client, registrar, approved_version)
    assert second["outcomes"][failed] == "FAILED"
    assert second["outcomes"][settled] == "ALREADY_APPLIED"

    # The Registrar clears the cause and explicitly runs another batch.
    fake_ib.fail_keys = set()
    third = export(client, registrar, approved_version)
    assert third["outcomes"][failed] == "APPLIED"
    assert third["outcomes"][settled] == "ALREADY_APPLIED"


# --- removal of sections absent from the version --------------------------------


def test_a_stale_section_with_no_enrollments_is_removed(
    client, registrar, approved_version_without_math003, fake_ib
):
    stale = section_key(TERM_ID, "MATH-101", "003")
    batch = export(client, registrar, approved_version_without_math003)
    assert batch["outcomes"][stale] == "APPLIED"
    assert batch["outcomes"][section_key(TERM_ID, "MATH-101", "001")] == "APPLIED"
    assert stale not in fake_ib.seed.sections
    assert all(write.key != stale for write in fake_ib.writes)


def test_an_enrolled_section_pending_removal_is_left_untouched(
    client, registrar, approved_version_without_math003, fake_ib
):
    stale = section_key(TERM_ID, "MATH-101", "003")
    fake_ib.sections_with_enrollments = {stale}
    batch = export(client, registrar, approved_version_without_math003)
    assert batch["outcomes"][stale] == "PENDING_REMOVAL"
    assert stale in fake_ib.seed.sections
    assert all(write.key != stale for write in fake_ib.writes)


def test_a_stale_section_that_was_not_read_is_never_deleted(
    registrar, approved_version, fake_ib, session_factory, actors
):
    from campus_sat.export.reconciliation import section_ref

    unread = section_key(TERM_ID, "PHYS-101", "001")
    adapter = _AdapterWithAnUnreadSection(fake_ib, unread)
    batch = export_via(adapter, session_factory, actors, registrar, approved_version)
    assert batch["outcomes"][unread] == "FAILED"
    assert "cannot confirm" in batch["reasons"][section_ref(unread)]
    assert adapter.deletion_requests == []


@pytest.mark.parametrize("on", ["section_keys", "read_sections"])
def test_a_broken_peoplesoft_read_is_recorded_as_a_failed_batch(
    on, registrar, approved_version, fake_ib, session_factory, actors, audit_rows
):
    """A read that raises during re-validation is a batch, not a 500."""
    adapter = _RaisingIB(fake_ib, on=on)
    batch = export_via(adapter, session_factory, actors, registrar, approved_version)

    assert set(batch["outcomes"]) == set(approved_version.sections)
    assert all(outcome == "FAILED" for outcome in batch["outcomes"].values())
    assert all("PeopleSoft read failed" in reason for reason in batch["reasons"].values())
    assert fake_ib.writes == []  # nothing was written after the failed read
    entry = audit_rows.last("EXPORT_RUN")
    assert entry.after["failure_reason"].startswith("PeopleSoft read failed")
    assert entry.after["summary"]["FAILED"] == len(approved_version.sections)
    assert fake_ib.seed.sections  # PeopleSoft is untouched


def test_fake_ib_read_sections_returns_copies_not_the_fixture(fake_ib):
    key = section_key(TERM_ID, "CHEM-101", "001")
    record = fake_ib.read_sections(TERM_ID, [key])[key]
    assert record is not fake_ib.seed.sections[key]
    record.meeting_times.append("TAMPERED 09:00-10:00")
    assert fake_ib.seed.sections[key].meeting_times == ["MWF 09:00-09:50"]


def test_a_removal_is_idempotent_without_section_key_reporting(
    registrar, approved_version_without_math003, fake_ib, session_factory, actors
):
    stale = section_key(TERM_ID, "MATH-101", "003")
    version = approved_version_without_math003
    adapter = _DelegatingIB(fake_ib)

    first = export_via(adapter, session_factory, actors, registrar, version)
    assert first["outcomes"][stale] == "APPLIED"
    assert adapter.deletion_requests == [stale]
    assert stale not in fake_ib.seed.sections

    second = export_via(adapter, session_factory, actors, registrar, version)
    assert all(o == "ALREADY_APPLIED" for o in second["outcomes"].values())
    assert fake_ib.write_count_for(version) == len(version.sections)
    assert adapter.deletion_requests == [stale]  # the removal is not repeated


# --- sections PeopleSoft does not hold yet --------------------------------------


def test_a_new_section_absent_from_people_soft_is_created(
    client, registrar, solve_result, fake_ib, session_factory
):
    new_key = section_key(TERM_ID, "CHEM-101", "004")
    template = solve_result.assignment.sections[section_key(TERM_ID, "CHEM-101", "001")]
    assignment = solve_result.assignment.model_copy(
        update={
            "sections": {
                **solve_result.assignment.sections,
                new_key: template.model_copy(update={"key": new_key}),
            }
        }
    )
    version = _approve_assignment(session_factory, solve_result, registrar, assignment)
    assert new_key not in fake_ib.seed.sections

    first = export(client, registrar, version)
    assert first["outcomes"][new_key] == "APPLIED"
    assert new_key in fake_ib.seed.sections
    assert export(client, registrar, version)["outcomes"][new_key] == "ALREADY_APPLIED"


# --- access control --------------------------------------------------------------


def test_approve_requires_schedule_approve_capability(
    client, registrar, non_registrar, solve_result, session_factory
):
    proposal_id = create_unapproved_proposal(session_factory, solve_result, registrar)
    denied = client.post(
        f"/api/proposals/{proposal_id}/approve", headers=non_registrar.headers
    )
    assert denied.status_code == 403, denied.text
    allowed = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert allowed.status_code == 201, allowed.text


def test_export_requires_export_run_capability(
    client, registrar, non_registrar, approved_version
):
    denied = client.post(
        f"/api/schedule-versions/{approved_version.id}/exports", headers=non_registrar.headers
    )
    assert denied.status_code == 403, denied.text
    assert export(client, registrar, approved_version)["outcomes"]


def test_approve_and_export_require_an_actor(
    client, registrar, solve_result, approved_version, session_factory
):
    proposal_id = create_unapproved_proposal(session_factory, solve_result, registrar)
    assert client.post(f"/api/proposals/{proposal_id}/approve").status_code == 401
    assert client.post(f"/api/schedule-versions/{approved_version.id}/exports").status_code == 401

"""Seam 2: the Registrar exception editor - governed hand edits of a schedule.

A Registrar hand edit of a section placement (day/time/room/faculty) is a
versioned proposal exactly like a solver change: it carries a solver-computed
impact preview, it waits for explicit approval, it is audited
(`EXCEPTION_EDIT_PROPOSED`), and it is logged as a solver gap (the input
scenario + what the human did) so manual work feeds later solver improvement.

The local re-solve fixes every other placement and measures the edit with the
kernel: the impact preview's numbers are the diff against the schedule being
edited plus the kernel's metrics - never prose.
"""

from __future__ import annotations

import uuid

import pytest

from campus_sat.ib.contracts import EnrollmentDTO
from campus_sat.ib.fake_ib import TermFixture
from campus_sat.schedule.exception_editor import SolverGapRecordView, get_gap_record
from tests.fixtures.options_fixture import (
    TERM_ID,
    ApprovedProposal,
    clash_plan,
    make_options_term,
    prepare_term,
)


# --- fixtures -------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    return make_options_term()


@pytest.fixture()
def approved_proposal(session_factory, client, registrar, term_fixture) -> ApprovedProposal:
    """The approved provisional schedule, after Add/Drop, ready to hand-edit.

    S77 is override-enrolled into CHEM-101-002 while also holding CHEM-101-001:
    both provisionally meet MON 08:00, so the provisional schedule carries one
    Registrar-override clash. S-05 holds both MATH-101 sections (TUE 10:00 and
    WED 08:00: clear of each other).
    """
    prepared = prepare_term(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=clash_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S77", course_id="CHEM-101", section="002", override=True),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-05", course_id="MATH-101", section="001"),
            EnrollmentDTO(student_id="S-05", course_id="MATH-101", section="002"),
        ],
    )
    return ApprovedProposal(
        id=str(prepared.provisional_proposal_id),
        schedule_version_id=prepared.provisional_version_id,
        snapshot_id=prepared.snapshot_id,
    )


class GapLog:
    """Read-only window onto the solver-gap records for assertions."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def get(self, gap_log_id) -> SolverGapRecordView:
        with self._session_factory() as session:
            return get_gap_record(session, uuid.UUID(str(gap_log_id)))


@pytest.fixture()
def gap_log(session_factory) -> GapLog:
    return GapLog(session_factory)


# --- test helpers ---------------------------------------------------------------


def edit(client, registrar, proposal_id, edits) -> dict:
    resp = client.post(
        f"/api/proposals/{proposal_id}/exception-edits",
        json={"edits": list(edits)},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- the brief's lifecycle test ---------------------------------------------------


def test_exception_edit_requires_preview_and_approval_and_logs_gap(
    client, registrar, approved_proposal, audit_rows, gap_log
):
    res = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "start_min": 600}]},
        headers=registrar.headers,
    ).json()
    assert res["requires_approval"] is True and res["impact_preview"]["clashes_created"] >= 0
    assert audit_rows.last("EXCEPTION_EDIT_PROPOSED").entity_id == approved_proposal.id
    assert gap_log.get(res["gap_log_id"]).scenario


# --- what the editor must also hold -----------------------------------------------


def test_the_preview_quantifies_the_clash_the_hand_edit_resolves(client, registrar, approved_proposal):
    res = edit(
        client,
        registrar,
        approved_proposal.id,
        [{"section": "CHEM-101-002", "start_min": 600}],
    )
    preview = res["impact_preview"]
    # S77's override pair clashed at MON 08:00; 10:00 clears it, at the price of a
    # one-hour time shift for the two students enrolled in CHEM-101-002.
    assert preview["clashes_resolved"] == 1
    assert preview["clashes_created"] == 0
    assert preview["students_affected"] == 2
    assert preview["exceptions_resolved"] == 1
    assert preview["exceptions_unresolved"] == 0
    assert preview["drift"]["sections_moved"] == {"CHEM-101-002": "TIME_SHIFT"}
    assert preview["drift"]["students_affected"] == 2
    assert preview["hard_violations"] == 0
    assert preview["overloads"] == []
    assert preview["diagnostic"] is None
    assert preview["soft_penalty"] >= 0
    # The preview carries the same solver-derived components as an option's report.
    assert preview["unmet_demand"] == []  # the pinned projection seats everyone
    assert preview["unplaced_sections"] == []
    assert preview["preference_violations"] == 0  # the pinned setup states no preference


def test_the_edit_is_stored_as_an_unapproved_proposal_derived_from_the_approved_one(
    client, registrar, approved_proposal
):
    res = edit(
        client,
        registrar,
        approved_proposal.id,
        [{"section": "CHEM-101-002", "start_min": 600}],
    )
    assert res["requires_approval"] is True
    resp = client.get(f"/api/proposals/{res['proposal_id']}", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    proposal = resp.json()
    assert proposal["status"] == "PROPOSED"
    assert proposal["approved_by"] is None
    assert proposal["base_version_id"] == str(approved_proposal.schedule_version_id)
    assert proposal["diff"]["changed"] == ["T1|CHEM-101|002"]
    assert proposal["sections"]["T1|CHEM-101|002"]["meeting_times"] == ["MON 10:00-11:00"]
    # The edit is exported through the same approval path as a solver change.
    approved = client.post(
        f"/api/proposals/{res['proposal_id']}/approve", headers=registrar.headers
    )
    assert approved.status_code == 201, approved.text


def test_the_solver_gap_records_the_scenario_and_the_human_action(
    client, registrar, approved_proposal, gap_log
):
    res = edit(
        client,
        registrar,
        approved_proposal.id,
        [{"section": "CHEM-101-002", "start_min": 600}],
    )
    record = gap_log.get(res["gap_log_id"])
    assert record.scenario["term_id"] == TERM_ID
    assert record.scenario["target_proposal_id"] == approved_proposal.id
    assert record.scenario["target_status"] == "APPROVED"
    assert record.human_action["edits"] == [
        {
            "section": "CHEM-101-002",
            "before": {"days": ["MON"], "start_min": 480, "end_min": 540, "room_id": "R2", "faculty_id": "F2"},
            "after": {"days": ["MON"], "start_min": 600, "end_min": 660, "room_id": "R2", "faculty_id": "F2"},
        }
    ]
    assert str(record.proposal_id) == approved_proposal.id
    assert record.new_proposal_id == uuid.UUID(res["proposal_id"])
    # The kernel measured the edited schedule as feasible, free of overloads.
    assert record.solver["hard_feasible"] is True
    assert record.solver["diagnostic"] is None
    assert record.solver["status"] == "FEASIBLE"


def test_an_edit_that_creates_a_student_clash_is_quantified_and_disclosed(
    client, registrar, approved_proposal, gap_log
):
    # MATH-101-002 provisionally meets WED 08:00; moving it onto TUE 10:00 clashes
    # with MATH-101-001 for S-05, who holds both.
    res = edit(
        client,
        registrar,
        approved_proposal.id,
        [{"section": "MATH-101-002", "days": ["TUE"], "start_min": 600}],
    )
    preview = res["impact_preview"]
    assert preview["clashes_created"] == 1
    assert preview["students_affected"] == 1
    # The local re-solve fixes every other placement: the kernel reports the
    # edited schedule hard-infeasible and names the constraint family it can
    # prove a relaxation for, so the preview discloses it instead of hiding it.
    assert preview["diagnostic"] is not None
    assert preview["diagnostic"]["conflicting_constraints"]
    assert preview["diagnostic"]["minimum_relaxations"]
    assert gap_log.get(res["gap_log_id"]).solver["hard_feasible"] is False
    # A hand edit is the Registrar's decision: it is still stored for approval.
    assert res["requires_approval"] is True
    assert (
        client.get(f"/api/proposals/{res['proposal_id']}", headers=registrar.headers).status_code
        == 200
    )


def test_an_edit_of_two_fields_and_a_canonical_section_ref_is_applied_together(
    client, registrar, approved_proposal
):
    res = edit(
        client,
        registrar,
        approved_proposal.id,
        [{"section": "T1|CHEM-101|002", "days": ["THU"], "start_min": 600, "room_id": "R3", "faculty_id": "F3"}],
    )
    proposal = client.get(f"/api/proposals/{res['proposal_id']}", headers=registrar.headers).json()
    section = proposal["sections"]["T1|CHEM-101|002"]
    assert section["meeting_times"] == ["THU 10:00-11:00"]
    assert section["room_id"] == "R3"
    assert section["faculty_id"] == "F3"
    assert res["impact_preview"]["drift"]["sections_moved"] == {"CHEM-101-002": "DAY_CHANGE"}


def test_an_edit_into_an_ineligible_room_is_rejected(client, registrar, approved_proposal, audit_rows):
    resp = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "room_id": "R99"}]},
        headers=registrar.headers,
    )
    assert resp.status_code == 409, resp.text
    assert "R99" in resp.json()["detail"]
    assert audit_rows.last("EXCEPTION_EDIT_REJECTED").entity_id == approved_proposal.id


def test_an_edit_naming_an_unscheduled_section_is_rejected(client, registrar, approved_proposal):
    resp = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-009", "start_min": 600}]},
        headers=registrar.headers,
    )
    assert resp.status_code == 409, resp.text
    assert "CHEM-101-009" in resp.json()["detail"]


def test_a_malformed_edit_is_refused_before_anything_is_recorded(
    client, registrar, approved_proposal, audit_rows
):
    empty = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": []},
        headers=registrar.headers,
    )
    assert empty.status_code == 422, empty.text
    no_change = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002"}]},
        headers=registrar.headers,
    )
    assert no_change.status_code == 422, no_change.text
    unknown_field = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "duration_mins": 90}]},
        headers=registrar.headers,
    )
    assert unknown_field.status_code == 422, unknown_field.text
    not_a_day = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "days": ["FUNDAY"]}]},
        headers=registrar.headers,
    )
    assert not_a_day.status_code == 409, not_a_day.text
    assert "FUNDAY" in not_a_day.json()["detail"]
    assert not [row for row in audit_rows.all() if row.action == "EXCEPTION_EDIT_PROPOSED"]


def test_exception_edits_need_schedule_authority_and_an_existing_proposal(
    client, registrar, non_registrar, approved_proposal
):
    denied = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "start_min": 600}]},
        headers=non_registrar.headers,
    )
    assert denied.status_code == 403, denied.text
    anonymous = client.post(
        f"/api/proposals/{approved_proposal.id}/exception-edits",
        json={"edits": [{"section": "CHEM-101-002", "start_min": 600}]},
    )
    assert anonymous.status_code == 401
    missing = f"/api/proposals/{uuid.uuid4()}/exception-edits"
    assert (
        client.post(
            missing,
            json={"edits": [{"section": "CHEM-101-002", "start_min": 600}]},
            headers=registrar.headers,
        ).status_code
        == 404
    )


def test_an_empty_edit_list_is_audited_before_it_is_refused(
    registrar, approved_proposal, session_factory, audit_rows
):
    """The API refuses an empty edit list (422); the service records its own refusal."""
    from campus_sat.schedule.exception_editor import (
        ExceptionEditInvalid,
        apply_exception_edit,
    )

    with session_factory() as session:
        with pytest.raises(ExceptionEditInvalid):
            apply_exception_edit(session, uuid.UUID(approved_proposal.id), [], registrar)

    entry = audit_rows.last("EXCEPTION_EDIT_REJECTED")
    assert entry.entity == "schedule_proposal"
    assert entry.entity_id == approved_proposal.id
    assert entry.after["edits"] == []
    assert "at least one section edit" in entry.after["reason"]
    assert entry.actor_id == registrar.actor_id

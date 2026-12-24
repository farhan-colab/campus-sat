"""Seam 1: final approval, export and rollback (Task 9).

Term `T1` runs the whole Phase 1 chain against FakeIB: Snapshot 1, a published
setup, a projection (CHEM-101 x2, MATH-101 x2), a provisionally approved schedule
(v1) exported to PeopleSoft, then Add/Drop's Snapshot 2, a weight-profile options
comparison, a Registrar hand edit of one option and that edit's approval and
export as the final schedule (v2). `approved_exported_v2` is that final schedule.

- **Approval of an option.** An option's schedule cannot reach PeopleSoft until
  the Registrar approves *that* option: a schedule version materialised from the
  option with no approval behind it is refused (409), and approving the option
  pins the option's own immutable impact report on the version it creates.
- **Rollback.** Rolling back from v2 is a *new proposal* - `proposed` is v1's
  assignment, `base` is v2 - so it takes the same approve + export cycle, and
  PeopleSoft then holds v1's placement again. The proposal pins the freshest
  frozen picture of the term's sections the ledger holds (its latest
  enrolment-phase snapshot): pre-export re-validation compares PeopleSoft to it,
  so the Registrar refreshes that picture after v2's export - v2 moved a section
  v1 had placed elsewhere, which is exactly the divergence gate's business.
- **Section history.** `GET /api/sections/{term}/{course}/{section}/history` is
  the audit ledger joined by section key: the projection's projected section, its
  provisional export, its final export.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from campus_sat.ib.contracts import EnrollmentDTO
from campus_sat.ib.fake_ib import FakeIB, TermFixture
from campus_sat.schedule.versions import (
    ImpactReport,
    ScheduleAssignment,
    ScheduleProposal,
    ScheduleVersion,
    section_key,
)
from tests.fixtures.options_fixture import (
    TERM_ID,
    make_options_term,
    options_plan,
    setup_payload,
)

if TYPE_CHECKING:
    from campus_sat.rbac.capabilities import Actor

#: The Registrar's seat-per-section assumptions for the projected term.
SECTION_CAPACITY = {"CHEM-101": 6, "MATH-101": 6}
#: Add/Drop's actual enrollments, in Snapshot 2.
ENROLLMENTS = (
    EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
    EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="002"),
    EnrollmentDTO(student_id="S-03", course_id="MATH-101", section="001"),
)
#: The hand edit that makes the final schedule differ from the provisional: it
#: moves CHEM-101-001 from the provisional MON 08:00 to THU 10:00.
HAND_EDIT = {"section": "CHEM-101-001", "days": ["THU"], "start_min": 600}


# --- fixtures --------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_options_term()


@pytest.fixture(autouse=True)
def remembered_session_factory(session_factory):
    """Hand `latest_proposal()` the shared in-memory database."""
    global _SESSION_FACTORY
    _SESSION_FACTORY = session_factory
    yield
    _SESSION_FACTORY = None


@dataclass(frozen=True)
class Provenance:
    """The provisionally approved, exported schedule (v1) and its pinned snapshots."""

    version: ScheduleVersion
    proposal_id: uuid.UUID
    snapshot_id: uuid.UUID
    snapshot2_id: uuid.UUID
    projection_version_id: uuid.UUID


@dataclass(frozen=True)
class Option:
    """One weight-profile option, as the options comparison returned it."""

    option_id: uuid.UUID
    profile_id: str
    proposal_id: uuid.UUID
    status: str
    impact: dict


@pytest.fixture()
def exported_provisional(client, registrar, session_factory, term_fixture) -> Provenance:
    """Snapshot 1 -> setup -> projection -> v1 approved and exported -> Snapshot 2."""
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
            "section_capacity": SECTION_CAPACITY,
        },
        headers=registrar.headers,
    )
    assert projection.status_code == 201, projection.text
    assert {
        course["course_id"]: course["sections"] for course in projection.json()["courses"]
    } == {"CHEM-101": 2, "MATH-101": 2}

    sections = {
        key: planned.write(key)
        for planned in options_plan()
        for key in [section_key(TERM_ID, planned.course_id, planned.section)]
    }
    assignment = ScheduleAssignment(
        term_id=TERM_ID, snapshot_id=uuid.UUID(first["snapshot_id"]), sections=sections
    )
    from campus_sat.export.service import approve, create_proposal

    with session_factory() as session:
        proposal = create_proposal(
            session, None, assignment, ImpactReport(section_count=len(sections)), registrar
        )
        version = approve(session, proposal.id, registrar)
        proposal_id = proposal.id

    # The provisional schedule reaches PeopleSoft before Add/Drop closes.
    provisional_export = export(client, registrar, version)
    assert all(outcome == "APPLIED" for outcome in provisional_export["outcomes"].values())

    # Add/Drop closes: the term's actual enrollments reach IB and Snapshot 2 is
    # pulled - from now on it records what PeopleSoft holds, which is v1.
    term_fixture.enrollments = list(ENROLLMENTS)
    second = client.post(
        f"/api/terms/{TERM_ID}/snapshots", params={"phase": "enrollment"}, headers=registrar.headers
    )
    assert second.status_code == 201, second.text
    assert second.json()["phase"] == "enrollment"
    return Provenance(
        version=version,
        proposal_id=proposal_id,
        snapshot_id=uuid.UUID(first["snapshot_id"]),
        snapshot2_id=uuid.UUID(second.json()["snapshot_id"]),
        projection_version_id=uuid.UUID(projection.json()["projection_version_id"]),
    )


@pytest.fixture()
def v1(exported_provisional) -> ScheduleVersion:
    """The provisionally approved schedule in force (and in PeopleSoft)."""
    return exported_provisional.version


@pytest.fixture()
def option(exported_provisional, client, registrar) -> Option:
    """One feasible weight-profile option over Snapshot 2: an unapproved proposal."""
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": ["least-disruption"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    body = next(iter(resp.json()["options"].values()))
    assert body["status"] == "FEASIBLE", body
    return Option(
        option_id=uuid.UUID(body["option_id"]),
        profile_id=body["profile_id"],
        proposal_id=uuid.UUID(body["proposal_id"]),
        status=body["status"],
        impact=body["impact"],
    )


@pytest.fixture()
def approved_exported_v2(client, registrar, option) -> ScheduleVersion:
    """v2: the option hand-edited by the Registrar, approved and exported.

    The hand edit is what makes the final schedule differ from the provisional:
    CHEM-101-001 moves off its MON 08:00 placement, so rolling back to v1 has a
    placement to restore.
    """
    edited = client.post(
        f"/api/proposals/{option.proposal_id}/exception-edits",
        json={"edits": [HAND_EDIT]},
        headers=registrar.headers,
    )
    assert edited.status_code == 201, edited.text
    approved = approve(client, registrar, edited.json()["proposal_id"])
    batch = export(client, registrar, approved)
    assert all(outcome == "APPLIED" for outcome in batch["outcomes"].values()), batch
    return schedule_version(approved["schedule_version_id"])


# --- test helpers -----------------------------------------------------------------


_SESSION_FACTORY: sessionmaker | None = None


def schedule_version(schedule_version_id: str | uuid.UUID) -> ScheduleVersion:
    """One schedule version row, read from the shared in-memory database."""
    with _SESSION_FACTORY() as session:
        return session.get(ScheduleVersion, uuid.UUID(str(schedule_version_id)))


def latest_proposal() -> ScheduleProposal:
    """The proposal created most recently (the rollback's own)."""
    with _SESSION_FACTORY() as session:
        return session.scalar(
            select(ScheduleProposal).order_by(ScheduleProposal.created_at.desc()).limit(1)
        )


def approve(client, registrar: Actor, target) -> dict:
    """POST one approval for a proposal (its id or its row); returns the version."""
    proposal_id = target if isinstance(target, str) else target.id
    resp = client.post(f"/api/proposals/{proposal_id}/approve", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def export(client, registrar: Actor, target) -> dict:
    """POST one export batch for the approved schedule `target` names or is."""
    if isinstance(target, dict):
        version_id = target["schedule_version_id"]
    elif isinstance(target, ScheduleVersion):
        version_id = target.id
    else:
        version_id = target
    resp = client.post(
        f"/api/schedule-versions/{version_id}/exports", headers=registrar.headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def key_for(section_id: str) -> object:
    """The `(Term, Course, Section)` key a kernel section id (`CHEM-101-001`) names."""
    course_id, _, section = section_id.rpartition("-")
    return section_key(TERM_ID, course_id, section)


def pattern_for(schedule, section_id: str) -> str:
    """The weekly meeting pattern one section holds, in PeopleSoft or a version.

    Both hold the same `(Term, Course, Section)` -> section shape, so the pattern
    a schedule version asks for and the pattern PeopleSoft holds compare directly.
    """
    key = key_for(section_id)
    if isinstance(schedule, FakeIB):
        return ",".join(schedule.seed.sections[key].meeting_times)
    return ",".join(schedule.sections[key].meeting_times)


def unapproved_version_for(session_factory, option: Option) -> uuid.UUID:
    """A schedule version carrying the option's schedule with no approval behind it."""
    with session_factory() as session:
        proposal = session.get(ScheduleProposal, option.proposal_id)
        version = ScheduleVersion(
            id=uuid.uuid4(),
            term_id=proposal.term_id,
            version=99,
            proposal_id=None,
            base_version_id=None,
            snapshot_id=proposal.snapshot_id,
            payload=proposal.proposed,
            impact_report=None,
            approved_by=None,
            approved_at=None,
        )
        session.add(version)
        session.commit()
        return version.id


def record_option(
    session_factory, option: Option, *, status: str, actor: Actor
) -> uuid.UUID:
    """Store an option record of another status (an infeasible option has none)."""
    from campus_sat.schedule.options import ScheduleOptionRow

    option_id = uuid.uuid4()
    with session_factory() as session:
        session.add(
            ScheduleOptionRow(
                id=option_id,
                term_id=TERM_ID,
                profile_id="faculty-friendly",
                proposal_id=None if status == "INFEASIBLE" else option.proposal_id,
                status=status,
                impact_report=option.impact,
                created_by=actor.actor_id,
            )
        )
        session.commit()
    return option_id


# --- the brief's lifecycle tests ---------------------------------------------------


def test_final_export_requires_approval_of_exact_option(client, registrar, option, session_factory):
    """The option's schedule reaches PeopleSoft only once the Registrar approves it."""
    version_id = unapproved_version_for(session_factory, option)
    assert (
        client.post(
            f"/api/schedule-versions/{version_id}/exports", headers=registrar.headers
        ).status_code
        == 409
    )


def test_approving_the_option_pins_its_impact_and_authorises_the_final_export(
    client, registrar, option, audit_rows
):
    resp = client.post(f"/api/options/{option.option_id}/approve", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["proposal_id"] == str(option.proposal_id)
    assert body["approved_by"] == registrar.actor_id
    assert body["section_count"] == 4
    # Approval pins the option's own impact report on the immutable version.
    assert body["impact_report"]["section_count"] == option.impact["section_count"]
    assert body["impact_report"]["drift"] == option.impact["drift"]
    entry = audit_rows.last("OPTION_APPROVED")
    assert entry.entity_id == str(option.option_id)
    assert entry.after["schedule_version_id"] == body["schedule_version_id"]

    batch = export(client, registrar, body)
    assert all(outcome == "APPLIED" for outcome in batch["outcomes"].values()), batch


def test_rollback_restores_predecessor_and_reexports(
    client, registrar, approved_exported_v2, v1, fake_ib
):
    # v2 moved CHEM-101-001, and v2's export applied that move to PeopleSoft.
    assert pattern_for(fake_ib, "CHEM-101-001") != pattern_for(v1, "CHEM-101-001")

    # The Registrar refreshes the frozen picture of PeopleSoft before re-pushing
    # an older placement: pre-export re-validation compares PeopleSoft to it.
    refreshed = client.post(
        f"/api/terms/{TERM_ID}/snapshots", params={"phase": "enrollment"}, headers=registrar.headers
    )
    assert refreshed.status_code == 201, refreshed.text

    rolled = client.post(
        f"/api/schedule-versions/{approved_exported_v2.id}/rollback", headers=registrar.headers
    )
    assert rolled.status_code == 201, rolled.text
    assert rolled.json()["base_version_id"] == str(approved_exported_v2.id)
    assert rolled.json()["status"] == "PROPOSED"

    pending = latest_proposal()
    approved = approve(client, registrar, pending)
    batch = export(client, registrar, approved)
    assert pattern_for(fake_ib, "CHEM-101-001") == pattern_for(v1, "CHEM-101-001")
    assert all(o in {"APPLIED", "ALREADY_APPLIED"} for o in batch["outcomes"].values())

    # Once the restored schedule is in force, the term's schedule has moved past
    # v2: rolling back from v2 again would silently revert the rollback.
    stale = client.post(
        f"/api/schedule-versions/{approved_exported_v2.id}/rollback", headers=registrar.headers
    )
    assert stale.status_code == 409, stale.text


def test_section_history_reconstructs_full_chain(
    client, registrar, approved_exported_v2, audit_rows
):
    history = client.get(f"/api/sections/{TERM_ID}/CHEM-101/001/history").json()
    actions = [e["action"] for e in history]
    assert actions[0] in {"PROJECTED", "PROJECTION_OVERRIDDEN"}
    assert "PROVISIONAL_EXPORTED" in actions and actions[-1] == "FINAL_EXPORTED"


# --- the approval gate over options ------------------------------------------------


def test_approving_an_infeasible_option_is_refused(client, registrar, option, session_factory):
    """An infeasible option has no schedule to approve: it comes back with its diagnostic."""
    infeasible_id = record_option(session_factory, option, status="INFEASIBLE", actor=registrar)
    resp = client.post(f"/api/options/{infeasible_id}/approve", headers=registrar.headers)
    assert resp.status_code == 409, resp.text


def test_approving_an_option_twice_is_conflict(client, registrar, option):
    first = client.post(f"/api/options/{option.option_id}/approve", headers=registrar.headers)
    assert first.status_code == 201, first.text
    again = client.post(f"/api/options/{option.option_id}/approve", headers=registrar.headers)
    assert again.status_code == 409, again.text


def test_approving_an_unknown_option_is_404(client, registrar):
    missing = uuid.uuid4()
    assert (
        client.post(f"/api/options/{missing}/approve", headers=registrar.headers).status_code == 404
    )


def test_approving_an_option_needs_schedule_approve_and_an_actor(
    client, registrar, non_registrar, option
):
    denied = client.post(
        f"/api/options/{option.option_id}/approve", headers=non_registrar.headers
    )
    assert denied.status_code == 403, denied.text
    assert client.post(f"/api/options/{option.option_id}/approve").status_code == 401
    allowed = client.post(f"/api/options/{option.option_id}/approve", headers=registrar.headers)
    assert allowed.status_code == 201, allowed.text


# --- rollback: what it refuses ------------------------------------------------------


def test_rollback_of_an_unknown_version_is_404(client, registrar):
    missing = uuid.uuid4()
    assert (
        client.post(
            f"/api/schedule-versions/{missing}/rollback", headers=registrar.headers
        ).status_code
        == 404
    )


def test_rollback_of_the_first_schedule_has_no_predecessor(
    client, registrar, exported_provisional, v1
):
    """The provisional schedule superseded nothing: there is nothing to roll back to."""
    resp = client.post(
        f"/api/schedule-versions/{v1.id}/rollback", headers=registrar.headers
    )
    assert resp.status_code == 409, resp.text


def test_rollback_of_an_unapproved_version_is_refused(client, registrar, option, session_factory):
    version_id = unapproved_version_for(session_factory, option)
    resp = client.post(
        f"/api/schedule-versions/{version_id}/rollback", headers=registrar.headers
    )
    assert resp.status_code == 409, resp.text


def test_a_missing_base_version_is_a_conflict_not_an_unknown_schedule_version(
    client, registrar, option, session_factory
):
    """The base version is a stored reference: a missing one never blames the path."""
    approved = approve(client, registrar, str(option.proposal_id))
    version_id = uuid.UUID(approved["schedule_version_id"])
    missing_base = uuid.uuid4()
    with session_factory() as session:
        version = session.get(ScheduleVersion, version_id)
        version.base_version_id = missing_base
        session.commit()
    try:
        resp = client.post(
            f"/api/schedule-versions/{version_id}/rollback", headers=registrar.headers
        )
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert str(missing_base) in detail
        assert "unknown schedule version" not in detail  # never blames the path param
    finally:
        with session_factory() as session:
            version = session.get(ScheduleVersion, version_id)
            version.base_version_id = None
            session.commit()


def test_rollback_needs_schedule_approve_and_an_actor(
    client, registrar, non_registrar, approved_exported_v2
):
    denied = client.post(
        f"/api/schedule-versions/{approved_exported_v2.id}/rollback", headers=non_registrar.headers
    )
    assert denied.status_code == 403, denied.text
    assert (
        client.post(f"/api/schedule-versions/{approved_exported_v2.id}/rollback").status_code == 401
    )
    allowed = client.post(
        f"/api/schedule-versions/{approved_exported_v2.id}/rollback", headers=registrar.headers
    )
    assert allowed.status_code == 201, allowed.text


# --- section history and the audit ledger ------------------------------------------


def test_section_history_is_per_section_and_shows_the_applied_placement(
    client, registrar, approved_exported_v2, v1
):
    history = client.get(f"/api/sections/{TERM_ID}/CHEM-101/001/history").json()
    final = history[-1]
    assert final["entity"] == "section"
    assert final["actor_id"] == registrar.actor_id
    # The last row says what PeopleSoft was actually given: the hand edit's
    # placement, not the provisional one the same section had before it.
    assert final["after"]["meeting_times"] == list(
        approved_exported_v2.sections[key_for("CHEM-101-001")].meeting_times
    )
    assert final["after"]["meeting_times"] != list(
        v1.sections[key_for("CHEM-101-001")].meeting_times
    )
    assert final["action"] == "FINAL_EXPORTED"
    assert final["after"]["schedule_version_id"] == str(approved_exported_v2.id)
    # A section the projection never produced has no history at all.
    assert client.get(f"/api/sections/{TERM_ID}/CHEM-101/009/history").json() == []
    # A course the projection did not offer is no different: an empty chain.
    assert client.get(f"/api/sections/{TERM_ID}/PHYS-999/001/history").json() == []


def test_audit_ledger_lists_newest_first_and_filters(
    client, registrar, non_registrar, actors, approved_exported_v2
):
    from campus_sat.rbac.capabilities import Actor, Capability

    listed = client.get("/api/audit", headers=registrar.headers)
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert [row["audit_id"] for row in rows] == sorted(
        (row["audit_id"] for row in rows), reverse=True
    )
    assert "FINAL_EXPORTED" in {row["action"] for row in rows}

    filtered = client.get(
        "/api/audit", params={"action": "FINAL_EXPORTED", "limit": 2}, headers=registrar.headers
    )
    assert filtered.status_code == 200
    assert all(row["action"] == "FINAL_EXPORTED" for row in filtered.json())
    assert len(filtered.json()) <= 2

    by_section = client.get(
        "/api/audit", params={"entity": "section"}, headers=registrar.headers
    ).json()
    assert all(row["entity"] == "section" for row in by_section)

    # Reading the ledger is audit data: AUDIT_VIEW is required, and an actor.
    assert client.get("/api/audit").status_code == 401
    assert client.get("/api/audit", headers=non_registrar.headers).status_code == 200
    actors.register(
        Actor(
            actor_id="solver-only",
            display_name="Solver only",
            capabilities=frozenset({Capability.SOLVE_RUN}),
        )
    )
    assert client.get("/api/audit", headers={"X-Actor-Id": "solver-only"}).status_code == 403

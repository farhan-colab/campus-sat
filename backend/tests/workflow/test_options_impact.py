"""Seam 1: weight-profile options with solver-derived impact reports.

Term `T1` is provisionally approved and Add/Drop has closed, so Snapshot 2 holds
the actual enrollments. An options comparison runs the Task 7 re-optimisation
once per named weight profile over the same snapshot: every feasible profile
becomes an unapproved proposal whose impact report is computed by diffing its
assignment against the provisional schedule and from the kernel's own metrics -
never from prose. A profile the term cannot be solved under is shown in place
with its diagnostic and does not block the comparison.

The provisional schedules here are hand-built so each test states the clash or
drift the impact report must quantify exactly.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from campus_sat.db.models import ProjectionVersion
from campus_sat.ib.contracts import EnrollmentDTO
from campus_sat.ib.fake_ib import TermFixture
from campus_sat.schedule.impact import ImpactReport, compute_impact
from campus_sat.solver.kernel import CONTACT_HOURS
from campus_sat.solver.models import SolveMetrics
from tests.fixtures.options_fixture import (
    TERM_ID,
    PreparedTerm,
    clash_plan,
    make_options_term,
    options_plan,
    prepare_term,
    setup_payload,
    single_faculty_plan,
)


# --- fixtures -------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_options_term()


@pytest.fixture()
def snapshot2(session_factory, client, registrar, term_fixture) -> PreparedTerm:
    """Two students in CHEM-101-002 (whose provisional start is off the grid)."""
    return prepare_term(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=options_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-04", course_id="MATH-101", section="001"),
            EnrollmentDTO(student_id="S-05", course_id="MATH-101", section="002"),
        ],
    )


@pytest.fixture()
def snapshot2_with_known_clash(
    session_factory, client, registrar, term_fixture
) -> PreparedTerm:
    """Three students hold CHEM-101-001 and CHEM-101-002, both provisionally MON 08:00."""
    return prepare_term(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=clash_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="002"),
        ],
    )


@pytest.fixture()
def snapshot2_with_unmet_demand(
    session_factory, client, registrar, term_fixture
) -> PreparedTerm:
    """The projection budgets one CHEM-101 section for twelve students.

    Six seats against twelve eligible students: the pinned projection carries six
    students of unmet demand for CHEM-101, and MATH-101 (two sections, twelve
    seats) carries none. The provisional schedule still holds its four sections.
    """
    return prepare_term(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=options_plan(),
        enrollments=[
            EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-02", course_id="CHEM-101", section="002"),
            EnrollmentDTO(student_id="S-03", course_id="CHEM-101", section="001"),
            EnrollmentDTO(student_id="S-04", course_id="MATH-101", section="001"),
            EnrollmentDTO(student_id="S-05", course_id="MATH-101", section="002"),
        ],
        instructor_capacity={"CHEM-101": 1},
    )


@pytest.fixture()
def impossible_snapshot2(session_factory, client, registrar, term_fixture) -> PreparedTerm:
    """A term only one instructor is qualified for, against a three-hour limit.

    Four one-hour sections need four contact hours: no overload-free schedule
    exists, so a profile that refuses to overload is infeasible on it.
    """
    term_fixture.faculty = [member for member in term_fixture.faculty if member.faculty_id == "F1"]
    term_fixture.rooms = [room for room in term_fixture.rooms if room.room_id in ("R1", "R2", "R3")]
    return prepare_term(
        session_factory,
        client,
        registrar,
        term_fixture,
        plan=single_faculty_plan(),
        setup=setup_payload(faculty_ids=("F1",), contact_hour_limit=3),
        instructor_capacity={"CHEM-101": 2, "MATH-101": 2},
        enrollments=[EnrollmentDTO(student_id="S-01", course_id="CHEM-101", section="001")],
    )


# --- test helpers ---------------------------------------------------------------


def generate(
    client,
    registrar,
    *,
    profile_ids=("least-disruption", "faculty-friendly"),
    allow_day_changes_for=(),
) -> dict:
    """POST one options comparison; returns the options keyed by profile id."""
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={
            "profile_ids": list(profile_ids),
            "allow_day_changes_for": list(allow_day_changes_for),
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["options"]


def first_option(client, registrar, **kwargs) -> dict:
    """The first requested profile's option: the option the fixture names."""
    profile_ids = kwargs.pop("profile_ids", ("least-disruption",))
    return next(iter(generate(client, registrar, profile_ids=profile_ids, **kwargs).values()))


# --- the brief's lifecycle tests ------------------------------------------------


def test_two_profiles_compared_and_impact_solver_derived(client, registrar, snapshot2):
    options = client.post(
        "/api/terms/T1/options",
        json={"profile_ids": ["least-disruption", "faculty-friendly"]},
        headers=registrar.headers,
    ).json()["options"]
    assert set(options) == {"least-disruption", "faculty-friendly"}
    assert options["least-disruption"]["impact"] != options["faculty-friendly"]["impact"]
    assert all(o["impact"]["clashes_created"] >= 0 for o in options.values())


def test_known_clash_fix_is_exactly_quantified(client, registrar, snapshot2_with_known_clash):
    opt = first_option(client, registrar, allow_day_changes_for=["CHEM-101-002"])
    assert opt["impact"]["clashes_resolved"] == 3
    assert opt["impact"]["students_affected"] == 3


def test_infeasible_profile_shown_in_place(client, registrar, impossible_snapshot2):
    options = generate(client, registrar)
    assert options["faculty-friendly"]["status"] == "INFEASIBLE" and options["faculty-friendly"][
        "diagnostic"
    ]
    assert options["least-disruption"]["status"] == "FEASIBLE"  # comparison not blocked


# --- what the comparison must also hold -------------------------------------------


def test_an_infeasible_profile_gets_no_proposal_and_names_its_conflict(
    client, registrar, impossible_snapshot2
):
    options = generate(client, registrar)
    infeasible = options["faculty-friendly"]
    assert infeasible["proposal_id"] is None
    assert CONTACT_HOURS in infeasible["diagnostic"]["conflicting_constraints"]

    feasible = options["least-disruption"]
    assert feasible["proposal_id"]
    # The overload the kernel had to allow is reported as a solver metric.
    assert [overload["faculty_id"] for overload in feasible["impact"]["overloads"]] == ["F1"]
    assert feasible["impact"]["overloads"][0]["excess_hours"] == 1.0


def test_every_feasible_option_is_an_unapproved_proposal_against_the_provisional(
    client, registrar, snapshot2
):
    options = generate(client, registrar)
    for option in options.values():
        assert option["status"] == "FEASIBLE"
        resp = client.get(f"/api/proposals/{option['proposal_id']}", headers=registrar.headers)
        assert resp.status_code == 200, resp.text
        proposal = resp.json()
        assert proposal["status"] == "PROPOSED"
        assert proposal["approved_by"] is None
        assert proposal["base_version_id"] == str(snapshot2.provisional_version_id)
        assert proposal["snapshot_id"] == str(snapshot2.snapshot_id)
        assert proposal["section_count"] == 4
        # The same diff for both profiles: the same snapshot, the same sections.
        assert proposal["diff"]["added"] == [] and proposal["diff"]["removed"] == []


def test_the_impact_report_diff_is_the_solver_assignment_against_the_provisional(
    client, registrar, snapshot2
):
    option = first_option(client, registrar)
    impact = option["impact"]
    # CHEM-101-002's provisional 09:00 start is not on the grid: it moved in time,
    # keeping its days, and the two students enrolled in it are affected by that.
    assert impact["drift"]["sections_moved"] == {"CHEM-101-002": "TIME_SHIFT"}
    assert impact["drift"]["students_affected"] == 2
    assert impact["students_affected"] == 2
    assert impact["clashes_created"] == 0
    assert impact["clashes_resolved"] == 0
    assert impact["faculty_affected"] == 1  # whoever the option puts on the moved section
    assert impact["rooms_affected"] == 1  # ... and the one room it meets in
    assert impact["section_count"] == 4
    assert impact["hard_violations"] == 0
    # Utilisation is the share of B01's rooms' weekly teaching minutes the option
    # uses: four one-hour meetings against 5 teaching days x 480 grid minutes per
    # room, in four rooms of B01.
    utilisation = impact["utilisation_by_building"]
    assert set(utilisation) == {"B01"}
    assert 0.0 < utilisation["B01"] < 1.0


def test_the_profiles_choose_different_schedules_when_a_day_change_is_exempted(
    client, registrar, snapshot2
):
    """The weights move the schedule itself, not just the score it is given.

    With CHEM-101-002 exempted from the no-day-change rule, the least-disruption
    profile keeps its two consecutive teaching days and pays the time shift,
    while the faculty-friendly profile buys a non-consecutive day pair instead.
    """
    options = generate(client, registrar, allow_day_changes_for=["CHEM-101-002"])
    least = options["least-disruption"]["impact"]
    faculty = options["faculty-friendly"]["impact"]
    assert least["drift"]["sections_moved"]["CHEM-101-002"] == "TIME_SHIFT"
    assert faculty["drift"]["sections_moved"]["CHEM-101-002"] == "DAY_CHANGE"
    assert least["soft_penalty"] != faculty["soft_penalty"]


def test_options_require_solve_run_capability_and_an_actor(
    client, non_registrar, registrar, snapshot2
):
    denied = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": ["least-disruption"]},
        headers=non_registrar.headers,
    )
    assert denied.status_code == 403, denied.text
    anonymous = client.post(f"/api/terms/{TERM_ID}/options", json={"profile_ids": ["balanced"]})
    assert anonymous.status_code == 401
    assert generate(client, registrar, profile_ids=("balanced",))["balanced"]["status"] == "FEASIBLE"


def test_options_need_an_approved_schedule(client, registrar, term_fixture):
    no_schedule = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": ["least-disruption"]},
        headers=registrar.headers,
    )
    assert no_schedule.status_code == 409, no_schedule.text
    assert "approved schedule" in no_schedule.json()["detail"]


def test_an_unknown_profile_id_is_rejected(client, registrar, snapshot2):
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": ["least-disruption", "mystery-profile"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text
    assert "mystery-profile" in resp.json()["detail"]


def test_balanced_is_a_built_in_profile(client, registrar, snapshot2):
    options = generate(client, registrar, profile_ids=("balanced",))
    assert options["balanced"]["profile_id"] == "balanced"
    assert options["balanced"]["option_id"]


# --- what a comparison refuses, and what it records ------------------------------


def test_a_cancelled_profile_solve_is_refused_not_reported_as_infeasible(
    client, registrar, snapshot2, monkeypatch
):
    """A solve with no schedule and no diagnosis is an error, not INFEASIBLE."""
    from campus_sat.schedule import options as schedule_options
    from campus_sat.solver.models import SolveMetrics, SolveOutput

    cancelled = SolveOutput(
        status="CANCELLED",
        assignment=None,
        metrics=SolveMetrics(hard_violations=0, soft_penalty=0.0, runtime_seconds=0.0),
    )
    monkeypatch.setattr(
        schedule_options, "solve", lambda solve_input, config=None: cancelled
    )
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": ["least-disruption"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "'CANCELLED'" in detail  # the kernel's actual verdict is named
    assert "options" not in resp.json()  # no option labelled INFEASIBLE is returned


def test_an_empty_profile_selection_is_refused(client, registrar, snapshot2, session_factory):
    from campus_sat.rbac.capabilities import Actor, Capability
    from campus_sat.schedule.options import NoWeightProfilesSelected, generate_options

    actor = Actor(
        actor_id="registrar",
        display_name="Registrar",
        capabilities=frozenset(Capability),
    )
    with session_factory() as session:
        with pytest.raises(NoWeightProfilesSelected):
            generate_options(session, client.app.state.ib, TERM_ID, [], actor)

    # The request model enforces the same rule at the API boundary.
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={"profile_ids": []},
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text


def test_an_unknown_allow_day_changes_id_is_refused(client, registrar, snapshot2):
    resp = client.post(
        f"/api/terms/{TERM_ID}/options",
        json={
            "profile_ids": ["least-disruption"],
            "allow_day_changes_for": ["CHEM-101-009"],
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text
    assert "CHEM-101-009" in resp.json()["detail"]


# --- the spec's unmet demand, carried from the projection ---------------------------


def test_a_fully_seated_projection_reports_no_unmet_demand(client, registrar, snapshot2):
    impact = first_option(client, registrar)["impact"]
    # Twelve students, two sections of six seats per course: nothing unmet.
    assert impact["unmet_demand"] == []
    assert impact["unplaced_sections"] == []


def test_the_projections_unmet_demand_is_carried_on_a_feasible_options_impact(
    client, registrar, snapshot2_with_unmet_demand, session_factory
):
    """The pinned projection's unmet demand, not the kernel's (always empty) one."""
    with session_factory() as session:
        projection = session.scalar(
            select(ProjectionVersion)
            .where(ProjectionVersion.term_id == TERM_ID)
            .order_by(ProjectionVersion.version.desc())
            .limit(1)
        )
        pinned = projection.payload["courses"]["CHEM-101"]["unmet_by_tier"]

    impact = first_option(client, registrar)["impact"]
    assert impact["unmet_demand"] == [
        {"course_id": "CHEM-101", "unmet_by_tier": pinned, "students": 6}
    ]
    assert sum(pinned.values()) == 6  # one section's six seats against twelve students
    assert impact["unplaced_sections"] == []  # the kernel placed every section


# --- the spec's faculty preference violations, itemised ----------------------------


def test_the_report_itemises_the_preference_violations_the_kernel_prices():
    """The kernel's preference component is surfaced, not buried in the blend."""
    metrics = SolveMetrics(
        hard_violations=0,
        soft_penalty=3.0,
        runtime_seconds=0.0,
        preference_violations=2,
    )
    assert ImpactReport.from_solve(metrics).preference_violations == 2
    report = compute_impact(reference=None, option={}, metrics=metrics)
    assert report.preference_violations == 2


def test_an_option_impact_report_carries_the_preference_violation_count(
    client, registrar, snapshot2
):
    # The Phase 1 pinned setup publishes no preferred teaching days, so the
    # kernel reports none - the field is on the contract either way.
    impact = first_option(client, registrar)["impact"]
    assert impact["preference_violations"] == 0

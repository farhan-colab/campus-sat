"""Seam 1: tiered per-course section projection, exercised through FastAPI + FakeIB.

Projection is per course, not load-aware: one student may count as demand for
several eligible courses in the same term. The term fixture below is built for
that: the level-1 cohort needs CHEM-101, MATH-101 and PHY-101 at once.
"""

from __future__ import annotations

import pytest

from campus_sat.ib.contracts import (
    CourseOfferingDTO,
    FacultyDTO,
    ProgramDTO,
    RequirementProgressDTO,
)
from campus_sat.ib.fake_ib import FakeIB, TermFixture
from campus_sat.projection.tiers import Tier
from tests.fixtures.term_fixture import make_student

TERM_ID = "2026-FALL"
PROGRAM_ID = "P1"

#: Size of the level-1 on-plan cohort. Big enough that one 30-seat CHEM-101
#: section cannot serve them all, which is the scarcity scenario.
ON_PLAN_CHEM101 = 35

#: The program's study plan: level -> the courses that level takes.
STUDY_PLAN = {
    1: ["CHEM-101", "MATH-101", "PHY-101"],
    2: ["CHEM-201", "MATH-101", "PHY-101"],
    3: ["CHEM-301"],
    4: ["CHEM-301"],
}

#: Term unit caps by CGPA band: a probation CGPA (below 2.0) may take 3 units.
UNIT_CAPS = [
    {"min_cgpa": 0.0, "max_units": 3},
    {"min_cgpa": 2.0, "max_units": 18},
    {"min_cgpa": 3.5, "max_units": 21},
]


def _progress(student_id: str, course_id: str, requirement: str) -> RequirementProgressDTO:
    return RequirementProgressDTO(
        student_id=student_id,
        program_id=PROGRAM_ID,
        course_id=course_id,
        requirement=requirement,
    )


def make_projection_term() -> TermFixture:
    """A chemistry term with every tier and every eligibility gate populated."""
    students = [
        # --- CHEM-101 demand, one cohort per tier ---------------------------
        make_student("S-FAILED", level=2),  # failed CHEM-101 -> FAILED_REPEAT
        make_student("S-GRADUATING", level=4),  # final level, still needs CHEM-101
        make_student("S-CATCHUP", level=2),  # level 2 taking a level-1 course
        *[make_student(f"S-ONPLAN-{index:02d}", level=1) for index in range(ON_PLAN_CHEM101)],
        # --- CHEM-301 (300-level) is out of reach for every one of these ----
        make_student("S-FRESHMAN", level=1),  # freshman, missing prereq CHEM-201
        make_student("S-FRESHMAN-PREREQ-OK", level=1),  # freshman who passed CHEM-201
        make_student("S-YEAR2-PREREQ-OK", level=2),  # passed CHEM-201: level gate
        make_student("S-YEAR3-NO-PREREQ", level=3),  # level 3, missing CHEM-201
        make_student("S-YEAR3-OVER-CAP", level=3, cgpa=1.5),  # cap 3 units < 4
    ]
    progress = [
        _progress("S-FAILED", "CHEM-101", "failed"),
        _progress("S-GRADUATING", "CHEM-101", "core"),  # required, not yet taken
        _progress("S-YEAR2-PREREQ-OK", "CHEM-201", "completed"),
        _progress("S-FRESHMAN-PREREQ-OK", "CHEM-201", "completed"),
        _progress("S-YEAR3-OVER-CAP", "CHEM-201", "completed"),
    ]
    return TermFixture(
        term_id=TERM_ID,
        term_name="Fall 2026",
        students=students,
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Chemistry", level_count=4)],
        course_offerings=[
            CourseOfferingDTO(course_id="CHEM-101", title="General Chemistry", units=4, level=100),
            CourseOfferingDTO(
                course_id="CHEM-201",
                title="Organic Chemistry",
                units=4,
                level=200,
                prerequisites=["CHEM-101"],
            ),
            CourseOfferingDTO(
                course_id="CHEM-301",
                title="Physical Chemistry",
                units=4,
                level=300,
                prerequisites=["CHEM-201"],
            ),
            CourseOfferingDTO(course_id="MATH-101", title="Calculus I", units=3, level=100),
            CourseOfferingDTO(course_id="PHY-101", title="Physics I", units=3, level=100),
        ],
        faculty=[
            FacultyDTO(
                faculty_id="F1",
                name="Dr Curie",
                qualified_courses=["CHEM-101", "CHEM-201"],
                contact_hour_limit=12,
            ),
            FacultyDTO(
                faculty_id="F2",
                name="Dr Faraday",
                qualified_courses=["CHEM-101", "CHEM-301"],
                contact_hour_limit=12,
            ),
            FacultyDTO(
                faculty_id="F3",
                name="Dr Noether",
                qualified_courses=["MATH-101", "PHY-101"],
                contact_hour_limit=12,
            ),
        ],
        requirement_progress=progress,
    )


def projection_setup_payload() -> dict:
    """The published setup master data the projection reads its rules from."""
    return {
        "partitions": {},
        "study_plans": {PROGRAM_ID: {str(level): courses for level, courses in STUDY_PLAN.items()}},
        "faculty": [
            {"id": "F1", "courses": ["CHEM-101", "CHEM-201"], "contact_hour_limit": 12},
            {"id": "F2", "courses": ["CHEM-101", "CHEM-301"], "contact_hour_limit": 12},
            {"id": "F3", "courses": ["MATH-101", "PHY-101"], "contact_hour_limit": 12},
        ],
        "unit_caps": UNIT_CAPS,
    }


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_projection_term()


@pytest.fixture()
def snapshot(client, registrar, term_fixture) -> dict:
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def setup(client, registrar, snapshot, term_fixture) -> dict:
    params = {"term_id": term_fixture.term_id}
    stored = client.put(
        "/api/setup/draft",
        json=projection_setup_payload(),
        params=params,
        headers=registrar.headers,
    )
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


#: A term whose snapshot and setup carry none of the data the level,
#: prerequisite and unit-cap gates need.
UNGATED_TERM_ID = "2026-UNGATED"


def make_ungated_term() -> TermFixture:
    """A term whose snapshot cannot feed the prerequisite, level or unit-cap gates."""
    return TermFixture(
        term_id=UNGATED_TERM_ID,
        term_name="Fall 2026 (ungated)",
        students=[
            make_student("S-LEVEL-1", level=1),
            make_student("S-LEVEL-4", level=4),
        ],
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Chemistry", level_count=4)],
        course_offerings=[
            # No level and no prerequisites: IB published neither.
            CourseOfferingDTO(course_id="GEN-101", title="General Studies", units=3),
        ],
        faculty=[
            FacultyDTO(
                faculty_id="F1",
                name="Dr Curie",
                qualified_courses=["GEN-101"],
                contact_hour_limit=12,
            )
        ],
    )


def ungated_setup_payload() -> dict:
    """A setup version with no CGPA unit-cap bands at all."""
    return {
        "study_plans": {PROGRAM_ID: {str(level): ["GEN-101"] for level in range(1, 5)}},
        "faculty": [{"id": "F1", "courses": ["GEN-101"], "contact_hour_limit": 12}],
    }


@pytest.fixture()
def ungated(client, registrar) -> tuple[dict, dict]:
    """Snapshot + published setup for the ungated term, served by the shared app."""
    term = make_ungated_term()
    app_ib = client.app.state.ib
    client.app.state.ib = FakeIB(term)
    try:
        snapshot = client.post(f"/api/terms/{term.term_id}/snapshots", headers=registrar.headers)
        assert snapshot.status_code == 201, snapshot.text
        stored = client.put(
            "/api/setup/draft",
            json=ungated_setup_payload(),
            params={"term_id": term.term_id},
            headers=registrar.headers,
        )
        assert stored.status_code == 200, stored.text
        published = client.post(
            "/api/setup/publish", params={"term_id": term.term_id}, headers=registrar.headers
        )
        assert published.status_code == 201, published.text
    finally:
        client.app.state.ib = app_ib
    return snapshot.json(), published.json()


# --- test helpers -------------------------------------------------------------


class ProjectedCourse:
    """One course of a projection response, with `Tier` keys decoded."""

    def __init__(self, body: dict) -> None:
        self.course_id = body["course_id"]
        self.sections = body["sections"]
        self.students_by_tier = {
            Tier(tier): count for tier, count in body["students_by_tier"].items()
        }
        self.instructor_cap_applied = body["instructor_cap_applied"]
        self.unmet_by_tier = {Tier(tier): count for tier, count in body["unmet_by_tier"].items()}
        self.assumptions_id = body["assumptions_id"]
        self.overridden = body["overridden"]
        self.gates_skipped = body["gates_skipped"]

    @property
    def students_total(self) -> int:
        return sum(self.students_by_tier.values())


class ProjectionRun:
    """The result of creating one projection version through the API."""

    def __init__(self, body: dict) -> None:
        self.body = body
        self.projection_version_id = body["projection_version_id"]
        self.courses = {course["course_id"]: ProjectedCourse(course) for course in body["courses"]}
        self.assumptions = body["assumptions"]

    def course(self, course_id: str) -> ProjectedCourse:
        return self.courses[course_id]


def run_projection(
    client,
    registrar,
    snapshot: dict,
    setup: dict,
    *,
    instructor_capacity: dict[str, int] | None = None,
    section_capacity: dict[str, int] | None = None,
) -> ProjectionRun:
    body: dict = {
        "snapshot_id": snapshot["snapshot_id"],
        "setup_version_id": setup["setup_version_id"],
    }
    if instructor_capacity is not None:
        body["instructor_capacity"] = instructor_capacity
    if section_capacity is not None:
        body["section_capacity"] = section_capacity
    resp = client.post(
        f"/api/terms/{snapshot['term_id']}/projections", json=body, headers=registrar.headers
    )
    assert resp.status_code == 201, resp.text
    return ProjectionRun(resp.json())


def read_projection(client, registrar, projection_version_id) -> dict:
    resp = client.get(f"/api/projections/{projection_version_id}", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- eligibility --------------------------------------------------------------


def test_ineligible_students_contribute_zero_demand(client, registrar, snapshot, setup):
    # freshman vs 300-level course; student missing prereq; student over CGPA-capped unit cap
    result = run_projection(client, registrar, snapshot, setup)
    chem301 = result.course("CHEM-301")
    assert chem301.students_by_tier == {} or sum(chem301.students_by_tier.values()) == 0
    assert chem301.sections == 0


def test_assumptions_record_the_gate_that_rejected_each_student(client, registrar, snapshot, setup):
    result = run_projection(client, registrar, snapshot, setup)
    eligibility = result.assumptions["eligibility"]

    gates = {entry["gate"] for entry in eligibility["CHEM-301"]["rejected"]}
    assert gates == {"PREREQUISITE", "LEVEL", "UNIT_CAP"}
    assert eligibility["CHEM-301"]["eligible"] == 0
    # Each rejection names the student and the §7.1 step that rejected them.
    rejected = {entry["student_id"]: entry for entry in eligibility["CHEM-301"]["rejected"]}
    assert rejected["S-YEAR2-PREREQ-OK"]["gate"] == "LEVEL"
    assert rejected["S-YEAR2-PREREQ-OK"]["spec_step"] == 3
    assert rejected["S-YEAR3-OVER-CAP"]["gate"] == "UNIT_CAP"
    assert "CHEM-301" in rejected["S-YEAR3-OVER-CAP"]["reason"]

    # A student over their CGPA-capped unit cap contributes no CHEM-101 demand either.
    chem101 = eligibility["CHEM-101"]
    assert "S-YEAR3-OVER-CAP" in {entry["student_id"] for entry in chem101["rejected"]}
    assert chem101["eligible"] == sum(result.course("CHEM-101").students_by_tier.values())


def test_freshman_is_rejected_from_a_300_level_course(client, registrar, snapshot, setup):
    # S-FRESHMAN-PREREQ-OK passed every other gate (requirement, prerequisite,
    # unit cap); only the level gate can keep a Freshman out of CHEM-301.
    result = run_projection(client, registrar, snapshot, setup)
    rejected = {
        entry["student_id"]: entry
        for entry in result.assumptions["eligibility"]["CHEM-301"]["rejected"]
    }
    freshman = rejected["S-FRESHMAN-PREREQ-OK"]
    assert freshman["gate"] == "LEVEL"
    assert freshman["spec_step"] == 3
    assert "300" in freshman["reason"] and "level 1" in freshman["reason"]
    assert result.course("CHEM-301").students_total == 0


# --- skipped-gate disclosure --------------------------------------------------


def test_skipped_gates_are_disclosed_when_snapshot_and_setup_lack_the_data(
    client, registrar, ungated
):
    snapshot, setup = ungated
    run = run_projection(client, registrar, snapshot, setup)
    disclosed = run.assumptions["eligibility"]["GEN-101"]["gates_skipped"]

    # Every gate whose inputs the snapshot/setup did not carry is named, with why.
    assert set(disclosed) == {"PREREQUISITE", "LEVEL", "UNIT_CAP"}
    assert "prerequisite" in disclosed["PREREQUISITE"]
    assert "level" in disclosed["LEVEL"]
    assert "CGPA" in disclosed["UNIT_CAP"]

    # The disclosure is in the projection response, per course...
    assert run.course("GEN-101").gates_skipped == disclosed
    # ...and frozen into the version's assumptions, so a reader can see what never ran.
    view = read_projection(client, registrar, run.projection_version_id)
    assert view["courses"]["GEN-101"]["gates_skipped"] == disclosed
    assert view["assumptions"]["eligibility"]["GEN-101"]["gates_skipped"] == disclosed

    # The snapshot cannot level-gate either student, so the level-1 student is
    # counted: the overstated demand is disclosed, never silent.
    assert run.course("GEN-101").students_total == 2


def test_fully_specified_course_discloses_no_skipped_gates(client, registrar, snapshot, setup):
    result = run_projection(client, registrar, snapshot, setup)

    # CHEM-301 carries a level and a prerequisite, and every student has a
    # CGPA unit-cap band: all four gates ran.
    assert result.course("CHEM-301").gates_skipped == {}
    assert result.assumptions["eligibility"]["CHEM-301"]["gates_skipped"] == {}

    # An offering with no prerequisites can still be level-gated and unit-capped;
    # only the prerequisite gate is disclosed as skipped.
    chem101 = result.course("CHEM-101")
    assert set(chem101.gates_skipped) == {"PREREQUISITE"}
    assert result.assumptions["eligibility"]["CHEM-101"]["gates_skipped"] == chem101.gates_skipped


def test_missing_study_plans_are_disclosed_as_a_skipped_requirement_gate(
    client, registrar, snapshot, term_fixture
):
    params = {"term_id": term_fixture.term_id}
    no_plans = projection_setup_payload() | {"study_plans": {}}
    stored = client.put(
        "/api/setup/draft", json=no_plans, params=params, headers=registrar.headers
    )
    assert stored.status_code == 200, stored.text
    published = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert published.status_code == 201, published.text

    run = run_projection(client, registrar, snapshot, published.json())
    disclosed = run.assumptions["eligibility"]["MATH-101"]["gates_skipped"]
    assert "REQUIREMENT" in disclosed
    assert "study plan" in disclosed["REQUIREMENT"]
    assert run.course("MATH-101").gates_skipped == disclosed
    assert run.course("MATH-101").students_total == 0


# --- tiers and section math ---------------------------------------------------


def test_tier_ordering_under_scarcity(client, registrar, snapshot, setup):
    result = run_projection(
        client,
        registrar,
        snapshot,
        setup,
        instructor_capacity={"CHEM-101": 1},
        section_capacity={"CHEM-101": 30},
    )
    c = result.course("CHEM-101")
    assert c.sections == 1
    assert c.unmet_by_tier[Tier.FAILED_REPEAT] == 0  # repeats served first
    assert c.unmet_by_tier[Tier.ON_PLAN] > 0
    assert c.students_by_tier[Tier.FAILED_REPEAT] == 1
    assert c.students_by_tier[Tier.GRADUATING_BLOCKED] == 1
    assert c.students_by_tier[Tier.CATCH_UP] >= 1
    assert c.students_by_tier[Tier.ON_PLAN] >= ON_PLAN_CHEM101


def test_instructor_cap_is_ceiling(client, registrar, snapshot, setup):
    c = run_projection(
        client,
        registrar,
        snapshot,
        setup,
        instructor_capacity={"CHEM-101": 2},
        section_capacity={"CHEM-101": 10},
    ).course("CHEM-101")
    assert c.sections == 2 and c.instructor_cap_applied
    assert sum(c.unmet_by_tier.values()) > 0
    # 2 sections x 10 seats served 20 eligible students, highest tier first.
    assert sum(c.unmet_by_tier.values()) == c.students_total - 20


def test_student_may_count_for_multiple_courses(client, registrar, snapshot, setup):
    # per-course, not load-aware: one student eligible for 2 courses adds demand to both
    r = run_projection(client, registrar, snapshot, setup)
    assert (
        r.course("MATH-101").students_total >= 1 and r.course("PHY-101").students_total >= 1
    )  # same student
    # The same level-1 cohort is demand for all three of its study-plan courses...
    for course_id in ("CHEM-101", "MATH-101", "PHY-101"):
        assert r.course(course_id).students_total >= ON_PLAN_CHEM101
    # ...so total projected load exceeds the student count: never bounded.
    assert sum(course.students_total for course in r.courses.values()) > len(
        make_projection_term().students
    )


def test_projection_uses_qualified_faculty_when_no_instructor_capacity_is_given(
    client, registrar, snapshot, setup
):
    # Defaults: two CHEM-101-qualified faculty -> at most 2 sections; 30 seats each.
    result = run_projection(client, registrar, snapshot, setup)
    c = result.course("CHEM-101")
    assert c.sections == 2
    assert not c.instructor_cap_applied
    assert c.unmet_by_tier == {tier: 0 for tier in c.students_by_tier}
    assert c.assumptions_id
    assumptions = result.assumptions
    assert assumptions["instructor_capacity"]["CHEM-101"] == {
        "value": 2,
        "source": "qualified_faculty",
    }
    assert assumptions["section_capacity"]["CHEM-101"]["source"] == "default"


# --- versions, pinning and overrides -----------------------------------------


def test_projection_pins_snapshot_and_setup_versions(client, registrar, snapshot, setup):
    result = run_projection(client, registrar, snapshot, setup)
    view = read_projection(client, registrar, result.projection_version_id)
    assert view["snapshot_id"] == snapshot["snapshot_id"]
    assert view["setup_version_id"] == setup["setup_version_id"]
    assert view["term_id"] == TERM_ID
    assert view["version"] == 1
    assert view["previous_version_id"] is None
    assert view["courses"]["CHEM-101"]["sections"] == result.course("CHEM-101").sections

    # A later snapshot of the same term never rewrites the pinned projection.
    newer = client.post(f"/api/terms/{TERM_ID}/snapshots", headers=registrar.headers)
    assert newer.status_code == 201, newer.text
    again = read_projection(client, registrar, result.projection_version_id)
    assert again == view


def test_projection_defaults_to_the_terms_latest_snapshot_and_published_setup(
    client, registrar, snapshot, setup
):
    first = run_projection(client, registrar, snapshot, setup)
    assert first.body["version"] == 1

    resp = client.post(f"/api/terms/{TERM_ID}/projections", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["snapshot_id"] == snapshot["snapshot_id"]
    assert body["setup_version_id"] == setup["setup_version_id"]
    assert {course["course_id"] for course in body["courses"]} == {
        "CHEM-101",
        "CHEM-201",
        "CHEM-301",
        "MATH-101",
        "PHY-101",
    }
    # A second projection is the term's next version, not an override of the first.
    assert body["version"] == 2
    assert read_projection(client, registrar, body["projection_version_id"])["override"] is None


def test_override_is_versioned_and_audited(client, registrar, snapshot, setup, audit_rows):
    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    new = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    ).json()
    assert new["projection_version_id_new"] != pid
    assert client.get(f"/api/projections/{pid}").json()["courses"]["CHEM-101"]["sections"] != 3
    assert audit_rows.last("PROJECTION_OVERRIDDEN").entity_id == pid


def test_override_recomputes_instructor_cap_applied(client, registrar, snapshot, setup):
    original = run_projection(client, registrar, snapshot, setup)
    pid = original.projection_version_id
    # Default CHEM-101: demand needs 2 sections and 2 instructors are qualified,
    # so the cap did not reduce the count.
    assert original.course("CHEM-101").sections == 2
    assert original.course("CHEM-101").instructor_cap_applied is False

    resp = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["projection_version_id_new"]
    course = ProjectedCourse(read_projection(client, registrar, new_id)["courses"]["CHEM-101"])
    assert course.sections == 3
    # Three sections exceed the two qualified instructors: the cap is reached.
    assert course.instructor_cap_applied is True


def test_projection_version_numbers_are_unique_per_term(
    client, registrar, snapshot, setup, session_factory
):
    import uuid

    from sqlalchemy.exc import IntegrityError

    from campus_sat.db.models import ProjectionVersion

    run = run_projection(client, registrar, snapshot, setup)
    with session_factory() as session:
        session.add(
            ProjectionVersion(
                id=uuid.uuid4(),
                term_id=TERM_ID,
                version=run.body["version"],
                snapshot_id=uuid.UUID(snapshot["snapshot_id"]),
                setup_version_id=uuid.UUID(setup["setup_version_id"]),
                payload={"courses": {}, "assumptions": {}},
                created_by="registrar",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_override_supersedes_only_the_named_course(client, registrar, snapshot, setup):
    original = run_projection(client, registrar, snapshot, setup)
    pid = original.projection_version_id
    before = read_projection(client, registrar, pid)

    resp = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["projection_version_id_new"]

    after = read_projection(client, registrar, new_id)
    assert after["previous_version_id"] == pid
    assert after["version"] == before["version"] + 1
    assert after["snapshot_id"] == before["snapshot_id"]
    assert after["setup_version_id"] == before["setup_version_id"]
    assert after["override"] == {
        "course_id": "CHEM-101",
        "sections": 3,
        "previous_sections": before["courses"]["CHEM-101"]["sections"],
        "reason": "new lab cohort",
    }

    # Only CHEM-101 changed; the new section count covers its demand, so it is
    # no longer unmet, and the original version is still what it was.
    chem101 = after["courses"]["CHEM-101"]
    assert chem101["sections"] == 3
    assert chem101["overridden"] is True
    assert sum(chem101["unmet_by_tier"].values()) == 0
    assert chem101["students_by_tier"] == before["courses"]["CHEM-101"]["students_by_tier"]
    for course_id, course in before["courses"].items():
        if course_id != "CHEM-101":
            assert after["courses"][course_id] == course
    assert read_projection(client, registrar, pid) == before


def test_override_is_audited_with_before_and_after(
    client, registrar, snapshot, setup, audit_rows
):
    original = run_projection(client, registrar, snapshot, setup)
    pid = original.projection_version_id
    new_id = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    ).json()["projection_version_id_new"]

    entry = audit_rows.last("PROJECTION_OVERRIDDEN")
    assert entry.entity_id == pid
    assert entry.actor_id == registrar.actor_id
    assert entry.before == {"sections": original.course("CHEM-101").sections}
    assert entry.after["projection_version_id"] == new_id
    assert entry.after["sections"] == 3
    assert entry.after["reason"] == "new lab cohort"


# --- errors and access control ------------------------------------------------


def test_unknown_projection_or_course_is_404(client, registrar, snapshot, setup):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/projections/{missing}", headers=registrar.headers).status_code == 404
    override = client.post(
        f"/api/projections/{missing}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    )
    assert override.status_code == 404

    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    unknown_course = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-999", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    )
    assert unknown_course.status_code == 404


def test_override_requires_a_reason_and_a_non_negative_count(client, registrar, snapshot, setup):
    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    no_reason = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": 3, "reason": "  "},
        headers=registrar.headers,
    )
    assert no_reason.status_code == 422, no_reason.text
    negative = client.post(
        f"/api/projections/{pid}/overrides",
        json={"course_id": "CHEM-101", "sections": -1, "reason": "shrink"},
        headers=registrar.headers,
    )
    assert negative.status_code == 422, negative.text


def test_projection_requires_capability(client, registrar, non_registrar, snapshot, setup):
    headers = non_registrar.headers
    body = {"snapshot_id": snapshot["snapshot_id"], "setup_version_id": setup["setup_version_id"]}
    assert (
        client.post(
            f"/api/terms/{TERM_ID}/projections", json=body, headers=headers
        ).status_code
        == 403
    )
    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    assert (
        client.post(
            f"/api/projections/{pid}/overrides",
            json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
            headers=headers,
        ).status_code
        == 403
    )


def test_projection_writes_require_actor(client, registrar, snapshot, setup):
    body = {"snapshot_id": snapshot["snapshot_id"], "setup_version_id": setup["setup_version_id"]}
    assert client.post(f"/api/terms/{TERM_ID}/projections", json=body).status_code == 401
    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    assert (
        client.post(
            f"/api/projections/{pid}/overrides",
            json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"},
        ).status_code
        == 401
    )


def test_projection_without_a_snapshot_is_404(client, registrar):
    resp = client.post("/api/terms/NO-SUCH-TERM/projections", json={}, headers=registrar.headers)
    assert resp.status_code == 404, resp.text


def test_projection_without_a_published_setup_is_404(client, registrar, snapshot, term_fixture):
    resp = client.post(
        f"/api/terms/{term_fixture.term_id}/projections",
        json={"snapshot_id": snapshot["snapshot_id"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 404, resp.text
    assert "setup" in resp.json()["detail"]


def test_section_ceiling_without_a_taxonomy_entry_falls_back_to_the_hard_default(monkeypatch):
    """A taxonomy that carried no `section_ceiling` key still enforces the ceiling."""
    from campus_sat.projection import engine

    monkeypatch.setattr(engine, "default_constraints", lambda: [])
    assert engine._section_ceiling_policy(None) == (
        engine.CEILING_HARD,
        True,
        "hard",
        engine.DEFAULT_HARD_SOFT_WEIGHT,
    )

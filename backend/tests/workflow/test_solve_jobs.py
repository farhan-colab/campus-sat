"""Seam 1: async solve jobs through FastAPI + FakeIB + the worker entry point.

A solve job is the asynchronous boundary around the pure solver kernel: the
Registrar pins a projection version (which itself pins the snapshot and setup
version it was computed from) plus a weight profile, a worker claims the
oldest queued job, builds the kernel's `SolveInput` and stores the outcome.
Polling needs no actor; submitting and cancelling do.
"""

from __future__ import annotations

import pytest

from campus_sat.ib.contracts import CourseOfferingDTO, FacultyDTO, ProgramDTO, RoomDTO
from campus_sat.ib.fake_ib import FakeIB, TermFixture
from tests.fixtures.term_fixture import make_student

TERM_ID = "2026-FALL"
PROGRAM_ID = "P1"
IMPOSSIBLE_TERM_ID = "2026-NO-ROOMS"

#: The program's study plan: level -> the courses that level takes.
STUDY_PLAN = {
    1: ["CS101", "MATH101"],
    2: ["CS201"],
    3: ["CS201"],
    4: ["CS201"],
}

UNIT_CAPS = [
    {"min_cgpa": 0.0, "max_units": 18},
    {"min_cgpa": 3.5, "max_units": 21},
]

FACULTY = [
    FacultyDTO(
        faculty_id="F1",
        name="Dr Ada",
        qualified_courses=["CS101", "MATH101"],
        contact_hour_limit=12,
    ),
    FacultyDTO(
        faculty_id="F2", name="Dr Ohm", qualified_courses=["CS101"], contact_hour_limit=12
    ),
    FacultyDTO(
        faculty_id="F3", name="Dr Noether", qualified_courses=["MATH101"], contact_hour_limit=12
    ),
]

ROOMS = [
    RoomDTO(room_id="B01-R1", building="B01", capacity=60, room_type="LECTURE"),
    RoomDTO(room_id="B01-R2", building="B01", capacity=60, room_type="LECTURE"),
    RoomDTO(room_id="B01-LAB1", building="B01", capacity=30, room_type="LAB"),
]

#: Enough level-1 students that both level-1 courses get at least one section.
STUDENT_COUNT = 5


def make_solve_term(*, term_id: str = TERM_ID, rooms: list[RoomDTO] | None = None) -> TermFixture:
    """A term that projects to a solvable timetable (or, without rooms, not)."""
    return TermFixture(
        term_id=term_id,
        term_name="Fall 2026",
        students=[
            make_student(f"S-{index:02d}", program_id=PROGRAM_ID, level=1)
            for index in range(STUDENT_COUNT)
        ],
        programs=[ProgramDTO(program_id=PROGRAM_ID, name="BSc Computer Science", level_count=4)],
        course_offerings=[
            CourseOfferingDTO(course_id="CS101", title="Intro to CS", units=3, level=100),
            CourseOfferingDTO(course_id="MATH101", title="Calculus I", units=3, level=100),
            CourseOfferingDTO(
                course_id="CS201",
                title="Data Structures",
                units=3,
                level=200,
                prerequisites=["CS101"],
            ),
        ],
        rooms=list(ROOMS) if rooms is None else list(rooms),
        faculty=list(FACULTY),
    )


def solve_setup_payload() -> dict:
    """The published setup master data the projection reads its rules from."""
    return {
        "partitions": {},
        "study_plans": {
            PROGRAM_ID: {str(level): courses for level, courses in STUDY_PLAN.items()}
        },
        "faculty": [
            {
                "id": member.faculty_id,
                "courses": list(member.qualified_courses),
                "contact_hour_limit": member.contact_hour_limit,
            }
            for member in FACULTY
        ],
        "unit_caps": UNIT_CAPS,
    }


# --- fixtures ------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves this term."""
    return make_solve_term()


@pytest.fixture()
def snapshot(client, registrar, term_fixture) -> dict:
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def setup(client, registrar, snapshot, term_fixture) -> dict:
    params = {"term_id": term_fixture.term_id}
    stored = client.put(
        "/api/setup/draft", json=solve_setup_payload(), params=params, headers=registrar.headers
    )
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def create_projection(client, registrar, term_id, snapshot_id, setup_version_id) -> dict:
    resp = client.post(
        f"/api/terms/{term_id}/projections",
        json={"snapshot_id": snapshot_id, "setup_version_id": setup_version_id},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def projection(client, registrar, snapshot, setup) -> dict:
    return create_projection(
        client, registrar, TERM_ID, snapshot["snapshot_id"], setup["setup_version_id"]
    )


@pytest.fixture()
def impossible_projection(client, registrar) -> dict:
    """A snapshot with no rooms at all: every projected section is unplaceable.

    Built against a separate term id, with the app's IB swapped for the
    duration of the fixture (restored afterwards, as in the ungated fixture).
    """
    term = make_solve_term(term_id=IMPOSSIBLE_TERM_ID, rooms=[])
    app_ib = client.app.state.ib
    client.app.state.ib = FakeIB(term)
    try:
        snap = client.post(
            f"/api/terms/{IMPOSSIBLE_TERM_ID}/snapshots", headers=registrar.headers
        )
        assert snap.status_code == 201, snap.text
        params = {"term_id": IMPOSSIBLE_TERM_ID}
        stored = client.put(
            "/api/setup/draft",
            json=solve_setup_payload(),
            params=params,
            headers=registrar.headers,
        )
        assert stored.status_code == 200, stored.text
        published = client.post("/api/setup/publish", params=params, headers=registrar.headers)
        assert published.status_code == 201, published.text
        body = create_projection(
            client,
            registrar,
            IMPOSSIBLE_TERM_ID,
            snap.json()["snapshot_id"],
            published.json()["setup_version_id"],
        )
    finally:
        client.app.state.ib = app_ib
    return body


@pytest.fixture()
def run_worker_once(session_factory):
    """Run the worker loop once against the shared in-memory database."""

    def run() -> None:
        from campus_sat.solver.job_runner import run_next_job

        with session_factory() as session:
            run_next_job(session)

    return run


# --- test helpers --------------------------------------------------------------


def submit(client, registrar, projection_version_id, weight_profile_id="balanced") -> str:
    resp = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection_version_id,
            "weight_profile_id": weight_profile_id,
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["job_id"]


def poll(client, job_id) -> dict:
    resp = client.get(f"/api/solves/{job_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def run_and_poll(client, run_worker_once, job_id) -> dict:
    run_worker_once()
    return poll(client, job_id)


# --- the brief's lifecycle tests ------------------------------------------------


def test_submit_returns_job_id_and_lifecycle(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    assert client.get(f"/api/solves/{job_id}").json()["status"] == "QUEUED"
    run_worker_once()
    view = client.get(f"/api/solves/{job_id}").json()
    assert view["status"] in {"FEASIBLE", "INFEASIBLE"}
    assert view["pinned"]["projection_version_id"] == projection["projection_version_id"]


def test_cancel_then_resubmit_keeps_snapshot(client, registrar, snapshot, setup, projection):
    job_id = submit(client, registrar, projection["projection_version_id"])
    cancelled = client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    assert cancelled.status_code == 200, cancelled.text
    assert client.get(f"/api/solves/{job_id}").json()["status"] == "CANCELLED"
    again = submit(client, registrar, projection["projection_version_id"])
    resubmitted = client.get(f"/api/solves/{again}").json()
    assert resubmitted["pinned"]["snapshot_id"] == snapshot["snapshot_id"]


def test_infeasible_job_exposes_diagnostic(
    client, registrar, impossible_projection, run_worker_once
):
    job_id = submit(client, registrar, impossible_projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)
    assert view["status"] == "INFEASIBLE"
    assert view["diagnostic"]["affected_courses"]
    assert view["best_so_far"] is None
    assert view["metrics"]["hard_violations"] == 0


# --- pinning --------------------------------------------------------------------


def test_submit_pins_every_input_version(client, registrar, snapshot, setup, projection):
    job_id = submit(client, registrar, projection["projection_version_id"])
    view = poll(client, job_id)
    assert view["pinned"] == {
        "snapshot_id": snapshot["snapshot_id"],
        "setup_version_id": setup["setup_version_id"],
        "projection_version_id": projection["projection_version_id"],
        "constraint_config_version_id": None,
        "weight_profile_id": "balanced",
    }
    assert view["job_id"] == job_id
    assert view["term_id"] == TERM_ID


def test_weight_profile_id_is_pinned_verbatim(client, registrar, snapshot, setup, projection):
    job_id = submit(client, registrar, projection["projection_version_id"], "exam-first")
    assert poll(client, job_id)["pinned"]["weight_profile_id"] == "exam-first"


def test_later_snapshot_never_rewrites_a_submitted_jobs_pins(
    client, registrar, snapshot, setup, projection
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    newer = client.post(f"/api/terms/{TERM_ID}/snapshots", headers=registrar.headers)
    assert newer.status_code == 201, newer.text
    assert poll(client, job_id)["pinned"] == {
        "snapshot_id": snapshot["snapshot_id"],
        "setup_version_id": setup["setup_version_id"],
        "projection_version_id": projection["projection_version_id"],
        "constraint_config_version_id": None,
        "weight_profile_id": "balanced",
    }


def test_submit_rejects_blank_weight_profile(client, registrar, snapshot, setup, projection):
    resp = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection["projection_version_id"],
            "weight_profile_id": "   ",
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 422, resp.text


def test_submit_with_unknown_projection_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    resp = client.post(
        "/api/solves",
        json={"projection_version_id": missing, "weight_profile_id": "balanced"},
        headers=registrar.headers,
    )
    assert resp.status_code == 404


def test_polling_an_unknown_job_is_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/solves/{missing}").status_code == 404


# --- the worker -----------------------------------------------------------------


def test_feasible_job_records_schedule_metrics_and_runtime(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)

    assert view["status"] == "FEASIBLE"
    assert view["diagnostic"] is None
    assert view["error"] is None
    assert view["runtime_seconds"] > 0
    assert view["metrics"]["runtime_seconds"] > 0
    assert view["metrics"]["hard_violations"] == 0
    assert view["metrics"]["proven_optimal"] in {True, False}

    # Sections come from the projection's per-course section counts: one CS101
    # and one MATH101 section, each with a room, faculty and day pattern.
    best = view["best_so_far"]
    assert set(best) == {"CS101-01", "MATH101-01"}
    for placement in best.values():
        assert placement["room_id"] in {"B01-R1", "B01-R2", "B01-LAB1"}
        assert placement["faculty_id"] in {"F1", "F2", "F3"}
        assert placement["days"]
        assert placement["end_min"] - placement["start_min"] == 60


def test_solve_uses_the_pinned_projection_section_counts(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    override = client.post(
        f"/api/projections/{projection['projection_version_id']}/overrides",
        json={"course_id": "CS101", "sections": 3, "reason": "new lab cohort"},
        headers=registrar.headers,
    )
    assert override.status_code == 201, override.text
    pinned_projection = override.json()["projection_version_id_new"]

    job_id = submit(client, registrar, pinned_projection)
    view = run_and_poll(client, run_worker_once, job_id)
    assert view["status"] == "FEASIBLE"
    assert set(view["best_so_far"]) == {"CS101-01", "CS101-02", "CS101-03", "MATH101-01"}


def test_worker_runs_one_job_per_call_oldest_first(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    first = submit(client, registrar, projection["projection_version_id"])
    second = submit(client, registrar, projection["projection_version_id"])

    run_worker_once()
    assert poll(client, first)["status"] == "FEASIBLE"
    assert poll(client, second)["status"] == "QUEUED"

    run_worker_once()
    assert poll(client, second)["status"] == "FEASIBLE"


def test_cancelled_queued_job_is_never_run_by_the_worker(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    cancelled_job = submit(client, registrar, projection["projection_version_id"])
    assert (
        client.post(f"/api/solves/{cancelled_job}/cancel", headers=registrar.headers).status_code
        == 200
    )
    live_job = submit(client, registrar, projection["projection_version_id"])

    run_worker_once()
    assert poll(client, cancelled_job)["status"] == "CANCELLED"
    assert poll(client, live_job)["status"] == "FEASIBLE"


def test_a_failing_run_is_recorded_failed_not_left_running(
    client, registrar, snapshot, setup, projection, run_worker_once, monkeypatch
):
    from campus_sat.solver import job_runner

    job_id = submit(client, registrar, projection["projection_version_id"])

    def broken_kernel(inp):
        raise RuntimeError("kernel emitted a schedule with 1 hard violations")

    monkeypatch.setattr(job_runner, "solve", broken_kernel)
    run_worker_once()

    view = poll(client, job_id)
    assert view["status"] == "FAILED"
    assert "kernel emitted a schedule" in view["error"]
    assert view["best_so_far"] is None
    assert view["metrics"] is None
    assert view["diagnostic"] is None


def test_running_job_cancelled_while_solving_ends_cancelled_without_a_result(
    client,
    registrar,
    snapshot,
    setup,
    projection,
    run_worker_once,
    session_factory,
    monkeypatch,
):
    import uuid

    from sqlalchemy import update

    from campus_sat.solver import job_runner
    from campus_sat.solver.job_models import SolveJob, SolveJobStatus

    job_id = submit(client, registrar, projection["projection_version_id"])
    real_solve = job_runner.solve

    def solve_then_cancel(inp):
        output = real_solve(inp)
        # The Registrar cancels the running job while CP-SAT is working.
        with session_factory() as other:
            other.execute(
                update(SolveJob)
                .where(SolveJob.id == uuid.UUID(job_id))
                .values(cancel_requested=True)
            )
            other.commit()
        return output

    monkeypatch.setattr(job_runner, "solve", solve_then_cancel)
    run_worker_once()

    view = poll(client, job_id)
    assert view["status"] == "CANCELLED"
    assert view["best_so_far"] is None
    assert view["metrics"] is None
    assert view["diagnostic"] is None
    assert SolveJobStatus(view["status"]) == SolveJobStatus.CANCELLED


# --- cancellation rules ---------------------------------------------------------


def test_cancel_of_a_finished_job_is_conflict(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    run_and_poll(client, run_worker_once, job_id)
    resp = client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    assert poll(client, job_id)["status"] == "FEASIBLE"


def test_cancel_of_an_already_cancelled_job_is_idempotent(
    client, registrar, snapshot, setup, projection
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    first = client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    again = client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    assert first.status_code == 200, first.text
    assert again.status_code == 200, again.text
    assert poll(client, job_id)["status"] == "CANCELLED"


def test_cancel_of_unknown_job_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.post(f"/api/solves/{missing}/cancel", headers=registrar.headers).status_code == 404
    )


# --- audit and access control ---------------------------------------------------


def test_submission_and_cancellation_are_audited(
    client, registrar, snapshot, setup, projection, audit_rows
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    entry = audit_rows.last("SOLVE_SUBMITTED")
    assert entry.entity_id == job_id
    assert entry.actor_id == registrar.actor_id
    assert entry.after["pinned"]["projection_version_id"] == projection["projection_version_id"]
    assert entry.after["pinned"]["snapshot_id"] == snapshot["snapshot_id"]

    client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    cancelled = audit_rows.last("SOLVE_CANCELLED")
    assert cancelled.entity_id == job_id
    assert cancelled.actor_id == registrar.actor_id
    assert cancelled.after["status"] == "CANCELLED"


def test_solve_writes_require_solve_run_capability(
    client, registrar, non_registrar, snapshot, setup, projection
):
    headers = non_registrar.headers
    body = {
        "projection_version_id": projection["projection_version_id"],
        "weight_profile_id": "balanced",
    }
    assert client.post("/api/solves", json=body, headers=headers).status_code == 403
    job_id = submit(client, registrar, projection["projection_version_id"])
    assert client.post(f"/api/solves/{job_id}/cancel", headers=headers).status_code == 403


def test_solve_writes_require_an_actor(client, registrar, snapshot, setup, projection):
    body = {
        "projection_version_id": projection["projection_version_id"],
        "weight_profile_id": "balanced",
    }
    assert client.post("/api/solves", json=body).status_code == 401
    job_id = submit(client, registrar, projection["projection_version_id"])
    assert client.post(f"/api/solves/{job_id}/cancel").status_code == 401

"""Seam 1: async solve jobs through FastAPI + FakeIB + the worker entry point.

A solve job is the asynchronous boundary around the pure solver kernel: the
Registrar pins a projection version (which itself pins the snapshot and setup
version it was computed from) plus a weight profile, a worker claims the
oldest queued job, builds the kernel's `SolveInput` and stores the outcome.
Polling needs no actor; submitting and cancelling do.
"""

from __future__ import annotations

import uuid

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


def publish_setup_with_faculty(client, registrar, snapshot, faculty: list[dict]) -> dict:
    """Publish a setup version whose faculty rules are `faculty`, for this term.

    Everything else in the draft stays as `solve_setup_payload()` has it, so two
    published setups differ only in the Registrar's faculty rules.
    """
    payload = {**solve_setup_payload(), "faculty": faculty}
    params = {"term_id": snapshot["term_id"]}
    stored = client.put(
        "/api/setup/draft", json=payload, params=params, headers=registrar.headers
    )
    assert stored.status_code == 200, stored.text
    published = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert published.status_code == 201, published.text
    return published.json()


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


def test_submit_with_a_pinned_row_that_is_gone_is_a_conflict(
    client, registrar, snapshot, setup, projection, session_factory
):
    """A pinned snapshot that no longer exists is the same 409 the export routes answer."""
    from campus_sat.db.models import Snapshot

    with session_factory() as session:
        session.delete(session.get(Snapshot, uuid.UUID(snapshot["snapshot_id"])))
        session.commit()
    resp = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection["projection_version_id"],
            "weight_profile_id": "balanced",
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 409, resp.text
    assert "pins a snapshot" in resp.json()["detail"]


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


# --- the pinned setup version is the Registrar's faculty rules ------------------


def test_solve_honours_the_pinned_setup_faculty_qualifications(
    client, registrar, snapshot, run_worker_once
):
    """A setup saying only F2 may teach CS101 beats the snapshot's IB roster.

    The snapshot's IB faculty dataset qualifies F1 for both CS101 and MATH101
    and F2 for CS101; the Registrar published a setup that leaves F1 qualified
    for MATH101 only. The solve must staff CS101-01 with F2, who the setup says
    is the only qualified instructor, not with F1.
    """
    published = publish_setup_with_faculty(
        client,
        registrar,
        snapshot,
        [
            {"id": "F1", "courses": ["MATH101"], "contact_hour_limit": 12},
            {"id": "F2", "courses": ["CS101"], "contact_hour_limit": 12},
            {"id": "F3", "courses": ["MATH101"], "contact_hour_limit": 12},
        ],
    )
    projection = create_projection(
        client, registrar, TERM_ID, snapshot["snapshot_id"], published["setup_version_id"]
    )
    job_id = submit(client, registrar, projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)

    assert view["status"] == "FEASIBLE"
    assert view["pinned"]["setup_version_id"] == published["setup_version_id"]
    assert view["best_so_far"]["CS101-01"]["faculty_id"] == "F2"
    assert view["best_so_far"]["MATH101-01"]["faculty_id"] in {"F1", "F3"}


def test_solve_honours_the_pinned_setup_contact_hour_limits(
    client, registrar, snapshot, run_worker_once
):
    """A setup allowing zero contact hours makes every placement an overload.

    The snapshot's IB faculty dataset gives every member a limit of 12 hours,
    under which a two-section term carries no overload at all. The Registrar's
    pinned setup allows 0, so each taught hour must be flagged as an overload.
    """
    published = publish_setup_with_faculty(
        client,
        registrar,
        snapshot,
        [
            {"id": "F1", "courses": ["CS101", "MATH101"], "contact_hour_limit": 0},
            {"id": "F2", "courses": ["CS101"], "contact_hour_limit": 0},
            {"id": "F3", "courses": ["MATH101"], "contact_hour_limit": 0},
        ],
    )
    projection = create_projection(
        client, registrar, TERM_ID, snapshot["snapshot_id"], published["setup_version_id"]
    )
    job_id = submit(client, registrar, projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)

    assert view["status"] == "FEASIBLE"
    overloads = view["metrics"]["overloads"]
    assert overloads, "a zero contact-hour limit makes every taught hour an overload"
    assert all(overload["excess_hours"] == 1.0 for overload in overloads)
    assert {overload["faculty_id"] for overload in overloads} <= {"F1", "F2", "F3"}
    assert view["metrics"]["soft_penalty"] >= 1000.0 * len(overloads)


def test_a_faculty_member_absent_from_the_setup_falls_back_to_the_snapshot(
    client, registrar, snapshot, run_worker_once
):
    """Only the faculty the setup names take its rules; the rest stay IB's.

    The setup names F1 and F2 (both CS101 only) and is silent about F3, so the
    projection leaves MATH101 unstaffed. With one MATH101 section pinned by the
    Registrar, the solve can only staff it from the snapshot's IB roster, where
    F3 is qualified for MATH101: a setup that dropped F3 entirely would be
    infeasible.
    """
    published = publish_setup_with_faculty(
        client,
        registrar,
        snapshot,
        [
            {"id": "F1", "courses": ["CS101"], "contact_hour_limit": 12},
            {"id": "F2", "courses": ["CS101"], "contact_hour_limit": 12},
        ],
    )
    projection = create_projection(
        client, registrar, TERM_ID, snapshot["snapshot_id"], published["setup_version_id"]
    )
    override = client.post(
        f"/api/projections/{projection['projection_version_id']}/overrides",
        json={"course_id": "MATH101", "sections": 1, "reason": "Registrar pinned a section"},
        headers=registrar.headers,
    )
    assert override.status_code == 201, override.text

    job_id = submit(client, registrar, override.json()["projection_version_id_new"])
    view = run_and_poll(client, run_worker_once, job_id)

    assert view["status"] == "FEASIBLE"
    assert view["best_so_far"]["MATH101-01"]["faculty_id"] == "F3"
    assert view["best_so_far"]["CS101-01"]["faculty_id"] in {"F1", "F2"}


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


def test_unknown_kernel_status_is_recorded_failed_not_stored(
    client, registrar, snapshot, setup, projection, run_worker_once, monkeypatch
):
    """A kernel status outside the job states fails the job instead of the poll."""
    from campus_sat.solver import job_runner

    job_id = submit(client, registrar, projection["projection_version_id"])
    real_solve = job_runner.solve

    def unknown_status_kernel(inp):
        return real_solve(inp).model_copy(update={"status": "BOGUS"})

    monkeypatch.setattr(job_runner, "solve", unknown_status_kernel)
    run_worker_once()

    view = poll(client, job_id)
    assert view["status"] == "FAILED"
    assert "unknown status" in view["error"]
    assert "BOGUS" in view["error"]
    assert view["best_so_far"] is None


def test_finish_audit_records_the_observed_before_status(
    client,
    registrar,
    snapshot,
    setup,
    projection,
    run_worker_once,
    session_factory,
    monkeypatch,
    audit_rows,
):
    import uuid

    from sqlalchemy import update

    from campus_sat.solver import job_runner
    from campus_sat.solver.job_models import SolveJob, SolveJobStatus

    job_id = submit(client, registrar, projection["projection_version_id"])
    real_solve = job_runner.solve

    def solve_then_change_row(inp):
        output = real_solve(inp)
        # Another actor moves the row while CP-SAT is working: the audit's
        # `before` must be the status this worker observed, not a literal.
        with session_factory() as other:
            other.execute(
                update(SolveJob)
                .where(SolveJob.id == uuid.UUID(job_id))
                .values(status=SolveJobStatus.QUEUED.value)
            )
            other.commit()
        return output

    monkeypatch.setattr(job_runner, "solve", solve_then_change_row)
    run_worker_once()

    entry = audit_rows.last("SOLVE_FINISHED")
    assert entry.before == {"status": SolveJobStatus.QUEUED.value}
    assert entry.after["status"] == SolveJobStatus.FEASIBLE.value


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


# --- a pending cancellation is visible before the run ends ----------------------


def test_a_pending_cancellation_is_visible_while_the_job_is_running(
    client, registrar, snapshot, setup, projection, run_worker_once, monkeypatch
):
    """Cancelling a RUNNING job is a request, and the client can see that it landed.

    The job stays RUNNING until the worker finishes, but a subsequent GET (and
    the cancel response itself) must report `cancel_requested == True`, so a
    poller can tell a pending cancellation from a job nobody cancelled.
    """
    from campus_sat.solver import job_runner

    job_id = submit(client, registrar, projection["projection_version_id"])
    assert poll(client, job_id)["cancel_requested"] is False

    real_solve = job_runner.solve
    seen: dict = {}

    def solve_then_cancel(inp):
        output = real_solve(inp)
        # The claim is committed before the solve, so the job is RUNNING while
        # CP-SAT works and the cancel is a request, not a state change.
        seen["before"] = poll(client, job_id)
        response = client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
        seen["cancel_code"] = response.status_code
        seen["cancel_body"] = response.json()
        seen["after"] = poll(client, job_id)
        return output

    monkeypatch.setattr(job_runner, "solve", solve_then_cancel)
    run_worker_once()

    assert seen["before"]["status"] == "RUNNING"
    assert seen["before"]["cancel_requested"] is False
    assert seen["cancel_code"] == 200
    assert seen["cancel_body"]["status"] == "RUNNING"
    assert seen["cancel_body"]["cancel_requested"] is True
    assert seen["after"]["status"] == "RUNNING"
    assert seen["after"]["cancel_requested"] is True
    # Once the solver returns, the runner honours the pending cancellation.
    assert poll(client, job_id)["status"] == "CANCELLED"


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


# --- a feasible solve job becomes a provisional proposal -------------------------


def test_feasible_job_proposal_approves_to_the_terms_approved_schedule(
    client,
    registrar,
    snapshot,
    setup,
    projection,
    run_worker_once,
    audit_rows,
    session_factory,
):
    """The browser dry-run gap: solve management now reaches an approved schedule.

    The job's result becomes a `PROPOSED` proposal pinned to the job's snapshot
    and projection, and the ordinary approval route turns it into the term's
    first approved schedule version - the one re-optimise and options read.
    """
    from campus_sat.schedule.reexport import latest_approved_version

    job_id = submit(client, registrar, projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)
    assert view["status"] == "FEASIBLE"

    resp = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    proposal = resp.json()
    assert proposal["status"] == "PROPOSED"
    assert proposal["term_id"] == TERM_ID
    assert proposal["snapshot_id"] == snapshot["snapshot_id"]
    assert proposal["base_version_id"] is None
    assert proposal["requested_by"] == registrar.actor_id
    assert proposal["section_count"] == 2
    assert set(proposal["sections"]) == {f"{TERM_ID}|CS101|001", f"{TERM_ID}|MATH101|001"}

    placement = view["best_so_far"]["CS101-01"]
    write = proposal["sections"][f"{TERM_ID}|CS101|001"]
    assert write["key"] == {"term_id": TERM_ID, "course_id": "CS101", "section": "001"}
    assert write["faculty_id"] == placement["faculty_id"]
    assert write["room_id"] == placement["room_id"]
    assert write["capacity"] == projection["assumptions"]["section_capacity"]["CS101"]["value"]
    assert len(write["meeting_times"]) == 1
    assert write["meeting_times"][0].startswith(",".join(placement["days"]) + " ")

    entry = audit_rows.last("PROVISIONAL_PROPOSED")
    assert entry.entity == "schedule_proposal"
    assert entry.entity_id == proposal["proposal_id"]
    assert entry.actor_id == registrar.actor_id
    assert entry.after["solve_job_id"] == job_id
    assert entry.after["term_id"] == TERM_ID
    assert entry.after["snapshot_id"] == snapshot["snapshot_id"]
    assert entry.after["projection_version_id"] == projection["projection_version_id"]

    approved = client.post(
        f"/api/proposals/{proposal['proposal_id']}/approve", headers=registrar.headers
    )
    assert approved.status_code == 201, approved.text
    version = approved.json()
    assert version["proposal_id"] == proposal["proposal_id"]
    assert version["term_id"] == TERM_ID
    assert version["version"] == 1
    assert version["stage"] == "PROVISIONAL"
    assert version["approved_by"] == registrar.actor_id
    assert version["snapshot_id"] == snapshot["snapshot_id"]
    assert version["section_count"] == 2
    assert set(version["sections"]) == set(proposal["sections"])

    with session_factory() as session:
        latest = latest_approved_version(session, TERM_ID)
    assert latest is not None
    assert latest.id == uuid.UUID(version["schedule_version_id"])
    assert latest.proposal_id == uuid.UUID(proposal["proposal_id"])

    read = client.get(f"/api/proposals/{proposal['proposal_id']}")
    assert read.status_code == 200, read.text
    assert read.json()["status"] == "APPROVED"


def test_infeasible_job_cannot_become_a_proposal(
    client, registrar, impossible_projection, run_worker_once
):
    job_id = submit(client, registrar, impossible_projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)
    assert view["status"] == "INFEASIBLE"
    resp = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "INFEASIBLE" in detail
    assert "FEASIBLE" in detail


def test_a_queued_job_cannot_become_a_proposal(client, registrar, snapshot, setup, projection):
    job_id = submit(client, registrar, projection["projection_version_id"])
    resp = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    assert "QUEUED" in resp.json()["detail"]


def test_a_feasible_job_without_a_result_cannot_become_a_proposal(
    client, registrar, snapshot, setup, projection, run_worker_once, session_factory
):
    from campus_sat.solver.job_models import SolveJob

    job_id = submit(client, registrar, projection["projection_version_id"])
    assert run_and_poll(client, run_worker_once, job_id)["status"] == "FEASIBLE"
    with session_factory() as session:
        job = session.get(SolveJob, uuid.UUID(job_id))
        job.best_so_far = None
        session.commit()

    resp = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    assert "best-so-far" in resp.json()["detail"]


def test_a_result_missing_a_projected_section_is_refused_not_written(
    client, registrar, snapshot, setup, projection, run_worker_once, session_factory
):
    from campus_sat.solver.job_models import SolveJob

    job_id = submit(client, registrar, projection["projection_version_id"])
    view = run_and_poll(client, run_worker_once, job_id)
    with session_factory() as session:
        job = session.get(SolveJob, uuid.UUID(job_id))
        job.best_so_far = {"CS101-01": view["best_so_far"]["CS101-01"]}
        session.commit()

    resp = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert resp.status_code == 409, resp.text
    assert "MATH101-01" in resp.json()["detail"]
    assert "unplaced" in resp.json()["detail"]


def test_proposal_of_an_unknown_job_is_404(client, registrar):
    missing = "00000000-0000-0000-0000-000000000000"
    resp = client.post(f"/api/solves/{missing}/proposal", headers=registrar.headers)
    assert resp.status_code == 404, resp.text


def test_proposing_from_a_job_requires_solve_run_and_an_actor(
    client, registrar, non_registrar, snapshot, setup, projection, run_worker_once
):
    job_id = submit(client, registrar, projection["projection_version_id"])
    assert run_and_poll(client, run_worker_once, job_id)["status"] == "FEASIBLE"
    denied = client.post(f"/api/solves/{job_id}/proposal", headers=non_registrar.headers)
    assert denied.status_code == 403, denied.text
    assert client.post(f"/api/solves/{job_id}/proposal").status_code == 401
    allowed = client.post(f"/api/solves/{job_id}/proposal", headers=registrar.headers)
    assert allowed.status_code == 201, allowed.text

"""Seam 1: per-institute constraint and weight-profile configuration.

The constraint taxonomy is frozen configuration, never solver code: every
constraint is `{key, statement, hard|soft, weight, enabled, parameters,
effective_from}`. Editing the draft and publishing freezes an immutable,
effective-dated, audited version; a solve job pins the version it reads and the
kernel scores or enforces exactly what the configuration says.

The tests below drive the configuration through the real FastAPI workflow:
solving a projection, re-optimising Snapshot 2 and comparing weight-profile
options, with no redeploy and no code change between configurations.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from campus_sat.ib.fake_ib import FakeIB, TermFixture
from campus_sat.schedule.versions import ProposalView
from campus_sat.solver.models import DriftKind
from tests.fixtures.constraint_fixture import (
    HOURLY_SLOTS,
    REOPT_ENROLLMENTS,
    REOPT_TERM_ID,
    SOLVE_TERM_ID,
    TIGHT_TERM_ID,
    PreparedReoptimisation,
    make_preference_term,
    make_reoptimisation_term,
    make_tight_term,
    preference_setup_payload,
    prepare_reoptimisation,
    reopt_provisional_plan,
    reopt_setup_payload,
    tight_setup_payload,
)

#: The Registrar's request headers (the conftest actor id).
HEADERS = {"X-Actor-Id": "registrar"}

#: The frozen taxonomy the configuration exposes.
HARD_KEYS = {
    "room_capacity",
    "room_eligibility",
    "faculty_qualification",
    "faculty_no_double_booking",
    "faculty_unavailability",
    "student_no_clash",
    "lecture_lab_linkage",
    "term_dates",
    "section_ceiling",
}
SOFT_KEYS = {
    "faculty_time_preference",
    "time_spread",
    "room_utilisation_affinity",
    "drift",
    "contact_hour_limit",
}

#: The effective date every constraint carries in the edited-config test.
EFFECTIVE_DATE = "2027-01-15"


# --- configuration helpers --------------------------------------------------------


def get_config(client) -> list[dict]:
    """The constraint draft an edit starts from (the API's `constraints` list)."""
    resp = client.get("/api/config/constraints", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()["constraints"]


def edit(defs: list[dict], key: str, **changes) -> list[dict]:
    """One constraint's fields changed, every other constraint untouched."""
    return [{**definition, **changes} if definition["key"] == key else definition for definition in defs]


def disable(defs: list[dict], key: str) -> list[dict]:
    return edit(defs, key, enabled=False)


def flip(defs: list[dict], key: str, kind: str) -> list[dict]:
    return edit(defs, key, kind=kind)


def set_param(defs: list[dict], path: str, value) -> list[dict]:
    """Set one parameter by its dotted path (`drift.same_day_window_minutes`)."""
    key, _, name = path.partition(".")
    return set_params(defs, key, **{name: value})


def set_params(defs: list[dict], key: str, **parameters) -> list[dict]:
    out = []
    for definition in defs:
        if definition["key"] == key:
            out.append(
                {**definition, "parameters": {**definition.get("parameters", {}), **parameters}}
            )
        else:
            out.append(definition)
    return out


def set_effective_from(defs: list[dict], effective_from: str) -> list[dict]:
    return [{**definition, "effective_from": effective_from} for definition in defs]


def edited(defs: list[dict]) -> list[dict]:
    """The draft edited ready to publish: drift window 90, effective 2027-01-15."""
    return set_effective_from(set_param(defs, "drift.same_day_window_minutes", 90), EFFECTIVE_DATE)


def with_hourly_grid(defs: list[dict]) -> list[dict]:
    """Term dates configured as an hourly 08:00-12:00 teaching grid."""
    return set_params(
        defs,
        "term_dates",
        days=["MON", "TUE", "WED", "THU", "FRI"],
        slots_per_day_minutes=HOURLY_SLOTS,
        holidays=[],
    )


def put_constraints(client, defs: list[dict]):
    return client.put(
        "/api/config/constraints", json={"constraints": defs}, headers=HEADERS
    )


def publish(client, defs: list[dict]) -> dict:
    """PUT the edited draft, then publish it as a new immutable version."""
    stored = put_constraints(client, defs)
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/config/constraints/publish", headers=HEADERS)
    assert resp.status_code == 201, resp.text
    return resp.json()


def reasons_of(resp) -> str:
    assert resp.status_code == 422, resp.text
    return " ".join(error["reason"] for error in resp.json()["errors"])


# --- solve-job helpers --------------------------------------------------------------


@dataclass(frozen=True)
class SolveOutcome:
    """One solve job's polled view, with the fields the assertions read."""

    job: dict

    @property
    def status(self) -> str:
        return self.job["status"]

    @property
    def metrics(self) -> dict:
        return self.job["metrics"]


def run_solve(client, registrar, run_worker_once, projection_version_id, **extra) -> SolveOutcome:
    resp = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection_version_id,
            "weight_profile_id": "balanced",
            **extra,
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 202, resp.text
    run_worker_once()
    view = client.get(f"/api/solves/{resp.json()['job_id']}", headers=registrar.headers)
    assert view.status_code == 200, view.text
    return SolveOutcome(job=view.json())


@pytest.fixture()
def run_worker_once(session_factory):
    """Run the worker loop once against the shared in-memory database."""

    def run() -> None:
        from campus_sat.solver.job_runner import run_next_job

        with session_factory() as session:
            run_next_job(session)

    return run


# --- re-optimisation helpers ----------------------------------------------------------


def reoptimise(client, registrar, *, allow_day_changes_for=()) -> ProposalView:
    """POST one re-optimisation, then read the proposal it recorded."""
    resp = client.post(
        f"/api/terms/{REOPT_TERM_ID}/reoptimise",
        json={"allow_day_changes_for": list(allow_day_changes_for)},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    proposal = client.get(
        f"/api/proposals/{resp.json()['proposal_id']}", headers=registrar.headers
    )
    assert proposal.status_code == 200, proposal.text
    return ProposalView.model_validate(proposal.json())


# --- fixtures -------------------------------------------------------------------------


@pytest.fixture()
def term_fixture() -> TermFixture:
    """Overrides the shared fixture: the `client` below serves the preference term."""
    return make_preference_term()


@pytest.fixture()
def snapshot(client, registrar) -> dict:
    resp = client.post(f"/api/terms/{SOLVE_TERM_ID}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _publish_setup(client, registrar, term_id: str, payload: dict) -> dict:
    params = {"term_id": term_id}
    stored = client.put(
        "/api/setup/draft", json=payload, params=params, headers=registrar.headers
    )
    assert stored.status_code == 200, stored.text
    resp = client.post("/api/setup/publish", params=params, headers=registrar.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def setup(client, registrar, snapshot) -> dict:
    return _publish_setup(client, registrar, SOLVE_TERM_ID, preference_setup_payload())


@pytest.fixture()
def projection(client, registrar, snapshot, setup) -> dict:
    resp = client.post(
        f"/api/terms/{SOLVE_TERM_ID}/projections",
        json={
            "snapshot_id": snapshot["snapshot_id"],
            "setup_version_id": setup["setup_version_id"],
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def overloaded_projection(client, registrar) -> dict:
    """The preference term with a one-hour contact limit: every 2-section term overloads."""
    snap = client.post(f"/api/terms/{SOLVE_TERM_ID}/snapshots", headers=registrar.headers)
    assert snap.status_code == 201, snap.text
    published = _publish_setup(
        client, registrar, SOLVE_TERM_ID, preference_setup_payload(contact_hour_limit=1)
    )
    resp = client.post(
        f"/api/terms/{SOLVE_TERM_ID}/projections",
        json={
            "snapshot_id": snap.json()["snapshot_id"],
            "setup_version_id": published["setup_version_id"],
        },
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture()
def tight_snapshot(client, registrar) -> dict:
    """A projected row for the tight term: one section needing 30 seats in a 10-seat room."""
    tight = make_tight_term()
    app_ib = client.app.state.ib
    client.app.state.ib = FakeIB(tight)
    try:
        snap = client.post(f"/api/terms/{TIGHT_TERM_ID}/snapshots", headers=registrar.headers)
        assert snap.status_code == 201, snap.text
        published = _publish_setup(client, registrar, TIGHT_TERM_ID, tight_setup_payload())
        resp = client.post(
            f"/api/terms/{TIGHT_TERM_ID}/projections",
            json={
                "snapshot_id": snap.json()["snapshot_id"],
                "setup_version_id": published["setup_version_id"],
                "section_capacity": {"CS101": 30},
            },
            headers=registrar.headers,
        )
        assert resp.status_code == 201, resp.text
    finally:
        client.app.state.ib = app_ib
    return resp.json()


@pytest.fixture()
def reopt_ready(session_factory, client, registrar) -> PreparedReoptimisation:
    """T1 provisionally approved, Snapshot 2 pulled, an hourly grid published."""
    term = make_reoptimisation_term()
    prepared = prepare_reoptimisation(
        session_factory,
        client,
        registrar,
        term,
        plan=reopt_provisional_plan(),
        enrollments=REOPT_ENROLLMENTS,
    )
    publish(client, with_hourly_grid(get_config(client)))
    return prepared


# --- Step 1: the brief's four failing tests -------------------------------------------


def test_disabling_soft_constraint_changes_solve_without_deploy(
    client, registrar, snapshot, setup, projection, run_worker_once
):
    base = run_solve(client, registrar, run_worker_once, projection["projection_version_id"])
    assert base.status == "FEASIBLE"
    assert base.metrics["preference_violations"] == 1
    assert base.metrics["soft_penalty"] == 1.0
    assert base.job["pinned"]["constraint_config_version_id"] is None

    cfg = get_config(client)
    publish(client, disable(cfg, "faculty_time_preference"))
    after = run_solve(client, registrar, run_worker_once, projection["projection_version_id"])

    assert (
        after.job["pinned"]["constraint_config_version_id"]
        != base.job["pinned"]["constraint_config_version_id"]
    )
    assert after.metrics["soft_penalty"] != base.metrics["soft_penalty"]
    assert after.metrics["soft_penalty"] == 0.0
    assert after.status == "FEASIBLE"


def test_flip_hard_to_soft_lets_previously_infeasible_term_solve(
    client, registrar, tight_snapshot, run_worker_once
):
    before = run_solve(
        client, registrar, run_worker_once, tight_snapshot["projection_version_id"]
    )
    assert before.status == "INFEASIBLE"
    assert "room_capacity" in before.job["diagnostic"]["conflicting_constraints"]

    publish(client, flip(get_config(client), "room_capacity", "soft"))
    out = run_solve(client, registrar, run_worker_once, tight_snapshot["projection_version_id"])

    assert out.status == "FEASIBLE"
    assert out.metrics["hard_violations"] == 0  # capacity now soft penalty
    assert out.metrics["soft_penalty"] > 0.0


def test_config_publish_is_audited_and_effective_dated(client, registrar, audit_rows):
    publish(client, edited(get_config(client)))
    row = audit_rows.last("CONSTRAINT_CONFIG_PUBLISHED")
    assert row.after["constraints"]["drift.same_day_window_minutes"] == 90
    assert row.after["constraints"]["drift"]["parameters"]["same_day_window_minutes"] == 90
    assert row.after["effective_from"] == EFFECTIVE_DATE
    assert row.after["constraints"]["drift"]["effective_from"] == EFFECTIVE_DATE
    assert row.actor_id == registrar.actor_id
    assert row.entity == "constraint_config_version"


def test_drift_window_parameter_is_honoured(client, registrar, reopt_ready):
    publish(client, set_param(get_config(client), "drift.same_day_window_minutes", 0))
    proposal = reoptimise(client, registrar)
    assert all(k != DriftKind.TIME_SHIFT for k in proposal.drift.sections_moved.values())


# --- what the configuration must also hold -------------------------------------------


def test_the_default_drift_window_allows_a_same_day_time_shift(client, registrar, reopt_ready):
    """With the 60-minute window, the override clash resolves by a TIME_SHIFT."""
    proposal = reoptimise(client, registrar)
    assert proposal.drift is not None
    assert DriftKind.TIME_SHIFT in proposal.drift.sections_moved.values()


def test_contact_hour_limit_flipped_hard_forbids_overload(
    client, registrar, overloaded_projection, run_worker_once
):
    base = run_solve(
        client, registrar, run_worker_once, overloaded_projection["projection_version_id"]
    )
    assert base.status == "FEASIBLE"
    assert [overload["faculty_id"] for overload in base.metrics["overloads"]] == ["F1"]

    publish(client, flip(get_config(client), "contact_hour_limit", "hard"))
    out = run_solve(
        client, registrar, run_worker_once, overloaded_projection["projection_version_id"]
    )
    assert out.status == "INFEASIBLE"
    assert "contact_hours" in out.job["diagnostic"]["conflicting_constraints"]


def project_courses(
    client,
    registrar,
    snapshot: dict,
    setup: dict,
    section_capacity: dict[str, int] | None = None,
    instructor_capacity: dict[str, int] | None = None,
) -> tuple[dict[str, dict], dict]:
    """Create one projection version; its courses by id and its assumptions."""
    body: dict = {
        "snapshot_id": snapshot["snapshot_id"],
        "setup_version_id": setup["setup_version_id"],
    }
    if section_capacity:
        body["section_capacity"] = section_capacity
    if instructor_capacity:
        body["instructor_capacity"] = instructor_capacity
    resp = client.post(
        f"/api/terms/{SOLVE_TERM_ID}/projections", json=body, headers=registrar.headers
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    return {course["course_id"]: course for course in payload["courses"]}, payload["assumptions"]


def test_section_ceiling_config_governs_the_projection(client, registrar, snapshot, setup):
    """The `section_ceiling` constraint's kind/enabled governs the projected ceiling.

    Each course needs 2 sections (5 eligible students at 3 seats a section) but
    only 1 qualified instructor: the default hard ceiling caps it at 1 section
    and leaves 2 students unmet. Disabling or softening the constraint raises
    the projection to what demand needs - and soft prices the excess instead.
    """
    capacity = {"CS101": 3, "MATH101": 3}

    hard_courses, hard_assumptions = project_courses(
        client, registrar, snapshot, setup, capacity
    )
    assert hard_courses["CS101"]["sections"] == 1
    assert hard_courses["CS101"]["instructor_cap_applied"] is True
    assert sum(hard_courses["CS101"]["unmet_by_tier"].values()) == 2
    assert hard_assumptions["section_ceiling_constraint"]["mode"] == "hard"
    assert hard_assumptions["section_ceiling"]["CS101"]["blocked_sections"] == 1

    publish(client, disable(get_config(client), "section_ceiling"))
    off_courses, off_assumptions = project_courses(
        client, registrar, snapshot, setup, capacity
    )
    assert off_courses["CS101"]["sections"] == 2
    assert off_courses["CS101"]["instructor_cap_applied"] is False
    assert sum(off_courses["CS101"]["unmet_by_tier"].values()) == 0
    assert off_assumptions["section_ceiling_constraint"]["mode"] == "off"
    assert off_assumptions["section_ceiling"]["CS101"]["penalty"] == 0.0

    publish(client, edit(get_config(client), "section_ceiling", kind="soft", enabled=True))
    soft_courses, soft_assumptions = project_courses(
        client, registrar, snapshot, setup, capacity
    )
    assert soft_courses["CS101"]["sections"] == 2
    assert sum(soft_courses["CS101"]["unmet_by_tier"].values()) == 0
    assert soft_assumptions["section_ceiling_constraint"]["mode"] == "soft"
    assert soft_assumptions["section_ceiling"]["CS101"]["excess_sections"] == 1
    assert soft_assumptions["section_ceiling"]["CS101"]["penalty"] > 0.0


def test_a_disabled_section_ceiling_records_the_instructor_capacity_it_ignored(
    client, registrar, snapshot, setup
):
    """An explicit cap a disabled ceiling does not apply is disclosed, not dropped."""
    publish(client, disable(get_config(client), "section_ceiling"))
    courses, assumptions = project_courses(
        client,
        registrar,
        snapshot,
        setup,
        section_capacity={"CS101": 3, "MATH101": 3},
        instructor_capacity={"CS101": 1},
    )
    ceiling = assumptions["section_ceiling"]
    assert ceiling["CS101"]["mode"] == "off"
    assert ceiling["CS101"]["ignored_assumption"] == "instructor_capacity"
    # Demand, not the ignored cap of one instructor: two sections are projected.
    assert courses["CS101"]["sections"] == 2
    # A course whose cap was never requested has no ignored assumption to note.
    assert ceiling["MATH101"]["ignored_assumption"] is None


def test_the_projection_audit_records_the_constraint_configuration_it_read(
    client, registrar, snapshot, setup, audit_rows
):
    project_courses(client, registrar, snapshot, setup)
    assert audit_rows.last("PROJECTION_CREATED").after["constraint_config_version_id"] is None

    published = publish(client, get_config(client))
    project_courses(client, registrar, snapshot, setup)
    assert (
        audit_rows.last("PROJECTION_CREATED").after["constraint_config_version_id"]
        == published["version_id"]
    )


def test_constraint_config_lists_the_frozen_taxonomy(client, registrar):
    resp = client.get("/api/config/constraints", headers=registrar.headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["current"] is None
    assert body["versions"] == []

    defs = {definition["key"]: definition for definition in body["constraints"]}
    assert set(defs) == HARD_KEYS | SOFT_KEYS
    assert {key for key in HARD_KEYS if defs[key]["kind"] == "hard"} == HARD_KEYS
    assert {key for key in SOFT_KEYS if defs[key]["kind"] == "soft"} == SOFT_KEYS
    for key, definition in defs.items():
        assert definition["statement"]
        assert definition["weight"] >= 0
        assert definition["effective_from"]  # an ISO date
        if key == "room_utilisation_affinity":
            # Declared in the taxonomy; the Phase 1 kernel has no building/hours
            # data to price it, so it starts off.
            assert definition["enabled"] is False
        else:
            assert definition["enabled"] is True
    assert defs["drift"]["parameters"]["same_day_window_minutes"] == 60
    assert defs["term_dates"]["parameters"]["days"] == ["MON", "TUE", "WED", "THU", "FRI"]


def test_invalid_configuration_is_rejected_with_a_reason(client, registrar):
    defs = get_config(client)

    unknown = defs[:-1] + [{**defs[-1], "key": "mystery_constraint"}]
    assert "mystery_constraint" in reasons_of(put_constraints(client, unknown))

    missing = defs[1:]
    assert defs[0]["key"] in reasons_of(put_constraints(client, missing))

    negative = edit(defs, "faculty_time_preference", weight=-3)
    assert "must not be negative" in reasons_of(put_constraints(client, negative)).lower()

    fractional = edit(defs, "faculty_time_preference", weight=1.5)
    assert "whole number" in reasons_of(put_constraints(client, fractional)).lower()

    bad_kind = edit(defs, "room_capacity", kind="sometimes")
    assert put_constraints(client, bad_kind).status_code == 422

    unknown_param = set_param(defs, "drift.mystery_parameter", 1)
    assert "unknown parameter 'mystery_parameter'" in reasons_of(
        put_constraints(client, unknown_param)
    )

    negative_window = set_param(defs, "drift.same_day_window_minutes", -1)
    assert "drift.same_day_window_minutes must be a whole number >= 0" in reasons_of(
        put_constraints(client, negative_window)
    )

    # Nothing invalid was stored: the draft is still the default configuration.
    stored = get_config(client)
    assert stored == defs


def test_publish_creates_an_immutable_versioned_history(client, registrar):
    v1 = publish(client, get_config(client))
    assert v1["version"] == 1
    assert v1["published_by"] == "registrar"
    assert v1["effective_from"]

    v2 = publish(client, set_param(get_config(client), "drift.same_day_window_minutes", 90))
    assert v2["version"] == 2
    assert v2["version_id"] != v1["version_id"]

    body = client.get("/api/config/constraints", headers=registrar.headers).json()
    assert body["current"]["version_id"] == v2["version_id"]
    versions = {version["version_id"]: version for version in body["versions"]}
    assert set(versions) == {v1["version_id"], v2["version_id"]}

    def window_of(version: dict) -> float:
        drift = next(d for d in version["constraints"] if d["key"] == "drift")
        return drift["parameters"]["same_day_window_minutes"]

    # Version 1 still holds what it was published with: versions never change.
    assert window_of(versions[v1["version_id"]]) == 60
    assert window_of(versions[v2["version_id"]]) == 90
    current = body["current"]
    assert window_of(current) == 90


def test_configured_effective_date_is_carried_on_the_publish(client, registrar):
    published = publish(client, set_effective_from(get_config(client), EFFECTIVE_DATE))
    assert published["effective_from"] == EFFECTIVE_DATE
    assert all(
        definition["effective_from"] == EFFECTIVE_DATE
        for definition in published["constraints"]
    )


def test_a_future_dated_version_is_not_current_until_its_effective_date(
    client, registrar, projection, run_worker_once
):
    """A version is pinned only once its `effective_from` has arrived."""
    in_force = publish(client, get_config(client))
    future = publish(client, set_effective_from(get_config(client), "2999-01-01"))
    # Publication order numbers the versions: the future-dated one keeps its turn.
    assert future["version"] == in_force["version"] + 1
    assert future["effective_from"] == "2999-01-01"

    body = client.get("/api/config/constraints", headers=registrar.headers).json()
    assert body["current"]["version_id"] == in_force["version_id"]
    assert {version["version_id"] for version in body["versions"]} == {
        in_force["version_id"],
        future["version_id"],
    }

    # A solve pins the version in force, not the future-dated one.
    out = run_solve(client, registrar, run_worker_once, projection["projection_version_id"])
    assert out.job["pinned"]["constraint_config_version_id"] == in_force["version_id"]


def test_config_edits_require_setup_edit_capability_and_an_actor(
    client, registrar, non_registrar
):
    defs = get_config(client)
    headers = non_registrar.headers
    assert client.get("/api/config/constraints", headers=headers).status_code == 403
    assert put_constraints(client, defs).status_code == 200  # the Registrar may edit
    # ...but the viewer may not re-edit or publish, nor read the weight profiles.
    denied_put = client.put(
        "/api/config/constraints", json={"constraints": defs}, headers=headers
    )
    assert denied_put.status_code == 403
    assert client.post("/api/config/constraints/publish", headers=headers).status_code == 403
    assert client.get("/api/config/weight-profiles", headers=headers).status_code == 403

    assert client.get("/api/config/constraints").status_code == 401
    assert client.put("/api/config/constraints", json={"constraints": defs}).status_code == 401
    assert client.post("/api/config/constraints/publish").status_code == 401
    assert client.get("/api/config/weight-profiles").status_code == 401


def test_solve_job_pins_the_published_constraint_config_version(
    client, registrar, projection, run_worker_once
):
    published = publish(client, get_config(client))
    out = run_solve(client, registrar, run_worker_once, projection["projection_version_id"])
    assert out.job["pinned"]["constraint_config_version_id"] == published["version_id"]

    # An explicitly named config version is pinned as given.
    pinned = run_solve(
        client,
        registrar,
        run_worker_once,
        projection["projection_version_id"],
        constraint_config_version_id=published["version_id"],
    )
    assert pinned.job["pinned"]["constraint_config_version_id"] == published["version_id"]

    # An unknown config version cannot be pinned.
    unknown = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection["projection_version_id"],
            "weight_profile_id": "balanced",
            "constraint_config_version_id": "00000000-0000-0000-0000-000000000000",
        },
        headers=registrar.headers,
    )
    assert unknown.status_code == 404, unknown.text

    # A config id that is not a UUID is an invalid request (422), not a missed lookup.
    not_a_uuid = client.post(
        "/api/solves",
        json={
            "projection_version_id": projection["projection_version_id"],
            "weight_profile_id": "balanced",
            "constraint_config_version_id": "not-a-version-id",
        },
        headers=registrar.headers,
    )
    assert not_a_uuid.status_code == 422, not_a_uuid.text


# --- weight profiles: built-in defaults, editable and versioned ------------------------


def test_weight_profiles_default_to_built_ins_and_are_editable(client, registrar, audit_rows):
    body = client.get("/api/config/weight-profiles", headers=registrar.headers).json()
    assert body["version"] is None
    profiles = body["profiles"]
    assert {profile["id"] for profile in profiles} == {
        "least-disruption",
        "faculty-friendly",
        "balanced",
    }

    exam_first = {
        "id": "exam-first",
        "name": "Exam-First",
        "weights": {
            "preference": 30,
            "spread": 30,
            "time_shift_per_student": 20,
            "day_change_per_student": 100,
            "overload_allowed": 1,
        },
    }
    edited_profiles = profiles + [exam_first]
    resp = client.put(
        "/api/config/weight-profiles",
        json={"profiles": edited_profiles},
        headers=registrar.headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == 1

    entry = audit_rows.last("WEIGHT_PROFILES_UPDATED")
    assert "exam-first" in [profile["id"] for profile in entry.after["profiles"]]
    assert entry.actor_id == registrar.actor_id

    again = client.get("/api/config/weight-profiles", headers=registrar.headers).json()
    assert again["version"] == 1
    assert "exam-first" in {profile["id"] for profile in again["profiles"]}

    second = client.put(
        "/api/config/weight-profiles",
        json={"profiles": edited_profiles},
        headers=registrar.headers,
    )
    assert second.status_code == 200, second.text
    assert second.json()["version"] == 2  # every save is a new version, never an edit


def test_invalid_weight_profile_is_rejected(client, registrar):
    profiles = client.get("/api/config/weight-profiles", headers=registrar.headers).json()[
        "profiles"
    ]
    base = profiles[0]

    def put(candidate: list[dict]):
        return client.put(
            "/api/config/weight-profiles",
            json={"profiles": candidate},
            headers=registrar.headers,
        )

    unknown_key = put(
        [dict(base, weights={**base["weights"], "mystery": 1})] + profiles[1:]
    )
    assert "mystery" in reasons_of(unknown_key)

    negative = put(
        [dict(base, weights={**base["weights"], "preference": -1})] + profiles[1:]
    )
    assert "preference must not be negative" in reasons_of(negative)

    duplicate = put(profiles + [profiles[0]])
    assert "is defined twice" in reasons_of(duplicate)

    blank = put([dict(base, id="   ")] + profiles[1:])
    assert "a weight profile id is required" in reasons_of(blank)


def test_configured_weight_profile_drives_the_options_comparison(client, registrar, reopt_ready):
    profiles = client.get("/api/config/weight-profiles", headers=registrar.headers).json()[
        "profiles"
    ]
    exam_first = {
        "id": "exam-first",
        "name": "Exam-First",
        "weights": {
            "preference": 10,
            "spread": 10,
            "time_shift_per_student": 20,
            "day_change_per_student": 100,
            "overload_allowed": 1,
        },
    }
    stored = client.put(
        "/api/config/weight-profiles",
        json={"profiles": profiles + [exam_first]},
        headers=registrar.headers,
    )
    assert stored.status_code == 200, stored.text

    resp = client.post(
        f"/api/terms/{REOPT_TERM_ID}/options",
        json={"profile_ids": ["exam-first"]},
        headers=registrar.headers,
    )
    assert resp.status_code == 201, resp.text
    option = resp.json()["options"]["exam-first"]
    assert option["profile_id"] == "exam-first"
    assert option["status"] == "FEASIBLE"

    # A profile id nobody configured is still refused.
    unknown = client.post(
        f"/api/terms/{REOPT_TERM_ID}/options",
        json={"profile_ids": ["mystery-profile"]},
        headers=registrar.headers,
    )
    assert unknown.status_code == 422, unknown.text
    assert "mystery-profile" in unknown.json()["detail"]

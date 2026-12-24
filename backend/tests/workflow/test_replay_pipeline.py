"""Seam 1: the acceptance replay pipeline (Task 11).

Term `T1` (a synthetic, fixture-only completed term) is uploaded to
`POST /api/replay`. The replay pipeline loads the term dataset through the IB
port and runs the whole Phase 1 chain on it - projection, provisional solve,
enrolment snapshot (Snapshot 2), re-optimisation, the weight-profile options
comparison, approval and a fake export - recording every solver measurement and
evaluating the five acceptance criteria in order:

`hard_violations`, `demand_matched`, `no_silent_overloads`, `registrar_effort`,
`accepted_without_manual_edits`.

A criterion is `True`/`False` when it was measured from real outputs and `None`
when it is blocked on missing real data: `registrar_effort` stays blocked until
a manual baseline is supplied rather than being fake-passed. Manual edits made
during a replay are captured as solver gaps (scenario + severity), and fixture
data can never produce a go/no-go (`signoff_ready` is false for it).
"""

from __future__ import annotations

import json
import time

import pytest

from tests.fixtures.replay_term import DATASET_PATH, ReplayFixture, dataset_payload

#: The manual edit the replay-with-edit test uploads: it moves CHEM-101-001
#: from its solved slot to FRI 14:00 (a legal slot of the Phase 1 grid).
ONE_MANUAL_EDIT = {"section": "CHEM-101-001", "days": ["FRI"], "start_min": 840}


# --- fixtures and helpers ---------------------------------------------------------


@pytest.fixture()
def replay_fixture() -> ReplayFixture:
    return ReplayFixture()


class _AttrDict(dict):
    """A JSON object readable as a mapping or as attributes.

    The brief's assertions read report items both ways (`c.name` and
    `criteria[0]["passed"]`), so the polled report keeps both.
    """

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - a missing field is a test bug
            raise AttributeError(name) from exc


def _wrapped(value):
    if isinstance(value, dict):
        return _AttrDict({key: _wrapped(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_wrapped(item) for item in value]
    return value


def start_replay(client, registrar, files: dict) -> str:
    """Upload one replay dataset (and optional baseline); return its replay id."""
    response = client.post("/api/replay", files=files, headers=registrar.headers)
    assert response.status_code == 201, response.text
    return response.json()["replay_id"]


def poll(client, rid: str, *, timeout: float = 30.0) -> _AttrDict:
    """Read the replay report once the run has completed."""
    deadline = time.monotonic() + timeout
    response = client.get(f"/api/replay/{rid}")
    while response.status_code != 200 and time.monotonic() < deadline:
        time.sleep(0.01)
        response = client.get(f"/api/replay/{rid}")
    assert response.status_code == 200, response.text
    return _wrapped(response.json())


def run_with_one_manual_edit(client, registrar, replay_fixture) -> _AttrDict:
    """Run a replay whose dataset carries one Registrar hand edit."""
    rid = start_replay(client, registrar, replay_fixture.files_with_manual_edit(ONE_MANUAL_EDIT))
    return poll(client, rid)


# --- the brief's tests -------------------------------------------------------------


def test_replay_pipeline_runs_end_to_end_on_fixture(client, registrar, replay_fixture):
    rid = start_replay(client, registrar, replay_fixture.files)
    report = poll(client, rid)
    assert [c.name for c in report["criteria"]] == [
        "hard_violations",
        "demand_matched",
        "no_silent_overloads",
        "registrar_effort",
        "accepted_without_manual_edits",
    ]
    assert report["criteria"][0]["passed"] is True
    assert (
        report["criteria"][3]["passed"] is None
    )  # no manual baseline provided -> blocked, not fake-passed


def test_manual_edits_during_replay_become_solver_gaps(client, registrar, replay_fixture):
    report = run_with_one_manual_edit(client, registrar, replay_fixture)
    assert report["solver_gaps"][0].scenario and report["solver_gaps"][0].severity


def test_measurement_feeds_budget_recommendation(client, registrar, replay_fixture):
    rid = start_replay(client, registrar, replay_fixture.files)
    report = poll(client, rid)
    assert report["time_to_optimal"] and all(
        m.runtime_seconds > 0 for m in report["time_to_optimal"]
    )
    assert report["budget_recommendation"]  # per-institute-scale keys


def test_real_data_is_required_for_final_signoff(client, registrar, replay_fixture):
    rid = start_replay(client, registrar, replay_fixture.files)
    report = poll(client, rid)
    assert report["signoff_ready"] is False  # fixture data cannot produce go/no-go


# --- what the report must also hold ------------------------------------------------


def test_the_full_chain_passes_every_measured_criterion_on_the_fixture(
    client, registrar, replay_fixture
):
    rid = start_replay(client, registrar, replay_fixture.files)
    report = poll(client, rid)
    criteria = {c.name: c for c in report["criteria"]}
    assert criteria["hard_violations"].passed is True
    assert criteria["demand_matched"].passed is True
    assert criteria["no_silent_overloads"].passed is True
    assert criteria["accepted_without_manual_edits"].passed is True
    # Every criterion carries the evidence it was read from.
    assert all(c.evidence for c in report["criteria"])
    assert report["term_id"] == replay_fixture.term_id
    assert report["data_source"] == "fixture"


def test_measurements_cover_provisional_reoptimisation_and_every_profile(
    client, registrar, replay_fixture
):
    rid = start_replay(client, registrar, replay_fixture.files)
    report = poll(client, rid)
    jobs = [m.job for m in report["time_to_optimal"]]
    assert jobs[0] == "provisional_solve"
    assert "reoptimisation" in jobs
    assert {job for job in jobs if job.startswith("profile:")} == {
        "profile:least-disruption",
        "profile:faculty-friendly",
    }
    # The measured runs prove optimality and record their quality.
    assert all(m.proven_optimal is True for m in report["time_to_optimal"])
    assert all(m.sections > 0 for m in report["time_to_optimal"])
    # Quality per profile is the kernel's own metrics, one entry per profile.
    assert set(report["quality_by_profile"]) == {"least-disruption", "faculty-friendly"}
    for metrics in report["quality_by_profile"].values():
        assert metrics["hard_violations"] == 0
        assert metrics["runtime_seconds"] > 0
    # The budget recommendation is derived from the measurements at each scale.
    budget = report["budget_recommendation"]
    assert set(budget) == {"small", "medium", "large"}
    assert all(isinstance(value, int) and value >= 1 for value in budget.values())
    assert budget["small"] <= budget["medium"] <= budget["large"]


def test_a_manual_baseline_unblocks_registrar_effort(client, registrar, replay_fixture):
    rid = start_replay(client, registrar, replay_fixture.files_with_baseline(480.0))
    report = poll(client, rid)
    effort_criterion = report["criteria"][3]
    assert effort_criterion.name == "registrar_effort"
    assert effort_criterion.passed is True
    effort = report["effort"]
    assert effort["baseline_minutes"] == 480.0
    assert effort["replay_seconds"] > 0
    assert effort["saved_minutes"] > 0
    # A manual baseline on fixture data still cannot produce a sign-off.
    assert report["signoff_ready"] is False


def test_manual_edit_fails_accepted_without_manual_edits_and_is_gap_captured(
    client, registrar, replay_fixture
):
    report = run_with_one_manual_edit(client, registrar, replay_fixture)
    assert report["criteria"][4].passed is False
    gap = report["solver_gaps"][0]
    assert gap.scenario["term_id"] == replay_fixture.term_id
    assert gap.severity in {"low", "medium", "high"}
    assert gap.human_action["edits"][0]["section"] == "CHEM-101-001"
    assert gap.gap_log_id


def test_signoff_ready_needs_real_data_and_a_manual_baseline(client, registrar, replay_fixture):
    # Fixture data with a baseline: still no go/no-go.
    fixture_with_baseline = poll(
        client, start_replay(client, registrar, replay_fixture.files_with_baseline(480.0))
    )
    assert fixture_with_baseline["signoff_ready"] is False

    # Real data without a baseline: the effort criterion stays blocked.
    real_without_baseline = poll(
        client,
        start_replay(
            client, registrar, replay_fixture.files_for(data_source="real")
        ),
    )
    assert real_without_baseline["criteria"][3].passed is None
    assert real_without_baseline["signoff_ready"] is False

    # Real data plus a manual baseline and every criterion passing: go/no-go.
    real_with_baseline = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(data_source="real", registrar_minutes=480.0),
        ),
    )
    assert real_with_baseline["data_source"] == "real"
    assert all(c.passed is True for c in real_with_baseline["criteria"])
    assert real_with_baseline["signoff_ready"] is True


# --- the endpoint's contract --------------------------------------------------------


def test_replay_requires_the_registrar_capabilities_and_an_actor(
    client, registrar, non_registrar, replay_fixture
):
    denied = client.post("/api/replay", files=replay_fixture.files, headers=non_registrar.headers)
    assert denied.status_code == 403, denied.text
    anonymous = client.post("/api/replay", files=replay_fixture.files)
    assert anonymous.status_code == 401
    rid = start_replay(client, registrar, replay_fixture.files)
    # Reading a replay report is open, like polling a solve job.
    assert client.get(f"/api/replay/{rid}").status_code == 200


def test_an_invalid_or_missing_dataset_is_rejected(client, registrar):
    missing = client.post("/api/replay", headers=registrar.headers)
    assert missing.status_code == 422, missing.text
    invalid = client.post(
        "/api/replay",
        files={"dataset": ("dataset.json", b'{"not": "a dataset"}', "application/json")},
        headers=registrar.headers,
    )
    assert invalid.status_code == 422, invalid.text


def test_reading_an_unknown_replay_is_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/replay/{missing}").status_code == 404


def test_the_checked_in_fixture_dataset_is_the_builder_output():
    """`dataset.json` is what the smoke check uploads: pin it to the builder."""
    assert json.loads(DATASET_PATH.read_text(encoding="utf-8")) == dataset_payload()

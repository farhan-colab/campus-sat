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

import inspect
import json
import time
import uuid

import pytest
from sqlalchemy import select

from campus_sat.api import replay as replay_api
from campus_sat.replay.pipeline import ReplayRun, ReplayRunStatus
from campus_sat.schedule.reexport import parse_meeting_times
from campus_sat.schedule.versions import ScheduleVersion
from tests.fixtures.replay_term import DATASET_PATH, ReplayFixture, dataset_payload

#: The manual edit the replay-with-edit test uploads: it moves CHEM-101-001
#: from its solved slot to FRI 14:00 (a legal slot of the Phase 1 grid).
ONE_MANUAL_EDIT = {"section": "CHEM-101-001", "days": ["FRI"], "start_min": 840}

#: A hand edit that gives CHEM-101-001 to F1 on a slot F1 is free: on a term
#: whose faculty hold a one-hour contact limit, F1 then overloads by an hour.
INTRODUCING_OVERLOAD_EDIT = {
    "section": "CHEM-101-001",
    "faculty_id": "F1",
    "days": ["MON"],
    "start_min": 480,
}

#: The term rows' own name of a dataset that is no longer the synthetic
#: fixture's content: stands in for a real extract in the sign-off tests.
REAL_TERM_NAME = "Fall 2026 real extract (test stand-in)"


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


def content_sha256(payload: dict) -> str:
    """The dataset's content digest: the digest a provenance attestation names."""
    from campus_sat.replay.pipeline import ReplayDataset, dataset_sha256

    return dataset_sha256(ReplayDataset.model_validate(payload))


def provenance_for(payload: dict, *, source: str = "peoplesoft-prod") -> dict:
    """A provenance attestation naming `payload`'s content digest."""
    return {
        "source": source,
        "extracted_at": "2026-12-01T08:00:00+00:00",
        "extracted_by": "term-extract/1.0",
        "content_sha256": content_sha256(payload),
    }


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


def test_signoff_ready_needs_verified_real_data_and_a_manual_baseline(
    client, registrar, replay_fixture
):
    # Fixture data with a baseline: still no go/no-go.
    fixture_with_baseline = poll(
        client, start_replay(client, registrar, replay_fixture.files_with_baseline(480.0))
    )
    assert fixture_with_baseline["signoff_ready"] is False

    # The synthetic fixture payload relabelled "real" against a baseline: the
    # declared string is not a provenance attestation, so it stays synthetic.
    relabelled = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(data_source="real", registrar_minutes=480.0),
        ),
    )
    assert relabelled["declared_data_source"] == "real"
    assert relabelled["data_source"] == "fixture"
    assert relabelled["signoff_ready"] is False
    assert "synthetic fixture" in relabelled["signoff_blocked"]

    # A dataset that is no longer the fixture's content, relabelled "real" but
    # with no extract attestation: the declaration alone still is not real data.
    unattested = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                data_source="real",
                term_name=REAL_TERM_NAME,
                registrar_minutes=480.0,
            ),
        ),
    )
    assert unattested["declared_data_source"] == "real"
    assert unattested["data_source"] == "fixture"
    assert unattested["signoff_ready"] is False
    assert "provenance" in unattested["signoff_blocked"]

    # Real data (a dataset that is no longer the fixture's content, with the
    # extract's attestation) without a baseline: effort stays blocked.
    real_payload = dataset_payload(data_source="real", term_name=REAL_TERM_NAME)
    real_without_baseline = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                data_source="real",
                term_name=REAL_TERM_NAME,
                provenance=provenance_for(real_payload),
            ),
        ),
    )
    assert real_without_baseline["data_source"] == "real"
    assert real_without_baseline["criteria"][3].passed is None
    assert real_without_baseline["signoff_ready"] is False
    assert "manual baseline" in real_without_baseline["signoff_blocked"]

    # Real data plus a manual baseline and every criterion passing: go/no-go.
    real_with_baseline = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                data_source="real",
                term_name=REAL_TERM_NAME,
                registrar_minutes=480.0,
                provenance=provenance_for(real_payload),
            ),
        ),
    )
    assert real_with_baseline["data_source"] == "real"
    assert all(c.passed is True for c in real_with_baseline["criteria"])
    assert real_with_baseline["signoff_ready"] is True
    assert real_with_baseline["signoff_blocked"] is None


def test_a_provenance_stamp_over_the_synthetic_fixture_cannot_sign_off(
    client, registrar, replay_fixture
):
    """Even an attestation naming the fixture's own content digest is refused."""
    fixture_payload = dataset_payload(data_source="real")
    forged = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                data_source="real",
                registrar_minutes=480.0,
                provenance=provenance_for(fixture_payload),
            ),
        ),
    )
    assert forged["declared_data_source"] == "real"
    assert forged["data_source"] == "fixture"
    assert forged["signoff_ready"] is False
    assert "synthetic fixture" in forged["signoff_blocked"]


def test_the_report_and_the_audit_entry_carry_the_label_and_the_provenance(
    client, registrar, replay_fixture, audit_rows
):
    payload = dataset_payload(data_source="real", term_name=REAL_TERM_NAME)
    provenance = provenance_for(payload)
    report = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                data_source="real",
                term_name=REAL_TERM_NAME,
                registrar_minutes=480.0,
                provenance=provenance,
            ),
        ),
    )
    assert report["label"] == dataset_payload()["label"]
    assert report["dataset_sha256"] == provenance["content_sha256"]
    assert report["provenance"]["source"] == provenance["source"]
    assert report["provenance"]["content_sha256"] == provenance["content_sha256"]
    entry = audit_rows.last("REPLAY_RUN")
    assert entry.after["label"] == report["label"]
    assert entry.after["dataset_sha256"] == provenance["content_sha256"]
    assert entry.after["declared_data_source"] == "real"
    assert entry.after["provenance"]["source"] == provenance["source"]
    assert entry.after["signoff_ready"] is True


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
    from campus_sat.replay.pipeline import SYNTHETIC_FIXTURE_SHA256

    # The synthetic-content digest the replay refuses to sign off is pinned to
    # the fixture builder: a fixture change cannot silently stop matching it.
    assert content_sha256(dataset_payload()) == SYNTHETIC_FIXTURE_SHA256


def test_the_replay_handler_is_synchronous_not_an_async_endpoint(client):
    """The chain must run off the event loop so polls are answered while it runs."""
    route = next(
        route for route in replay_api.router.routes if route.endpoint is replay_api.start_replay
    )
    assert route.methods == {"POST"}
    assert not inspect.iscoroutinefunction(route.endpoint)
    assert not inspect.iscoroutinefunction(replay_api.start_replay)


def test_a_running_replay_reads_back_as_running(client, session_factory):
    """`GET /api/replay/{id}` on an unfinished run is a 409 RUNNING, not a hang."""
    run = ReplayRun(
        id=uuid.uuid4(),
        term_id="T1",
        data_source="fixture",
        status=ReplayRunStatus.RUNNING.value,
        created_by="registrar",
    )
    with session_factory() as session:
        session.add(run)
        session.commit()
        run_id = str(run.id)
    response = client.get(f"/api/replay/{run_id}")
    assert response.status_code == 409, response.text
    assert "RUNNING" in response.json()["detail"]


def test_a_hand_edit_that_introduces_an_overload_is_disclosed_not_silent(
    client, registrar, replay_fixture
):
    """The approved (hand-edited) schedule is what the criterion measures."""
    report = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(
                manual_edits=[INTRODUCING_OVERLOAD_EDIT], contact_hour_limit=1
            ),
        ),
    )
    criterion = {c.name: c for c in report["criteria"]}["no_silent_overloads"]
    assert criterion.passed is True
    assert "overload" in criterion.evidence
    assert "F1" in criterion.evidence and "+1h" in criterion.evidence


def _shortening_edits(version: ScheduleVersion) -> list[dict]:
    """One edit per section: shorten its meeting to a minute, same day and start."""
    edits: list[dict] = []
    for key, write in version.assignment.sections.items():
        times = parse_meeting_times(list(write.meeting_times))
        assert times is not None
        _, start_min, _ = times
        edits.append(
            {"section": f"{key.course_id}-{key.section}", "end_min": start_min + 1}
        )
    return edits


def test_a_hand_edit_that_removes_the_solvers_overload_passes_no_silent_overloads(
    client, registrar, replay_fixture, session_factory
):
    """A tiny edit that removes the solver's overload has no silent overload."""
    overloaded_term = {"contact_hour_limit": 1, "faculty_ids": ("F1", "F2")}
    solver_report = poll(
        client, start_replay(client, registrar, replay_fixture.files_for(**overloaded_term))
    )
    assert {c.name: c for c in solver_report["criteria"]}["no_silent_overloads"].passed is True
    assert solver_report["quality_by_profile"]["least-disruption"]["overloads"]
    with session_factory() as session:
        chosen = session.scalar(
            select(ScheduleVersion).order_by(ScheduleVersion.version.desc()).limit(1)
        )
        assert chosen is not None
        edits = _shortening_edits(chosen)
    assert edits

    report = poll(
        client,
        start_replay(
            client,
            registrar,
            replay_fixture.files_for(manual_edits=edits, **overloaded_term),
        ),
    )
    criterion = {c.name: c for c in report["criteria"]}["no_silent_overloads"]
    assert criterion.passed is True
    assert "no contact-hour overload" in criterion.evidence
    assert "silent" not in criterion.evidence.lower()


def test_the_pipeline_warms_the_solver_up_before_measuring(
    client, registrar, replay_fixture, monkeypatch
):
    """The first CP-SAT call must be a throwaway warm-up, not the first measurement."""
    from campus_sat.replay import pipeline as replay_pipeline

    calls: list[int] = []
    real_solve = replay_pipeline.solve

    def spy(inp, config=None, *, measurement=False):
        calls.append(len(inp.sections))
        return real_solve(inp, config, measurement=measurement)

    monkeypatch.setattr(replay_pipeline, "solve", spy)
    report = poll(client, start_replay(client, registrar, replay_fixture.files))
    # One throwaway warm-up run before every measured run.
    assert len(calls) == len(report["time_to_optimal"]) + 1
    assert calls[0] == calls[1]  # the warm-up solves the provisional input too
    assert report["warmup_seconds"] > 0


# --- the report's contract: criteria order, gap severity, failed runs ---------------


def test_the_report_lists_the_canonical_criteria_names_in_order(client, registrar, replay_fixture):
    from campus_sat.replay.report import CRITERIA_NAMES

    report = poll(client, start_replay(client, registrar, replay_fixture.files))
    assert tuple(criterion.name for criterion in report["criteria"]) == CRITERIA_NAMES


def test_gap_severity_counts_only_unresolved_override_exceptions():
    """A resolved override pair is a checked, clear pair: it is not a medium gap."""
    from campus_sat.replay.report import (
        GAP_SEVERITY_LOW,
        GAP_SEVERITY_MEDIUM,
        gap_severity,
    )

    resolved = {
        "hard_feasible": True,
        "overloads": [],
        "unmet": [],
        "exceptions": [{"student_id": "S77", "sections": ["A", "B"], "resolved": True}],
    }
    unresolved = {
        **resolved,
        "exceptions": [{"student_id": "S77", "sections": ["A", "B"], "resolved": False}],
    }
    overloaded = {**resolved, "overloads": [{"faculty_id": "F1", "excess_hours": 1.0}]}

    assert gap_severity(resolved) == GAP_SEVERITY_LOW
    assert gap_severity(unresolved) == GAP_SEVERITY_MEDIUM
    assert gap_severity(overloaded) == GAP_SEVERITY_MEDIUM


def test_a_failed_replay_is_audited_and_the_open_read_does_not_leak_it(
    client, registrar, replay_fixture, audit_rows, monkeypatch
):
    """A failed replay is audited (`REPLAY_FAILED`); the open read shows no internals."""
    secret = "internal secret detail 4711"

    def explode(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(replay_api, "run_replay", explode)
    resp = client.post("/api/replay", files=replay_fixture.files, headers=registrar.headers)
    assert resp.status_code == 500, resp.text
    assert secret in resp.json()["detail"]  # the Registrar who ran it sees the failure

    entry = audit_rows.last("REPLAY_FAILED")
    assert entry.entity == "replay_run"
    assert entry.actor_id == registrar.actor_id
    assert entry.after["status"] == ReplayRunStatus.FAILED.value
    assert entry.after["error"] == f"RuntimeError: {secret}"

    read = client.get(f"/api/replay/{entry.entity_id}")
    assert read.status_code == 409, read.text
    detail = read.json()["detail"]
    assert "FAILED" in detail
    assert secret not in detail  # the open read discloses no internal detail
    assert "RuntimeError" not in detail
    assert entry.entity_id in detail


def test_a_vanished_replay_run_is_an_explicit_error_not_an_assertion(
    client, registrar, replay_fixture, monkeypatch
):
    """The handler reports a disappeared run explicitly (an `assert` is stripped by -O)."""
    from sqlalchemy import delete

    from campus_sat.replay.report import ReplayReport

    def disappear(session, ib, dataset, baseline, actor, **kwargs):
        session.execute(delete(ReplayRun))
        session.expunge_all()
        session.commit()
        return ReplayReport(
            term_id=dataset.term_id,
            data_source="fixture",
            criteria=[],
            time_to_optimal=[],
            quality_by_profile={},
        )

    monkeypatch.setattr(replay_api, "run_replay", disappear)
    resp = client.post("/api/replay", files=replay_fixture.files, headers=registrar.headers)
    assert resp.status_code == 500, resp.text
    assert "disappeared" in resp.json()["detail"]


def test_the_budget_recommendation_records_the_run_that_drove_each_scale(
    client, registrar, replay_fixture
):
    report = poll(client, start_replay(client, registrar, replay_fixture.files))
    rates = {
        measurement.job: measurement.runtime_seconds / measurement.sections
        for measurement in report["time_to_optimal"]
    }
    worst = max(rates.values())
    drivers = report["budget_driver"]
    assert set(drivers) == set(report["budget_recommendation"]) == {"small", "medium", "large"}
    for job in drivers.values():
        assert rates[job] == worst


def test_the_replay_and_the_options_comparison_share_profile_and_section_conventions(
    client, registrar, replay_fixture, monkeypatch
):
    from campus_sat.projection.engine import projected_sections
    from campus_sat.replay import pipeline as replay_pipeline
    from campus_sat.schedule import options as schedule_options
    from campus_sat.schedule import provisional as schedule_provisional
    from campus_sat.solver.job_runner import (
        DEFAULT_ENROLLMENT,
        projected_section_capacity,
        section_ids,
    )
    from campus_sat.solver.models import SolveInput, TermGrid

    assert section_ids("CHEM-101", 3) == ["CHEM-101-01", "CHEM-101-02", "CHEM-101-03"]
    assert projected_section_capacity(None, "CHEM-101") == DEFAULT_ENROLLMENT
    assert projected_section_capacity(
        {"assumptions": {"section_capacity": {"CHEM-101": {"value": 6}}}}, "CHEM-101"
    ) == 6
    # The placement -> assignment conversion lives in one shared module: the
    # replay and the solve-job proposal route both use it, and it reads the same
    # section-id and projection conventions the solve job does.
    assert schedule_provisional.section_ids is section_ids
    assert schedule_provisional.projected_sections is projected_sections
    assert (
        replay_pipeline.assignment_from_placements
        is schedule_provisional.assignment_from_placements
    )
    assert (
        replay_pipeline.UnplacedSolveSection is schedule_provisional.UnplacedSolveSection
    )

    profile = schedule_options.get_weight_profile("faculty-friendly")
    sample = SolveInput(term=TermGrid(days=["MON"], slots_per_day_minutes=[(480, 600)]))
    applied = schedule_options.apply_profile(profile, sample)
    assert applied.weights == schedule_options.objective_weights(profile)
    assert applied.allow_overload == schedule_options.allows_overload(profile)

    seen: list[str] = []
    real_apply = schedule_options.apply_profile

    def spy(profile, solve_input):
        seen.append(profile.id)
        return real_apply(profile, solve_input)

    monkeypatch.setattr(schedule_options, "apply_profile", spy)
    monkeypatch.setattr(replay_pipeline, "apply_profile", spy)
    report = poll(client, start_replay(client, registrar, replay_fixture.files))
    # The options comparison applies each profile once; the replay measures the
    # same profile input once more through the same helper.
    assert seen.count("least-disruption") == 2
    assert seen.count("faculty-friendly") == 2
    assert set(report["quality_by_profile"]) == {"least-disruption", "faculty-friendly"}

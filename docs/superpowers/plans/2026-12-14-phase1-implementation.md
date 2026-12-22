# Phase 1 Smart Class Scheduling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Phase 1 campus-sat platform end-to-end: PeopleSoft snapshot ingestion, tiered section projection, CP-SAT timetable solving as async jobs, Registrar-governed approval/export, and a validated acceptance replay pipeline.

**Architecture:** Modular monolith (Option A): FastAPI backend + PostgreSQL, with the CP-SAT solver as a separate worker process communicating through a solve-job table. The PeopleSoft Integration Broker is accessed through an `IBAdapter` port with `FakeIB` (tests/dev) and `PeopleSoftIB` (real REST) implementations. Frontend is React + TypeScript consuming the workflow API. Everything is per-institute configuration; no institute-specific logic in code.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, Pydantic v2, PostgreSQL 16, OR-Tools CP-SAT, pytest + Hypothesis, React 18 + TypeScript + Vite, shadcn/ui (Radix primitives + Tailwind CSS) for frontend components, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-smart-class-scheduling-design.md` (with `docs/PRD-Phase1-Smart-Class-Scheduling.md` as the decision source; GitHub Spec #1 and tickets #2–#11).

## Global Constraints

- Python 3.12; Node 20+; PostgreSQL 19 (installed locally; plan was written against 16, no feature difference for our usage); OR-Tools CP-SAT (`ortools>=9.10`).
- **No LLM anywhere in Phase 1.** Projection and impact numbers come from rules and the solver only.
- **Hard constraints are guaranteed** on any schedule the system presents as valid. Infeasibility → diagnostics, never a broken schedule.
- **Nothing is written to PeopleSoft without a recorded Registrar approval.** Every change is a versioned proposal; the audit ledger is append-only.
- **All institute variance is configuration**, never code: calendars, caps, constraint hard/soft + weights, demand tiers, room partitions, weight profiles, drift rules.
- `FakeIB` is the default adapter; `PeopleSoftIB` is wired behind the same port before integration testing.
- Projection is **per-course, not load-aware**.
- Sections are identified by `(Term, Course, Section)`; a section holding enrollments is **never auto-deleted** (`pending-removal` requires Registrar decision).
- Tests live at two seams only: the term-workflow API (primary) and the solver harness (supporting). No unit tests of internals.

## Review Focus

Input classes and failure modes the spec implies but no ticket test names directly; each is pinned by a test in the task noted:

1. **A student counted as demand for several courses in one term** (per-course projection) — expected, but must never be "fixed" silently into load-awareness. Test in Task 3.
2. **A section that had enrollments disappearing at final export** — must surface as `pending-removal`, never auto-delete. Test in Task 6.
3. **CP-SAT returning INFEASIBLE with no explanation** — the Registrar must get which constraints conflict and which courses are affected. Test in Task 4.
4. **Retrying an export after partial failure** duplicating sections in PeopleSoft. Test in Task 6.
5. **PeopleSoft data diverging from the snapshot** between approval and export. Test in Task 6.
6. **Instructor contact-hour overload applied silently.** Test in Task 4.
7. **Registrar hand-editing the final schedule** with no impact preview or audit. Test in Task 8.

---

## File Structure

```
campus-sat/
├── backend/
│   ├── pyproject.toml
│   ├── alembic.ini              # migrations
│   ├── alembic/
│   └── src/campus_sat/
│       ├── main.py              # FastAPI app factory
│       ├── db/                  # session, models (SQLAlchemy), migration helpers
│       ├── ib/                  # contracts.py (DTOs), adapter.py (port), fake_ib.py, peoplesoft_ib.py
│       ├── snapshots/           # service.py, models
│       ├── setup/               # service.py, validation.py
│       ├── projection/          # engine.py, tiers.py
│       ├── solver/              # kernel.py (pure CP-SAT), job_runner.py, models.py
│       ├── schedule/            # versions.py, impact.py, exception_editor.py
│       ├── export/              # service.py (idempotent batches), reconciliation.py
│       ├── config/              # constraint_config.py, weight_profiles.py
│       ├── audit/               # ledger.py
│       ├── rbac/                # capabilities.py
│       └── api/                 # routers per domain, deps.py
│   └── tests/
│       ├── workflow/            # seam 1: FastAPI TestClient + FakeIB
│       ├── solver/              # seam 2: property tests on kernel
│       └── fixtures/            # term fixtures, fake IB payloads
├── frontend/
│   ├── package.json
│   └── src/
│       ├── App.tsx
│       ├── api/                 # typed client for workflow API
│       └── screens/             # setup, snapshots, projection, solve, options, approval, audit
└── docs/
```

Rationale: one directory per bounded responsibility; the IB port isolates all PeopleSoft coupling; tests mirror the two seam budgets.

---

### Task 1: Walking skeleton — snapshot ingestion + shell (Ticket 01 / issue #2)

**Files:**
- Create: `backend/pyproject.toml`, `backend/src/campus_sat/main.py`, `backend/src/campus_sat/db/session.py`, `backend/src/campus_sat/db/models.py`
- Create: `backend/src/campus_sat/ib/contracts.py`, `backend/src/campus_sat/ib/adapter.py`, `backend/src/campus_sat/ib/fake_ib.py`
- Create: `backend/src/campus_sat/snapshots/service.py`, `backend/src/campus_sat/audit/ledger.py`, `backend/src/campus_sat/rbac/capabilities.py`, `backend/src/campus_sat/api/snapshots.py`, `backend/src/campus_sat/api/deps.py`
- Create: `backend/tests/workflow/test_snapshot_flow.py`, `backend/tests/fixtures/term_fixture.py`
- Create: `frontend/package.json`, `frontend/src/App.tsx`, `frontend/src/api/client.ts`, `frontend/src/screens/Snapshots.tsx`

**Interfaces:**
- Produces: `IBAdapter` protocol (`fetch_term(term_id: str) -> TermDTO`; `fetch_students(term_id) -> list[StudentDTO]`; `fetch_programs(term_id) -> list[ProgramDTO]`; `fetch_course_offerings(term_id) -> list[CourseOfferingDTO]`; `fetch_rooms(term_id) -> list[RoomDTO]`; `fetch_enrollments(term_id) -> list[EnrollmentDTO]`; `fetch_faculty(term_id) -> list[FacultyDTO]`; `fetch_requirement_progress(term_id) -> list[RequirementProgressDTO]`; `read_sections(term_id, keys: list[SectionKey]) -> dict[SectionKey, SectionRecordDTO]`; `write_sections(term_id, writes: list[SectionWriteDTO]) -> list[SectionWriteResultDTO]`)
- Produces: `FakeIB(seed: TermFixture)` implementing `IBAdapter`
- Produces: `create_snapshot(session, ib: IBAdapter, term_id: str, actor: Actor) -> Snapshot`; `get_snapshot(session, snapshot_id: UUID) -> Snapshot`
- Produces: `append_audit(session, actor: Actor, action: str, entity: str, entity_id: str, before: dict | None, after: dict | None) -> None`
- Produces: `Capability` enum (`SETUP_EDIT`, `SNAPSHOT_TRIGGER`, `PROJECTION_OVERRIDE`, `SOLVE_RUN`, `SCHEDULE_APPROVE`, `EXPORT_RUN`, `AUDIT_VIEW`) + `require_capability(actor: Actor, cap: Capability) -> None`
- API: `POST /api/terms/{term_id}/snapshots` → `{snapshot_id, term_id, pulled_at, pulled_by, contents, source_gaps}`; `GET /api/snapshots/{snapshot_id}`.

- [ ] **Step 1: Scaffold backend and frontend**

Create `backend/pyproject.toml` (deps: `fastapi`, `uvicorn`, `sqlalchemy>=2.0`, `alembic`, `pydantic>=2`, `psycopg[binary]`, `ortools`; dev: `pytest`, `httpx`, `hypothesis`), `frontend/package.json` (React 18, TS, Vite, Vitest), and `src/campus_sat/main.py` exposing `create_app() -> FastAPI`. Use SQLite-in-memory for tests via `DATABASE_URL` env override; Postgres in dev/prod.

- [ ] **Step 2: Write the failing workflow test**

```python
# backend/tests/workflow/test_snapshot_flow.py
def test_registrar_can_create_and_read_snapshot(client, registrar, term_fixture):
    resp = client.post(f"/api/terms/{term_fixture.term_id}/snapshots", headers=registrar.headers)
    assert resp.status_code == 201
    body = resp.json()
    assert body["term_id"] == term_fixture.term_id
    assert body["contents"]["students"] == len(term_fixture.students)
    assert body["source_gaps"] == ["faculty_preferences", "study_plans", "cgpa_unit_caps"]

    read = client.get(f"/api/snapshots/{body['snapshot_id']}", headers=registrar.headers)
    assert read.status_code == 200
    assert read.json() == body

def test_snapshot_is_immutable(client, registrar, term_fixture):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    term_fixture.students.append(make_student())
    again = client.get(f"/api/snapshots/{sid}", headers=registrar.headers).json()
    assert again["contents"]["students"] == len(term_fixture.students) - 1

def test_snapshot_requires_capability(client, non_registrar):
    assert client.post("/api/terms/T1/snapshots", headers=non_registrar.headers).status_code == 403

def test_snapshot_pull_is_audited(client, registrar, term_fixture, audit_rows):
    sid = create_snapshot_via_api(client, registrar, term_fixture.term_id)
    assert audit_rows.last("SNAPSHOT_CREATED").entity_id == sid
```

- [ ] **Step 3: Run the tests and confirm they fail**

Run: `cd backend; pytest tests/workflow/test_snapshot_flow.py -v`
Expected: FAIL with `404` / `ImportError: cannot import name 'FakeIB'`.

- [ ] **Step 4: Implement `IBAdapter` port, `FakeIB`, snapshot service, audit ledger, RBAC guard, router**

`FakeIB` reads from an in-memory `TermFixture`. `create_snapshot` calls each fetch once, stores the raw payloads as JSON plus normalised rows, computes `source_gaps` from which datasets the fixture marks as "app-maintained", writes an audit row `SNAPSHOT_CREATED`, and returns an immutable Snapshot (no update path exists on the model). The router enforces `require_capability(actor, SNAPSHOT_TRIGGER)`.

- [ ] **Step 5: Implement the frontend shell**

`Snapshots.tsx` lists snapshots from `GET /api/snapshots` (add a list route) and a "Prepare term" button calling the trigger; `client.ts` holds typed fetch helpers. Smoke-check the UI manually against the running API (`npm run dev`) — per the seam rules no UI unit tests are added; the workflow behaviour behind it is already covered by the backend seam-1 tests.

- [ ] **Step 6: Run all tests and commit**

Run: `cd backend; pytest -q`
Expected: PASS. (Frontend: manual smoke check against the running API.)

```bash
git add backend frontend
git commit -m "feat: walking skeleton with snapshot ingestion, audit ledger and RBAC"
```

---

### Task 2: One-time setup master data (Ticket 02 / issue #3)

**Files:**
- Create: `backend/src/campus_sat/setup/service.py`, `backend/src/campus_sat/setup/validation.py`, `backend/src/campus_sat/api/setup.py`
- Test: `backend/tests/workflow/test_setup_flow.py`

**Interfaces:**
- Consumes: `append_audit`, `Capability.SETUP_EDIT`, `IBAdapter` (for pre-filling).
- Produces: `SetupDraft` (partitions: `building_campuses: dict[str, set[str]]`, `building_programs: dict[str, set[str]]`, `room_course_types: dict[str, set[str]]`; `study_plans: dict[program_id, dict[level, list[course_id]]]`; `faculty: list[FacultySetup]`), `validate_setup(draft: SetupDraft, snapshot: Snapshot) -> list[ValidationError]`, `publish_setup(session, draft, actor) -> SetupVersion`, `get_setup_version(session, id) -> SetupVersion`.
- API: `GET/PUT /api/setup/draft`; `POST /api/setup/publish` → `{setup_version_id, published_at, published_by}`; `POST /api/setup/import` (multipart CSV) → `{loaded: int, rejected: list[{row, reason}]}`.

- [ ] **Step 1: Write the failing workflow tests**

```python
def test_invalid_setup_is_rejected_before_saving(client, registrar):
    bad = {"partitions": {"room_course_types": {"CHEM-LAB-1": ["CS"]}},  # chemistry lab for CS
           "faculty": [{"id": "F1", "courses": [], "contact_hour_limit": 12}]}
    resp = client.put("/api/setup/draft", json=bad, headers=registrar.headers)
    assert resp.status_code == 422
    reasons = " ".join(e["reason"] for e in resp.json()["errors"])
    assert "chemistry" in reasons and "no course" in reasons

def test_publish_creates_immutable_version(client, registrar, valid_setup):
    v1 = publish(client, registrar, valid_setup)
    v2 = publish(client, registrar, valid_setup | {"partitions": {"building_campuses": {"B01": ["C01","C02"]}}})
    assert v1 != v2
    assert get_version(client, v1) == original_body

def test_csv_import_validates_rows(client, registrar, tmp_csv):
    resp = client.post("/api/setup/import", files={"csv": tmp_csv("room,course_type\nB01-R1,CS\n,PHY\n")}, headers=registrar.headers)
    assert resp.json()["loaded"] == 1
    assert resp.json()["rejected"][0]["reason"]
```

- [ ] **Step 2: Run to confirm failure**

Run: `pytest tests/workflow/test_setup_flow.py -v` → FAIL (`404`).

- [ ] **Step 3: Implement validation + service + router**

`validate_setup` checks: capacity ≥ 0, every faculty has ≥ 1 qualified course, no orphan rooms/buildings, all study-plan levels covered, referenced programs/courses exist in the snapshot, and lab-type rules (chemistry-lab → chemistry courses only) are not contradicted. CSV import parses rows, runs each through the same validator, loads valid rows and returns rejected rows with reasons. Publish snapshots the draft into an immutable `SetupVersion` and audits it.

- [ ] **Step 4: Run tests, then commit**

Run: `pytest tests/workflow/test_setup_flow.py -v` → PASS.
```bash
git add backend/src/campus_sat/setup backend/src/campus_sat/api/setup.py backend/tests/workflow/test_setup_flow.py
git commit -m "feat: validated one-time setup master data with immutable versions"
```

---

### Task 3: Tiered section projection (Ticket 03 / issue #4)

**Files:**
- Create: `backend/src/campus_sat/projection/engine.py`, `backend/src/campus_sat/projection/tiers.py`, `backend/src/campus_sat/api/projection.py`
- Test: `backend/tests/workflow/test_projection_flow.py`

**Interfaces:**
- Consumes: `Snapshot`, `SetupVersion`.
- Produces: `EligibilityGate` decisions via `is_eligible(student: StudentDTO, course: CourseOfferingDTO, progress: RequirementProgressDTO, setup: SetupVersion) -> bool`; `demand_tier(student, course, progress, setup) -> Tier | None` with `Tier` enum ordered `FAILED_REPEAT > GRADUATING_BLOCKED > ON_PLAN > CATCH_UP`; `project(snapshot, setup, instructor_capacity: dict[course_id, int], section_capacity: dict[course_id, int]) -> ProjectionResult` where `ProjectionResult.courses[course_id] = ProjectedCourse(sections: int, students_by_tier: dict[Tier, int], instructor_cap_applied: bool, unmet_by_tier: dict[Tier, int], assumptions_id: str)`; `override_projection(session, projection_id, course_id, sections: int, reason: str, actor) -> ProjectionVersion`.
- API: `POST /api/terms/{term_id}/projections` → `{projection_version_id, courses: [...]}`; `POST /api/projections/{id}/overrides` → `{projection_version_id_new}`; `GET /api/projections/{id}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_ineligible_students_contribute_zero_demand(client, registrar, snapshot, setup):
    # freshman vs 300-level course; student missing prereq; student over CGPA-capped unit cap
    result = run_projection(client, registrar, snapshot, setup)
    chem301 = result.course("CHEM-301")
    assert chem301.students_by_tier == {} or sum(chem301.students_by_tier.values()) == 0

def test_tier_ordering_under_scarcity(client, registrar, snapshot, setup):
    result = run_projection(client, registrar, snapshot, setup, instructor_capacity={"CHEM-101": 1}, section_capacity={"CHEM-101": 30})
    c = result.course("CHEM-101")
    assert c.sections == 1
    assert c.unmet_by_tier[Tier.FAILED_REPEAT] == 0      # repeats served first
    assert c.unmet_by_tier[Tier.ON_PLAN] > 0

def test_instructor_cap_is_ceiling(client, registrar, snapshot, setup):
    c = run_projection(..., instructor_capacity={"CHEM-101": 2}, section_capacity={"CHEM-101": 10}).course("CHEM-101")
    assert c.sections == 2 and c.instructor_cap_applied
    assert sum(c.unmet_by_tier.values()) > 0

def test_student_may_count_for_multiple_courses(client, registrar, snapshot, setup):
    # per-course, not load-aware: one student eligible for 2 courses adds demand to both
    r = run_projection(client, registrar, snapshot, setup)
    assert r.course("MATH-101").students_total >= 1 and r.course("PHY-101").students_total >= 1  # same student

def test_override_is_versioned_and_audited(client, registrar, snapshot, setup, audit_rows):
    pid = run_projection(client, registrar, snapshot, setup).projection_version_id
    new = client.post(f"/api/projections/{pid}/overrides", json={"course_id": "CHEM-101", "sections": 3, "reason": "new lab cohort"}, headers=registrar.headers).json()
    assert new["projection_version_id_new"] != pid
    assert client.get(f"/api/projections/{pid}").json()["courses"]["CHEM-101"]["sections"] != 3
    assert audit_rows.last("PROJECTION_OVERRIDDEN").entity_id == pid
```

- [ ] **Step 2: Run to confirm failure** → `pytest tests/workflow/test_projection_flow.py -v` FAIL.

- [ ] **Step 3: Implement gates, tiers, and section math**

Eligibility order per spec §7.1. Tiers per §7.2 (failed repeats first, then graduating-blocked, then on-plan by level/semester map, then catch-up). Section math: `min(ceil(tier_weighted_demand / section_capacity), instructor_capacity)`, unmet per tier after the cap. Record which gates rejected each student in the assumptions payload. Overrides create a new `ProjectionVersion` referencing the previous.

- [ ] **Step 4: Run tests, then commit**

Run: `pytest tests/workflow/test_projection_flow.py -v` → PASS.
```bash
git add backend/src/campus_sat/projection backend/src/campus_sat/api/projection.py backend/tests/workflow/test_projection_flow.py
git commit -m "feat: tiered per-course section projection with audited overrides"
```

---

### Task 4: Solver kernel harness (Ticket 04, part A / issue #5)

**Files:**
- Create: `backend/src/campus_sat/solver/kernel.py`, `backend/src/campus_sat/solver/models.py`
- Test: `backend/tests/solver/test_kernel_properties.py`

**Interfaces:**
- Consumes: nothing but the input model.
- Produces: `SolveInput(term: TermGrid, sections: list[SectionRequirement], rooms: list[Room], faculty: list[Faculty], links: list[ComponentLink], overrides: list[OverrideEnrollment])`; `SolveOutput(status: Literal["FEASIBLE","INFEASIBLE","CANCELLED"], assignment: dict[SectionId, Placement] | None, metrics: SolveMetrics, diagnostic: Diagnostic | None)` with `Placement(room_id, faculty_id, days, start_min, end_min)`, `SolveMetrics(hard_violations: int, soft_penalty: float, overloads: list[Overload], drift: DriftSummary | None, unmet: list[Unmet], runtime_seconds: float, proven_optimal: bool | None)`, `Overload(faculty_id, excess_hours)`, `DriftKind` enum (`ROOM_CHANGE`, `FACULTY_CHANGE`, `TIME_SHIFT`, `DAY_CHANGE`) — defined here, extended with drift in Task 7 — and `Diagnostic(conflicting_constraints: list[str], affected_courses: list[str], minimum_relaxations: list[str])`; `solve(inp: SolveInput, *, measurement: bool = False) -> SolveOutput`; `TermGrid(days, slots_per_day_minutes, holidays)`.

- [ ] **Step 1: Write the failing property tests**

```python
@given(random_instance())
def test_emitted_schedule_never_violates_hard_constraints(instance):
    out = solve(instance)
    if out.status == "FEASIBLE":
        assert out.metrics.hard_violations == 0
        for section, place in out.assignment.items():
            assert instance.room(place.room_id).allows(section)
            assert place.faculty_id in instance.qualified_for(section)

@given(random_instance())
def test_overloads_only_when_infeasible_without_them(instance):
    out = solve(instance)
    if out.metrics.overloads:
        relaxed = solve(instance.with_contact_limits_disabled())
        assert relaxed.status == "INFEASIBLE"          # no feasible alternative existed
        assert all(o.excess_hours > 0 for o in out.metrics.overloads)

def test_infeasible_instance_yields_diagnostic_not_schedule():
    out = solve(impossible_instance())                  # two courses, one room, forced overlapping patterns
    assert out.status == "INFEASIBLE"
    assert out.assignment is None
    assert out.diagnostic.affected_courses
    assert out.diagnostic.conflicting_constraints

def test_measurement_run_records_time_to_optimal():
    out = solve(small_instance(), measurement=True)
    assert out.metrics.runtime_seconds > 0
    assert out.metrics.proven_optimal is True
```

- [ ] **Step 2: Run to confirm failure** → `pytest tests/solver -v` FAIL (`ImportError`).

- [ ] **Step 3: Implement the CP-SAT model**

Variables: `x[section, room, faculty, day_slot]`. Hard: room eligibility/capacity, faculty no-overlap, faculty unavailability, section exactly one placement, linked components share a cohort slot, term grid. Soft: objective sums weighted penalties (faculty preference, spread, drift, contact-hours over limit with weight ∝ excess). Infeasible → run a minimal-relaxation pass (drop soft groups/add slack to identify conflicting constraints) to fill `Diagnostic`. `measurement=True` sets `num_workers=1`, fixed seed, no time limit, and records runtime/proven optimality.

- [ ] **Step 4: Run tests, then commit**

Run: `pytest tests/solver -v` → PASS.
```bash
git add backend/src/campus_sat/solver/kernel.py backend/src/campus_sat/solver/models.py backend/tests/solver
git commit -m "feat: CP-SAT kernel with hard-constraint guarantees, overload flagging and diagnostics"
```

---

### Task 5: Async solve job runner (Ticket 04, part B / issue #5)

**Files:**
- Create: `backend/src/campus_sat/solver/job_runner.py`, `backend/src/campus_sat/solver/job_models.py`, `backend/src/campus_sat/api/solve_jobs.py`
- Test: `backend/tests/workflow/test_solve_jobs.py`

**Interfaces:**
- Consumes: `solve()` from Task 4; `Snapshot`, `SetupVersion`, `ProjectionVersion`.
- Produces: `SolveJob` states `QUEUED > RUNNING > FEASIBLE | INFEASIBLE | CANCELLED | FAILED`; `submit_solve(session, request: SolveRequest, actor) -> SolveJob`; `run_next_job(session) -> None` (worker loop); `poll_job(session, job_id) -> SolveJobView`; `cancel_job(session, job_id, actor) -> None`. `SolveJob` stores pinned `{snapshot_id, setup_version_id, projection_version_id, constraint_config_version_id, weight_profile_id}`, `runtime_seconds`, `metrics`.
- API: `POST /api/solves` → `{job_id}`; `GET /api/solves/{job_id}` → `{status, best_so_far?, metrics?, diagnostic?}`; `POST /api/solves/{job_id}/cancel`.

- [ ] **Step 1: Write the failing tests**

```python
def test_submit_returns_job_id_and_lifecycle(client, registrar, snapshot, setup, projection):
    job_id = client.post("/api/solves", json={"projection_version_id": projection.id, "weight_profile_id": "balanced"}, headers=registrar.headers).json()["job_id"]
    assert client.get(f"/api/solves/{job_id}").json()["status"] == "QUEUED"
    run_worker_once()
    view = client.get(f"/api/solves/{job_id}").json()
    assert view["status"] in {"FEASIBLE", "INFEASIBLE"}
    assert view["pinned"]["projection_version_id"] == projection.id

def test_cancel_then_resubmit_keeps_snapshot(client, registrar, snapshot, projection):
    job_id = submit(...)
    client.post(f"/api/solves/{job_id}/cancel", headers=registrar.headers)
    assert client.get(f"/api/solves/{job_id}").json()["status"] == "CANCELLED"
    again = submit(...)
    assert client.get(f"/api/solves/{again}").json()["pinned"]["snapshot_id"] == snapshot.id

def test_infeasible_job_exposes_diagnostic(client, registrar, impossible_snapshot, ...):
    view = run_and_poll(...)
    assert view["status"] == "INFEASIBLE"
    assert view["diagnostic"]["affected_courses"]
```

- [ ] **Step 2: Run to confirm failure** → FAIL (`404`).

- [ ] **Step 3: Implement the runner and routes**

`submit_solve` writes a `QUEUED` row with pinned versions and audits it. `run_next_job` claims the oldest `QUEUED` row (optimistic lock → `RUNNING`), builds `SolveInput` from the pinned snapshot/setup/projection/config, calls `solve()`, stores the output and final state. Cancellation flips a flag the runner checks between solver best-so-far updates. No solve ever blocks an HTTP request.

- [ ] **Step 4: Run tests, then commit**

```bash
pytest tests/workflow/test_solve_jobs.py -v    # PASS
git add backend/src/campus_sat/solver backend/src/campus_sat/api/solve_jobs.py backend/tests/workflow/test_solve_jobs.py
git commit -m "feat: async solve jobs with pinned inputs, polling and cancellation"
```

---

### Task 6: Provisional approval + PeopleSoft export (Ticket 05 / issue #6)

**Files:**
- Create: `backend/src/campus_sat/export/service.py`, `backend/src/campus_sat/export/reconciliation.py`, `backend/src/campus_sat/schedule/versions.py`, `backend/src/campus_sat/api/approvals.py`, `backend/src/campus_sat/api/exports.py`
- Modify: `backend/src/campus_sat/ib/fake_ib.py` (divergence and failure injection)
- Test: `backend/tests/workflow/test_provisional_export.py`

**Interfaces:**
- Consumes: `SolveJob` output, `IBAdapter.read_sections/write_sections`.
- Produces: `create_proposal(session, base: ScheduleVersion | None, proposed: ScheduleAssignment, impact: ImpactReport, requested_by: Actor) -> ScheduleProposal`; `approve(session, proposal_id, actor) -> ScheduleVersion`; `export_schedule(session, ib, schedule_version_id, actor) -> ExportBatch`; `ExportBatch.outcomes: dict[SectionKey, Outcome]` with `Outcome` in `APPLIED | ALREADY_APPLIED | FAILED | DIVERGED_SKIPPED | PENDING_REMOVAL`; `section_key(term, course, section) -> SectionKey`.
- API: `POST /api/proposals/{id}/approve`; `POST /api/schedule-versions/{id}/exports` → `{export_batch_id, outcomes}`; `GET /api/exports/{id}`.

- [ ] **Step 1: Write the failing tests**

```python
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

def test_section_with_enrollments_is_never_auto_deleted(client, registrar, approved_version, fake_ib):
    fake_ib.sections_with_enrollments = {section_key("T1","MATH-101","003")}
    batch = export(client, registrar, approved_version_without_math003)
    assert batch["outcomes"][section_key("T1","MATH-101","003")] == "PENDING_REMOVAL"

def test_export_chain_is_auditable(client, registrar, approved_version, audit_rows):
    export(client, registrar, approved_version)
    assert audit_rows.last("EXPORT_RUN").after["approver"] == "registrar"
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement proposals, approval gate, export, reconciliation**

`approve` refuses unless the proposal has an impact report; `export_schedule` re-reads every touched key first (divergence → mark all `DIVERGED_SKIPPED`, abort), then writes each section once, keyed by `(term, course, section)`; sections in PeopleSoft but absent from the version become `PENDING_REMOVAL` if they hold enrollments (otherwise deleted). All outcomes and audit rows persisted.

- [ ] **Step 4: Run tests, then commit**

```bash
pytest tests/workflow/test_provisional_export.py -v    # PASS
git add backend/src/campus_sat/export backend/src/campus_sat/schedule backend/src/campus_sat/api backend/tests/workflow/test_provisional_export.py
git commit -m "feat: approval-gated idempotent PeopleSoft export with reconciliation"
```

---

### Task 7: Snapshot 2 + re-optimisation with drift and exceptions (Ticket 06 / issue #7)

**Files:**
- Modify: `backend/src/campus_sat/solver/kernel.py` (drift penalty, enrolled-student clash constraint)
- Create: `backend/src/campus_sat/schedule/reexport.py`, `backend/src/campus_sat/api/snapshots.py` (second pull route)
- Test: `backend/tests/workflow/test_reoptimisation.py`

**Interfaces:**
- Consumes: Task 1 snapshot service, Task 4 kernel, Task 6 sections.
- Produces: `SolveInput` gains `enrolled_students: list[StudentEnrollment]` and `drift_reference: ScheduleAssignment | None`; `metrics.drift: DriftSummary(sections_moved: dict[SectionId, DriftKind], students_affected: int)`; `OverrideException(student_id, sections: list[SectionId], resolved: bool)`; `reoptimise(session, ib, term_id, actor) -> ReoptimisationResult(proposal_id, resolved_exceptions, unresolved_exceptions, drift)`.
- API: `POST /api/terms/{term_id}/snapshots?phase=enrollment`; `POST /api/terms/{term_id}/reoptimise` → `{proposal_id, drift, unresolved_exceptions}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_override_clash_imported_as_exception_not_valid(client, registrar, enrolled_snapshot):
    result = reoptimise(client, registrar)
    assert any(e.student_id == "S77" for e in result["unresolved_exceptions"] + result["resolved_exceptions"])

def test_room_swap_resolves_clash_with_zero_time_drift(client, registrar, resolvable_clash_snapshot):
    result = reoptimise(client, registrar)
    assert result["drift"]["sections_moved"] == {}          # only rooms changed
    assert all(e.resolved for e in result["resolved_exceptions"])

def test_no_day_pattern_change_without_exception(client, registrar, snapshot2):
    proposal = get_proposal(client, reoptimise(client, registrar)["proposal_id"])
    for section, kind in proposal.drift.sections_moved.items():
        assert kind != DriftKind.DAY_CHANGE

def test_day_change_requires_explicit_registrar_exception(client, registrar, snapshot2):
    resp = client.post("/api/terms/T1/reoptimise", json={"allow_day_changes_for": ["CHEM-101-002"]}, headers=registrar.headers)
    assert get_proposal(client, resp.json()["proposal_id"]).drift.sections_moved["CHEM-101-002"] == DriftKind.DAY_CHANGE

def test_unresolvable_clash_is_reported_for_decision(client, registrar, unresolvable_snapshot):
    result = reoptimise(client, registrar)
    assert result["unresolved_exceptions"][0].sections
    assert get_proposal(client, result["proposal_id"]).status == "NEEDS_REGISTRAR_DECISION"
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement**

Extend the kernel: student-no-clash over `enrolled_students`, but override pairs are *decision variables*: either both sections get non-clashing placements or the pair is reported unresolved. Drift penalty = weighted count of moved sections × students affected, with day-change forbidden unless explicitly listed. `reoptimise` pulls Snapshot 2, builds input, solves, and creates an unapproved proposal with drift summary.

- [ ] **Step 4: Run tests, then commit**

```bash
pytest tests/workflow/test_reoptimisation.py tests/solver -v    # PASS
git add -A backend/src backend/tests
git commit -m "feat: post-Add/Drop re-optimisation honouring drift rules and override exceptions"
```

---

### Task 8: Options, impact reports, Registrar exception editor (Ticket 07 / issue #8)

**Files:**
- Create: `backend/src/campus_sat/schedule/impact.py`, `backend/src/campus_sat/schedule/exception_editor.py`, `backend/src/campus_sat/config/weight_profiles.py`, `backend/src/campus_sat/api/options.py`
- Test: `backend/tests/workflow/test_options_impact.py`, `backend/tests/workflow/test_exception_editor.py`

**Interfaces:**
- Consumes: Task 7 reoptimisation input, Task 4 metrics, Task 6 proposals.
- Produces: `WeightProfile(id, name, weights: dict[str, float])`; `generate_options(session, term_id, profile_ids: list[str], actor) -> dict[str, ScheduleOption]` keyed by profile id, where `ScheduleOption(option_id, profile_id, proposal_id | None, impact: ImpactReport, status: Literal["FEASIBLE","INFEASIBLE"])`; `ImpactReport(clashes_created, clashes_resolved, students_affected, faculty_affected, rooms_affected, overloads, utilisation_by_building, drift, unmet_demand, exceptions_resolved, exceptions_unresolved)`; `apply_exception_edit(session, proposal_id, edits: list[SectionEdit], actor) -> ExceptionEditResult(impact_preview, requires_approval=True, gap_log_id)`.
- API: `POST /api/terms/{term_id}/options` → `{options: {profile_id: {...}}}`; `POST /api/proposals/{id}/exception-edits` → `{impact_preview, gap_log_id}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_profiles_compared_and_impact_solver_derived(client, registrar, snapshot2):
    options = client.post("/api/terms/T1/options", json={"profile_ids": ["least-disruption","faculty-friendly"]}, headers=registrar.headers).json()["options"]
    assert set(options) == {"least-disruption", "faculty-friendly"}
    assert options["least-disruption"]["impact"] != options["faculty-friendly"]["impact"]
    assert all(o["impact"]["clashes_created"] >= 0 for o in options.values())

def test_known_clash_fix_is_exactly_quantified(client, registrar, snapshot2_with_known_clash):
    opt = first_option(...)   # fixture: moving section B resolves exactly 3 student clashes
    assert opt["impact"]["clashes_resolved"] == 3
    assert opt["impact"]["students_affected"] == 3

def test_infeasible_profile_shown_in_place(client, registrar, impossible_snapshot2):
    options = generate(...)
    assert options["faculty-friendly"]["status"] == "INFEASIBLE" and options["faculty-friendly"]["diagnostic"]
    assert options["least-disruption"]["status"] == "FEASIBLE"          # comparison not blocked

def test_exception_edit_requires_preview_and_approval_and_logs_gap(client, registrar, approved_proposal, audit_rows):
    res = client.post(f"/api/proposals/{approved_proposal.id}/exception-edits",
                      json={"edits": [{"section": "CHEM-101-002", "start_min": 600}]}, headers=registrar.headers).json()
    assert res["requires_approval"] is True and res["impact_preview"]["clashes_created"] >= 0
    assert audit_rows.last("EXCEPTION_EDIT_PROPOSED").entity_id == approved_proposal.id
    assert gap_log.get(res["gap_log_id"]).scenario
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement**

`generate_options` runs the Task 7 solve once per profile (same snapshot), materialises each as a proposal, and computes `ImpactReport` by diffing assignment vs provisional (all numbers from solver output/diff, never prose). Infeasible profiles carry their diagnostic and don't block. `apply_exception_edit` validates the edit, re-solves *locally* (fix all other placements) to compute the impact preview, stores the edit as an unapproved proposal, and writes a solver-gap record (scenario + human action).

- [ ] **Step 4: Run tests, then commit**

```bash
pytest tests/workflow/test_options_impact.py tests/workflow/test_exception_editor.py -v    # PASS
git add backend/src/campus_sat/schedule backend/src/campus_sat/config backend/src/campus_sat/api/options.py backend/tests
git commit -m "feat: weight-profile options with solver-derived impact and governed Registrar exception edits"
```

---

### Task 9: Final approval, export, rollback (Ticket 08 / issue #9)

**Files:**
- Modify: `backend/src/campus_sat/schedule/versions.py`, `backend/src/campus_sat/export/service.py`, `backend/src/campus_sat/api/approvals.py`
- Test: `backend/tests/workflow/test_final_export_rollback.py`
- Frontend: `frontend/tailwind.config.ts`, `frontend/src/index.css`, `frontend/src/lib/utils.ts`, `frontend/src/components/ui/**` (shadcn/ui), `frontend/src/App.tsx` (navigation shell), `frontend/src/api/client.ts` (typed client), `frontend/src/screens/ProjectionReview.tsx`, `frontend/src/screens/SolveJobs.tsx`, `frontend/src/screens/ScheduleOptions.tsx`, `frontend/src/screens/ExceptionEditor.tsx`, `frontend/src/screens/ApprovalExport.tsx`, `frontend/src/screens/AuditLedger.tsx`

**Interfaces:**
- Consumes: Task 6 approval/export, Task 8 options.
- Produces: `approve_option(session, option_id, actor) -> ScheduleVersion`; `rollback(session, version_id, actor) -> ScheduleProposal` (new proposal superseding with the predecessor assignment); `history_for_section(session, key) -> list[AuditEvent]`.
- API: `POST /api/options/{id}/approve`; `POST /api/schedule-versions/{id}/rollback`; `GET /api/sections/{key}/history`.

**Frontend scope (interleaved with the backend work above):**
- Foundation: install and configure **shadcn/ui + Tailwind CSS** (the adopted frontend component stack); keep the existing actor-id input as the pilot auth stand-in; navigation shell listing the Phase 1 screens.
- Screens wired to the already-built APIs (typed client, no business logic in the UI):
  - **Projection review** — trigger projection per term, per-course tiers/caps/unmet demand, `gates_skipped` disclosure, override ±sections with reason.
  - **Solve management** — submit solve job, poll states, view best-so-far/metrics/diagnostic, cancel.
  - **Re-optimisation + options & impact** — trigger enrolment snapshot + re-optimise; compare 2–3 profile options side by side with their solver-derived impact reports (infeasible options shown in place with diagnostic).
  - **Registrar exception editor** — choose a proposal, edit section placement (day/time/room/faculty), show impact preview, submit as proposal.
  - **Approval, export & rollback** — approve option, export with reconciliation outcomes, rollback via superseding proposal.
  - **Audit ledger** — read-only history, section history view.
- No automated UI unit tests (seam rule): verify with `tsc --noEmit`, `vite build`, and a manual smoke check against the running API.

- [ ] **Step 1: Write the failing tests**

```python
def test_final_export_requires_approval_of_exact_option(client, registrar, option):
    assert client.post(f"/api/schedule-versions/{option.version.id}/exports", headers=registrar.headers).status_code == 409

def test_rollback_restores_predecessor_and_reexports(client, registrar, approved_exported_v2, v1):
    client.post(f"/api/schedule-versions/{approved_exported_v2.id}/rollback", headers=registrar.headers)
    pending = latest_proposal()
    approve(client, registrar, pending)
    batch = export(client, registrar, pending)
    assert fake_ib.pattern_for("CHEM-101-001") == v1.pattern_for("CHEM-101-001")
    assert all(o in {"APPLIED","ALREADY_APPLIED"} for o in batch["outcomes"].values())

def test_section_history_reconstructs_full_chain(client, registrar, approved_exported_v2):
    history = client.get("/api/sections/T1/CHEM-101/001/history").json()
    actions = [e["action"] for e in history]
    assert actions[0] in {"PROJECTED", "PROJECTION_OVERRIDDEN"}
    assert "PROVISIONAL_EXPORTED" in actions and actions[-1] == "FINAL_EXPORTED"
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement**

Approval of an option pins its immutable impact report; export reuses Task 6 exclusively. Rollback creates a new proposal whose `proposed` equals the predecessor's assignment (status `PENDING`), requiring the same approve+export cycle. History endpoint joins the audit ledger by section key.

- [ ] **Step 4: Implement the Task 9 frontend screens (shadcn/ui + Tailwind foundation + screens listed above)**

- [ ] **Step 5: Run tests, then commit**

```bash
pytest tests/workflow/test_final_export_rollback.py -v    # PASS
cd frontend; npm run build                                 # tsc --noEmit + vite build
git add backend/src/campus_sat backend/tests/workflow/test_final_export_rollback.py frontend
git commit -m "feat: final approval, rollback via superseding proposal, section history; Phase 1 workflow screens"
```

---

### Task 10: Constraint configurability hardening (Ticket 09 / issue #10)

**Files:**
- Create: `backend/src/campus_sat/config/constraint_config.py`, `backend/src/campus_sat/api/config.py`
- Modify: `backend/src/campus_sat/solver/kernel.py` (consume config instead of defaults)
- Test: `backend/tests/workflow/test_constraint_config.py`
- Frontend: `frontend/src/screens/Setup.tsx` (one-time setup: partitions, study-plan maps, faculty; CSV import with row-level validation errors), `frontend/src/screens/InstituteConfig.tsx` (constraint config: hard/soft, weight, enabled, parameters, effective dates, publish + version history; weight-profiles editor)

**Interfaces:**
- Produces: `ConstraintConfig(version_id, constraints: list[ConstraintDef])` with `ConstraintDef(key: str, statement: str, kind: Literal["hard","soft"], weight: float, enabled: bool, parameters: dict, effective_from: date)`; `publish_constraint_config(session, defs, actor) -> ConstraintConfig`; `default_constraints() -> list[ConstraintDef]` (the frozen taxonomy: hard = room capacity/eligibility/type, faculty qualification/no-double-booking/unavailability, student no-clash, lecture-lab linkage, term dates, section ceiling; soft = faculty preferences, time spread, room utilisation/home-building affinity, drift penalty, contact-hour limit); `solve(inp, config: ConstraintConfig | None = None)`.
- API: `GET/PUT /api/config/constraints`; `POST /api/config/constraints/publish`; `GET/PUT /api/config/weight-profiles`.

**Frontend scope (interleaved with the backend work above):**
- **One-time setup screen** — building↔campus/programme partitions, room↔course-type eligibility, study-plan level maps, faculty qualifications/availability/contact-hour limits, CGPA unit-cap bands; validation errors surfaced before save; CSV bulk import showing per-row rejected reasons.
- **Institute configuration screen** — constraint list with hard/soft, weight, enabled, parameters and effective date; edit → publish new immutable version → version history; weight-profile editor (profiles used by the Task 8 options comparison).
- Verify with `tsc --noEmit`, `vite build`, manual smoke check (no automated UI unit tests per the seam rule).

- [ ] **Step 1: Write the failing tests**

```python
def test_disabling_soft_constraint_changes_solve_without_deploy(client, registrar, snapshot, setup):
    base = run_solve(client, registrar)
    cfg = get_config(client); cfg_disabled = disable(cfg, "faculty_time_preference"); publish(client, cfg_disabled)
    after = run_solve(client, registrar)
    assert after.job["pinned"]["constraint_config_version_id"] != base.job["pinned"]["constraint_config_version_id"]
    assert after.metrics["soft_penalty"] != base.metrics["soft_penalty"]

def test_flip_hard_to_soft_lets_previously_infeasible_term_solve(client, registrar, tight_snapshot):
    assert run_solve(...).status == "INFEASIBLE"
    publish(client, flip(get_config(client), "room_capacity", "soft"))
    out = run_solve(...)
    assert out.status == "FEASIBLE" and out.metrics.hard_violations == 0  # capacity now soft penalty

def test_config_publish_is_audited_and_effective_dated(client, registrar, audit_rows):
    publish(client, edited(get_config(client)))
    row = audit_rows.last("CONSTRAINT_CONFIG_PUBLISHED")
    assert row.after["constraints"]["drift.same_day_window_minutes"] == 90

def test_drift_window_parameter_is_honoured(client, registrar, snapshot):
    publish(client, set_param(get_config(client), "drift.same_day_window_minutes", 0))
    proposal = reoptimise(client, registrar)
    assert all(k != DriftKind.TIME_SHIFT for k in proposal.drift.sections_moved.values())
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement**

Kernel reads `ConstraintConfig` to enable/disable and weight each constraint; no constraint is hardcoded. Publish creates an immutable, effective-dated version (audited). Weight profiles move from Task 8 constants into config.

- [ ] **Step 4: Implement the Task 10 frontend screens (one-time setup + institute configuration listed above)**

- [ ] **Step 5: Run tests, then commit**

```bash
pytest tests/workflow/test_constraint_config.py tests/solver -v    # PASS
cd frontend; npm run build                                        # tsc --noEmit + vite build
git add backend/src/campus_sat/config backend/src/campus_sat/solver/kernel.py backend/src/campus_sat/api/config.py backend/tests frontend
git commit -m "feat: full per-institute constraint and weight-profile configuration; setup and configuration screens"
```

---

### Task 11: Acceptance replay pipeline (Ticket 10 / issue #11)

**Files:**
- Create: `backend/src/campus_sat/replay/pipeline.py`, `backend/src/campus_sat/replay/report.py`, `backend/src/campus_sat/api/replay.py`
- Test: `backend/tests/workflow/test_replay_pipeline.py`
- Fixture: `backend/tests/fixtures/replay_term/` (synthetic completed term, marked clearly as fixture-only)

**Interfaces:**
- Consumes: every prior service.
- Produces: `run_replay(session, ib, term_dataset: ReplayDataset, manual_baseline: ManualBaseline | None, actor) -> ReplayReport`; `ReplayReport(criteria: list[CriterionResult], time_to_optimal: list[JobMeasurement], quality_by_profile: dict[str, SolveMetrics], effort: EffortComparison | None, solver_gaps: list[GapRecord], budget_recommendation: dict[str, int])`; `CriterionResult(name, passed: bool | None, evidence: str)` for the five criteria (None = blocked on missing real data).
- API: `POST /api/replay` (multipart dataset + optional baseline) → `{replay_id}`; `GET /api/replay/{id}` → `ReplayReport`.

- [ ] **Step 1: Write the failing tests**

```python
def test_replay_pipeline_runs_end_to_end_on_fixture(client, registrar, replay_fixture):
    rid = client.post("/api/replay", files=replay_fixture.files, headers=registrar.headers).json()["replay_id"]
    report = poll(client, rid)
    assert [c.name for c in report["criteria"]] == ["hard_violations","demand_matched","no_silent_overloads","registrar_effort","accepted_without_manual_edits"]
    assert report["criteria"][0]["passed"] is True
    assert report["criteria"][3]["passed"] is None          # no manual baseline provided → blocked, not fake-passed

def test_manual_edits_during_replay_become_solver_gaps(client, registrar, replay_fixture):
    report = run_with_one_manual_edit(client, registrar, replay_fixture)
    assert report["solver_gaps"][0].scenario and report["solver_gaps"][0].severity

def test_measurement_feeds_budget_recommendation(client, registrar, replay_fixture):
    report = poll(...)
    assert report["time_to_optimal"] and all(m.runtime_seconds > 0 for m in report["time_to_optimal"])
    assert report["budget_recommendation"]  # per-institute-scale keys

def test_real_data_is_required_for_final_signoff(client, registrar, replay_fixture):
    report = poll(...)
    assert report["signoff_ready"] is False   # fixture data cannot produce go/no-go
```

- [ ] **Step 2: Run to confirm failure** → FAIL.

- [ ] **Step 3: Implement**

Pipeline loads a term dataset through the IB port (fixture or real extract), runs projection → provisional solve → enrolment snapshot → re-optimisation → options → approval → fake export, records every metric, evaluates the five criteria (None when the manual baseline is absent), captures manual edits as gaps, and emits the budget recommendation from measurement runs. `signoff_ready` is true only with real data + baseline.

- [ ] **Step 4: Run tests, then commit**

```bash
pytest tests/workflow/test_replay_pipeline.py -v    # PASS
git add backend/src/campus_sat/replay backend/src/campus_sat/api/replay.py backend/tests
git commit -m "feat: acceptance replay pipeline with criteria report and budget recommendation"
```

---

## Deferred findings triage (carry-out gate)

Per-task reviews defer Minor findings so the task loop stays scoped. Every deferred item is recorded, as it is raised, in `docs/superpowers/plans/phase1-deferred-findings.md` (tracked in git).

Before the final whole-branch review, triage every `open` row in that file. For each item, record exactly one outcome in its Status cell:

- **`fixed`** — implement the change now, in a final fix wave (one focused commit per cluster of related minors), with a test where behaviour changes; note the commit in the finding text or a follow-up column.
- **`ticket`** — promote to a GitHub issue when the work is larger than a fix wave or belongs to a later phase; put the issue number in the row.
- **`accepted`** — deliberately not fixing it; the rationale goes in the row (e.g. plan-mandated brief wording, Phase 1 simplification already documented, unreachable through any producer).

Rules:

- No item may remain `open` when triage completes — that is the carry-out gate.
- Items that change externally visible behaviour or an interface land before the final review, not merely `ticket`ed.
- The whole-branch review receives this file (all rows, statuses, rationales) as part of its input.
- Any `ticket`ed or `accepted` item that the final review considers load-bearing is reopened and fixed in the same wave.

## Execution notes

- Each task ends green and committed; the ticket's blocking edges are respected (Tasks 1→2→3→4→5→6→7→8→9, with Task 10 parallel to Tasks 6–9 after Task 5, and Task 11 last).
- `FakeIB` grows test-injection hooks only as tasks need them (failure, divergence, enrolment-bearing sections) — never institute logic.
- When the institute's IB access arrives, swap `FakeIB` for `PeopleSoftIB` behind the port; only the workflow acceptance run changes, not the code above the port.
- When a task's implementer finds a spec ambiguity, prefer the PRD decision log (§15) then the design doc §9 calls; append any new decision to this plan's Execution notes (and the PRD if it changes behaviour) rather than improvising silently.

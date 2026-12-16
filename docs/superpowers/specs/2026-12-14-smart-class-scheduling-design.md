# Design: Phase 1 Smart Class Scheduling (campus-sat) — Architecture

**Date:** 2026-12-14
**Status:** Draft for approval
**Sources:** `docs/PRD-Phase1-Smart-Class-Scheduling.md` (grilling Q1–Q22 decision log), GitHub Spec #1, tickets #2–#11

---

## 1. Intent and why

Higher Education institutes currently project class sections by gut feel and build timetables by hand in spreadsheets. Over-offered sections run half-full; under-offered ones strand students who need a course to graduate; clashes get fixed by heroics nobody can impact-assess.

campus-sat gives a Registrar an evidence-based pipeline integrated with Oracle PeopleSoft Campus Solutions:
1. Project sections per course from *real* unmet programme requirements, eligibility (prerequisite, academic level, CGPA-governed unit cap) and qualified-instructor caps.
2. Solve a clash-free provisional timetable deterministically (OR-Tools CP-SAT) and publish it to PeopleSoft *before* enrollment.
3. After Add/Drop, re-optimise against actual enrollments with minimal disruption, presenting 2–3 options with solver-computed impact.
4. Export the Registrar-approved schedule back to PeopleSoft idempotently.

The Registrar decides; the system computes, recommends, and explains. Nothing is auto-applied.

Development method: **test-driven development** throughout, at two approved seams (workflow API, solver harness).

## 2. Goals

- A Registrar can run one full term (snapshot → projection → provisional → enrolment → re-optimise → approve → export) end-to-end, entirely in the Phase 1 UI.
- Hard constraints are *guaranteed* on any schedule the system presents as valid; infeasibility is reported as diagnostics, never a broken schedule.
- Every institute-specific rule (calendar, caps, constraint hard/soft + weights, demand tiers, room partitions, weight profiles, drift rules) is configuration, never code.
- Every change is versioned, auditable, and rollback-able; nothing is written to PeopleSoft without a recorded human approval.
- Phase 1 measurements (unconstrained-to-optimal runs) produce the data to set Phase 2 production time budgets.
- Acceptance is proven by replaying a real completed term against the institute's manual process.

## 3. Non-goals (Phase 1)

- No LLM / conversational agent (Phase 2).
- No ML demand forecasting (Phase 2); projection is rule-based.
- No continuous/live sync with PeopleSoft (term snapshots only).
- No exam timetabling.
- No multi-tenancy (single-tenant per institute; designed so it can be added later without a rewrite).
- No direct PeopleSoft database/table writes (Integration Broker REST only).
- No guaranteed-optimal production solves (Phase 1 measures; budgets come later).
- No benchmarking against UniTime.

## 4. Anti-goals (would mean failure even if it "works")

- A schedule presented as valid that violates a hard constraint (double-booked room/faculty, student clash, ineligible room).
- An LLM inventing impact numbers or a schedule.
- Silent partial export to PeopleSoft, or overwriting PeopleSoft changes made after the snapshot.
- Repeating one-time setup every term.
- Institute #2 requiring code changes.
- Any unapproved change reaching the SIS.

## 5. Constraints

- **Integration:** REST APIs via PeopleSoft Integration Broker (reads and writes); no direct table access.
- **Environment:** Windows development host; Python 3.12, Node, PostgreSQL available.
- **Governance:** human-in-the-loop is non-negotiable (solver computes impact → Registrar approves → export).
- **RBAC:** structure defined now; pilot runs a single Registrar role.
- **Seams:** tests live at the term-workflow API and the solver harness; existing seams preferred, no lower-level unit tests of internals in Phase 1.
- **PeopleSoft IB access:** no live IB sandbox or credentials are available during development. `FakeIB` is the working adapter; the real `PeopleSoftIB` is written behind the same port against the documented contract and wired in before integration testing when access is arranged. Development does not block on it.
- **Acceptance replay data:** the real completed term and the manual baseline are not in hand yet. The replay pipeline and report template are built against `FakeIB`/fixtures now; ticket #11 runs once the institute provides the dataset.

## 6. Approaches considered

| # | Approach | Trades off | Verdict |
|---|----------|-----------|---------|
| A | **Modular monolith + solver worker** (one codebase, solver as separate process) | Simplest ops for a pilot; a CPU-heavy solver still needs its own process, but no network contract/queue/duplicate deployment yet | **Chosen** |
| B | **Two services** (web orchestrator + dedicated solver service over a queue/HTTP) | Literal "kernel swappable" boundary, independent scaling; costs a queue, two deployments, contract drift and more ops for a pilot | Rejected for Phase 1; A's internal boundary lets B become physical later without a rewrite |
| C | **Event-sourced core (CQRS)** | Audit/rollback become architecture, strong fit for governance; costs event versioning, projection rebuilds, heavier test surface and learning curve | Rejected as full ES; borrow only its insight: an append-only audit ledger table |

**Why A wins:** the approved test seams map 1:1 onto A; the swappable-kernel requirement is met by an internal interface; an append-only audit table delivers the governance benefit event sourcing would, without its complexity tax in Phase 1.

## 7. Architecture (Option A)

```
[React/TS UI]
      │ HTTPS
[FastAPI API] ──────────────► [PostgreSQL]
      │ job row                     ▲
      ▼                              │ result version
[Solver worker process (OR-Tools CP-SAT)]
      │ schedule proposal
      ▼
[IB adapter port: FakeIB (tests/dev) | PeopleSoftIB (REST/Integration Broker)]
```

Rationale: the API owns orchestration, persistence, approval and export; the solver worker consumes a job row, writes a proposed schedule version, and is polled by the UI (async jobs, per PRD §9.2). The IB adapter is a port so the workflow seam runs against a fake in tests/dev and the real integration swaps in without touching business logic.

### 7.1 Module boundaries (inside the single codebase)

- **Ingestion / IB ports** — read/write adapters; fake + real implementations of one interface.
- **Snapshot** — immutable, versioned bundles pinning {term, IB payloads, setupVersion, constraintConfigVersion}.
- **Setup master data** — resource partitions, study-plan maps, faculty data; validated entry; published setup versions.
- **Projection** — eligibility + demand tiers + instructor cap → per-course sections with unmet-demand flags and overridable versions.
- **Solver kernel** — CP-SAT model; consumes a pinned input bundle; emits assignment + quality metrics + diagnostics; never emits a "valid" schedule on infeasibility.
- **Schedule versioning** — proposals {base, proposed, diff, impactReport, requestedBy, approvedBy, status}; rollback by superseding.
- **Approval & export** — approval gate; idempotent per-section export batches; pre-export re-validation; reconciliation reports.
- **Audit ledger** — append-only record of setup edits, overrides, solves, approvals, exports, config changes, rollbacks.
- **Constraint/config** — versioned, effective-dated per-institute configuration with weight profiles.
- **RBAC** — capability-based; Registrar-only active in pilot.

Each module is a vertical slice across schema, API, UI and tests (matching the tracer-bullet ticket structure).

## 8. Testing strategy (TDD)

Two seams, per the spec:

1. **Term-workflow API (primary).** End-to-end `snapshot → projection → provisional solve → approval → export` against a `FakeIB` adapter (and a stub solver where solver internals aren't the subject). Assert observable outcomes only: projection counts/caps/tier ordering, hard-constraint satisfaction of emitted schedules, unmet-demand flags, override exceptions surfaced, drift rules, approval gating, idempotent re-export, divergence abort.
2. **Solver harness (supporting).** Pure `input model → assignment + metrics`. Property-style randomized instances assert: zero hard violations whenever a solution is emitted, overloads only when infeasible-without-them (and flagged), infeasible instances yield diagnostics not schedules, and runtime/quality recorded for Phase 1 measurement.

- **Good test** = asserts externally observable behavior, never solver internals, model formulation, or UI rendering.
- **Cycle:** red → green → refactor for every ticket's acceptance criteria; tests written first around the agreed seams.
- **Deferred below the seams:** persistence, IB HTTP details, UI rendering are covered via the fake adapter and workflow seam only.
- **Acceptance testing** (not automated): replay one real term vs the manual process on the five criteria (ticket #11).

## 9. Decisions made here (my calls, correctable)

- Stack: Python 3.12 + FastAPI, OR-Tools CP-SAT worker, PostgreSQL, React + TypeScript, pytest + vitest.
- Audit is an append-only ledger table, not full event sourcing.
- The solver is a separate *process* even inside Option A (CPU-bound), communicating via the job table; the interface is internal so it can become a service later.
- Migrations and JSON-first storage of IB payloads inside snapshots (raw payload retained for reproducibility alongside normalised tables).
- Configuration and setup versions are immutable once published; edits always create a new version.
- **Section count is pinned by the projection version.** The solver never silently opens fewer sections than projected. If rooms/faculty make the projected set infeasible, the solver reports a diagnostic and the Registrar decides via a projection override (consistent with "never silently relax").
- **Section identity:** `(Term, Course, Section)` where section numbers are assigned by campus-sat at provisional creation. The final export never deletes a section that holds enrollments; any removal becomes an explicit reconciliation outcome (`pending-removal`) requiring a Registrar decision, not an automatic delete.
- **Reproducibility:** audit relies on persisted artifacts (schedule version + impact report), not bit-identical CP-SAT re-runs. Parallel search stays enabled; the random seed is pinned only for Phase 1 measurement runs so time-to-optimal numbers are comparable.
- **Projection is per-course, not load-aware.** A student may count as demand for several eligible courses in the same term; total projected load across courses is *not* bounded. Accepted trade-off: tier prioritisation stays simple and explainable, and Registrar per-course overrides correct over-projection.
- **Registrar exception editor is in Phase 1 scope.** The Registrar can hand-edit section placements for conflicting/exceptional cases the solver cannot satisfy, because real-life issues need a human owner. Every hand edit is a versioned proposal with the same governance as solver changes: impact preview, audit entry, explicit approval, and re-export to PeopleSoft. Manual edits are never silent and always logged as solver gaps for later improvement.

## 10. Left to the builder (implementation planning)

- Exact CP-SAT model formulation (variables, symmetry breaking, decision strategy) and scaling targets.
- Detailed schema per module and migration tooling.
- Time-grid / meeting-pattern representation and the provisional-phase cohort-level clash model.
- Lecture/lab linkage and cross-listing modelling.
- IB contract specifics per institute (endpoints, auth, pagination, idempotency semantics) and which data lives in-app setup vs PeopleSoft.
- Constraint taxonomy freeze with the pilot Registrar (PRD §14.2).
- UI screen composition for the Phase 1 structured workflow.
- Deployment topology of the single-tenant instance and secrets handling for IB credentials.

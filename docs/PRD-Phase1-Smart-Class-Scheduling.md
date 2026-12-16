# PRD / Spec — AI-Native Smart Class Scheduling (Phase 1)

**Product:** Educational Institute Classes & Exam Schedule Solver (`campus-sat`)
**Integration target (Stage 1):** Oracle PeopleSoft Campus Solutions (SIS) via REST APIs on Integration Broker
**Status:** Decisions settled in grilling session — pending deep technical refinement (see §14)
**Deployment model:** Single-tenant per institute in Phase 1; designed for later multi-tenancy without code change (see §3)

---

## 1. Vision

An AI-native class-scheduling platform for Higher Education institutes that:

1. **Projects**, early, how many class sections each course needs for an upcoming term — based on active students, their remaining program/study requirements, eligibility, and instructor availability.
2. **Generates a provisional timetable** (deterministic solver) that is published to PeopleSoft *before* enrollment opens, so students enroll against a real time pattern with PeopleSoft clash-blocking active.
3. **Re-optimizes after Add/Drop closes** against actual enrollments — minimizing disruption to the provisional pattern — and presents 2–3 named schedule options with quantified impact reports.
4. **Exports the Registrar-approved final schedule** back to PeopleSoft, idempotently, with a reconciliation report.

The registrar remains in full control: the system computes, recommends, and explains; a human approves; nothing is auto-applied.

### Explicit non-goals (Phase 1)
- No conversational/chat agent (Phase 2).
- No ML demand forecasting (Phase 2); Phase 1 projection is rule-based (§7).
- No continuous/live sync with PeopleSoft (§5, snapshots only).
- No direct PeopleSoft table writes; all access via Integration Broker REST APIs.
- No exam timetabling (product title mentions it; out of scope until a later phase).
- No guaranteed-optimal-in-production promise: Phase 1 runs unconstrained *only as a measurement exercise* (§9.4).

---

## 2. Architecture Principles (non-negotiable decisions)

| # | Decision | Rationale |
|---|----------|-----------|
| P1 | **Three-layer intelligence split.** (a) Rule-based projection now, ML forecasting later. (b) Deterministic constraint solver (OR-Tools CP-SAT) owns the timetable and guarantees hard constraints. (c) LLM (Phase 2) only parses Registrar intent → solver constraints and phrases solver output → human language. The LLM **never** emits a schedule and **never** invents impact numbers. | An LLM generating timetables will eventually double-book a room/student confidently. Solver output is verifiable. |
| P2 | **Human-in-the-loop governance.** Agent/system proposes with solver-computed impact; Registrar approves; only then is anything written to PeopleSoft. No auto-apply, ever. Full audit + rollback. | A clash reaching 400 students needs a defensible approval trail. |
| P3 | **All institute variance is configuration, never code.** Calendars, unit caps, constraint hard/soft status and weights, demand tiers, room partitions, weight profiles — per institute, versioned, effective-dated. | Institutes differ wildly (CGPA-governed caps, level gating…). Real-world conditions change. |
| P4 | **One-time setup, persisted, delta-updated.** Stable relationships (room partitions, study-plan maps, faculty qualifications) are set up once, validated, then only incremental edits. | Re-doing setup every term makes the solver unusable. |
| P5 | **Async solver jobs.** Solving is a background job with job ID, progress polling, cancel/re-submit — never a synchronous web request. | Full-term solves may run minutes–hours; a web request will time out. |
| P6 | **Term snapshots, not live sync.** Solver works on frozen, versioned snapshots; pre-export re-validation aborts on divergence. | Continuous sync = moving target; approved schedules silently stop matching PeopleSoft. |
| P7 | **RBAC defined upfront; pilot = single role.** Phase 1 ships a Registrar role performing all activities. Additional roles (Dept Head, Scheduler, Faculty) added later by distributing existing permissions, not by redesign. | Structure first, simplicity in pilot. |
| P8 | **Validation by replay against manual scheduling.** Not against UniTime. UniTime (Apache-2.0, Apereo) is a *design reference* for constraint/workflow concepts only; the solver is built from scratch. | The benchmark that matters is the institute's current manual process. |

---

## 3. Roles & RBAC

### Phase 1 (pilot)
| Role | Permissions |
|------|-------------|
| **Registrar** (only role) | Everything: setup, snapshots, projection, solves, approval, export, audit view |

### RBAC structure defined in Phase 1 for later distribution (not built out in pilot UI except Registrar)
| Capability | Registrar | Dept Head (later) | Scheduler (later) | Faculty (later) |
|---|---|---|---|---|
| One-time setup / partitions | ✔ approve | ✔ edit own dept | view | – |
| Trigger snapshot / projection | ✔ | request | ✔ | – |
| Run solver jobs | ✔ | – | ✔ | – |
| Approve schedule / export to PeopleSoft | ✔ | – (own-dept approval sub-step, later) | – | – |
| Faculty availability/preferences entry | ✔ | ✔ own dept | – | ✔ own |

Permission model: capability-based checks in the API layer; role→capability mapping stored as configuration per institute.

---

## 4. End-to-end Term Workflow (Sequence i)

```
[SETUP — one-time, §6]  PeopleSoft reference data enriched with in-app master data
        │
[STEP A] Registrar: "Prepare term T"
        → Snapshot 1 pulled via IB (§5.1) → frozen, versioned
        → Projection (§7): eligible demand per course, tiered, capped by instructors
        → Registrar reviews/overrides projection assumptions per course
        → Solver job(s) (§9): provisional timetable (hard constraints guaranteed)
        → Impact/quality report per weight profile (§9.5)
        → Registrar approves provisional
        → PeopleSoft creates classes WITH provisional meeting pattern (§10.1)
        │
[ENROLLMENT] Students self-enroll in PeopleSoft against provisional pattern;
             PeopleSoft clash-blocking active. Registrar may override-enroll
             a student into a clashing section (recorded as an exception, §8.3).
        │
[STEP B] Add/Drop closes → Registrar triggers Snapshot 2 (fresh pull incl. actual enrollments)
        → Solver re-optimization: minimize drift from provisional (§9.3)
        → 2–3 named weight-profile options (§9.5), each with impact report
          (students/faculty/rooms affected, clashes fixed incl. override exceptions,
           overloads, utilization deltas)
        → Registrar picks & approves one option
        → Idempotent export to PeopleSoft (§10.2) + reconciliation report
        → Schedule version locked; further changes = new proposal (§11)
```

**Constraint on Step B drift:** room and faculty may change freely; start time may shift within the same day (±60 min default, configurable); **day pattern may not change** without explicit Registrar exception approval + student-conflict re-check + impact warning. Drift is a penalized soft objective, not an informal preference.

---

## 5. Integration with PeopleSoft Campus Solutions

**Mechanism (settled):** REST-based APIs published via PeopleSoft Integration Broker, for both reads and writes. Assumption (to confirm per institute, §14): ready IB APIs exist for every item in §5.1/§10. Direct `CLASS_*` table updates are prohibited.

### 5.1 Read APIs (Phase 1 scope) and source-of-truth split

| # | Data | Source | Notes |
|---|------|--------|-------|
| R1 | Term/calendar: start/end dates, holidays, Add/Drop open/close | PeopleSoft | Governs solver time grid & snapshot timing |
| R2 | Students active in term: program, academic level (Freshman…Senior), CGPA, term max-unit cap | PeopleSoft; cap in-app fallback if absent | CGPA-governed cap fetched per student, **never hardcoded** (e.g. ~18 units ≈ 6×3-unit courses is illustrative only) |
| R3 | Program/study requirements + sample study plan (level→semester→course map) | PeopleSoft; in-app setup fallback per §6 | Reference for on-track demand tier |
| R4 | Student requirement progress: completed / failed / in-progress per requirement | PeopleSoft | Failed courses drive tier-1 demand (§7.2) |
| R5 | Course offerings: credits/units, course level, prerequisites/co-requisites, components (lecture/lab/tutorial), cross-listing | PeopleSoft | Level gating: Freshman ≠ 300/400-level courses |
| R6 | Enrollments (post-Add/Drop snapshot): student → enrolled sections, incl. Registrar override flag | PeopleSoft | Override clashes = exceptions to resolve/report (§8.3) |
| R7 | Faculty: courses qualified to teach, availability/blackout, time preferences, **semester contact-hour limit** | PeopleSoft for qualification/limit if present; preferences/availability in-app (§6) | Added beyond original fetch list — solver is impossible without it |
| R8 | Rooms/buildings: capacity, type/features (lab equipment etc.), campus | PeopleSoft; partitions layered in-app (§6.1) | Capacity alone is insufficient — features drive eligibility |

Delta rule: data sourced in-app (setup) is edited incrementally and participates in every snapshot by reference to its setup version (§6.4) — it is *not* re-entered per term.

### 5.2 Snapshot contract
- A snapshot = immutable, versioned bundle: `{term, IB payloads (§5.1), setupVersion, constraintConfigVersion, pulledAt, pulledBy}`.
- All projection/solve/impact computations reference a snapshot ID. No computation reads live PeopleSoft.
- **Pre-export re-validation:** immediately before any write (§10), re-read the touched class records; if they differ from the snapshot, abort the export, mark the schedule version stale, force a new snapshot. Never overwrite divergence silently.

### 5.3 API contract requirements (to pin down with institute IB team, §14)
- Authentication/authorization model for IB REST (token/OAuth per institute standard), TLS, error-code taxonomy.
- Pagination/limits for bulk student/enrollment reads.
- Idempotency-key support on write APIs; per-section result codes (applied / already-applied / validation-failed / diverged).
- Rate limits and IB routing/gateway behaviour under a 400-section export burst.

---

## 6. One-time Setup Module (in-application master data)

Structured web UI with validation *before* first solve; CSV bulk import is a secondary path under the **same** validation rules. All setup data versioned + audited; every solve records the setup version used.

### 6.1 Resource partitions (rooms/buildings) — hard eligibility
Registrar-curated mappings layered over R8:
- Building ↔ Campus (e.g. Building 01 ↔ Campus 01 students)
- Building ↔ Program(s) (e.g. Building 02 restricted to certain programs)
- Room ↔ allowed course types/departments (Chemistry labs → Chemistry only; computer labs → IT/CS only; a Chemistry lab must never host a CS section)

**Treatment:** hard eligibility in the solver (§8). If eligibility makes a course infeasible, the solver reports **unmet demand** — it never silently relaxes a partition. Partition changes are audited config edits (who/when/old→new), effective-dated.

### 6.2 Academic setup
- Study-plan level→semester→course maps per program (if not fully available from PeopleSoft) — with completeness validation (every level covered, referenced courses exist).
- Per-student or per-policy max-unit caps and CGPA bands governing the cap (if not in PeopleSoft).
- Contact-hour weighting rules per component type (lecture/lab/tutorial multipliers) — configuration, §8.4.

### 6.3 Faculty setup
- Faculty ↔ course qualifications, availability/blackouts, time preferences, semester contact-hour limits (where absent in PeopleSoft), pre-filled from IB where available.

### 6.4 Validation & versioning rules
- Field/domain validation on entry (capacity ≥ 0, faculty qualified for ≥1 course, no orphan partitions, prerequisite references resolve).
- CSV import: row-level errors surfaced with reasons; valid rows load, invalid rows rejected (never partial-silent).
- Setup published as an immutable **setup version** on Registrar confirmation; edits create a new version. Solves pin `{snapshotId, setupVersion, constraintConfigVersion}`.

---

## 7. Projection Specification (sections needed per course)

Runs on Snapshot 1. Output: per course — projected demand (students), projected sections, unmet demand, assumptions used. Registrar can override per course before solving; overrides are audited.

### 7.1 Eligibility (a student counts toward a course for term T only if all hold)
1. Course is an **unmet** program/study requirement for that student (R3/R4).
2. Prerequisites satisfied (or co-requisite eligible) per R5.
3. **Academic level allows it** — e.g. a Freshman cannot take 300/400-level CHEM-301; level comes from R2, level-course mapping from R5/study plan.
4. Fits the student's **term unit cap** (R2; CGPA-governed where applicable) — the cap is a fetched/configured value, never hardcoded.
5. Course is offered/scheduled for term T in PeopleSoft (R5).

**Projection is per-course, not load-aware (settled):** the unit cap is checked per course; a student may count as demand for several eligible courses in the same term and total projected load across courses is **not** bounded. Accepted trade-off: tier prioritisation stays simple and explainable, and Registrar per-course overrides (§7.4) correct over-projection.

### 7.2 Demand tiers (priority order when seats/instructors are scarce)
| Tier | Population | Rule |
|---|---|---|
| T1 | Students who **failed** the course previously | Must be offered a seat next term; at the latest the term after |
| T2 | Final-term/graduating students blocked by this course | Offer next term |
| T3 | On-track per sample study plan for the student's level/semester | Offer next term |
| T4 | Off-track catch-up, then ahead-of-plan/elective demand | Fill remaining capacity |

Goal anchor: raise on-time graduation within the stipulated degree period.

### 7.3 Section calculation
```
projectedSections(course) =
    min( ceil(tierWeightedDemand(course) / targetSectionCapacity(course)),
         maxSectionsByQualifiedInstructors(course, term) )
unmetDemand(course) = tierWeightedDemand(course) − projectedSections × targetSectionCapacity   (if ≥ 0)
```
- `targetSectionCapacity` per course (config; room-capacity-aware).
- **Instructor cap is a hard ceiling:** never project a section with no qualified instructor (R7). Excess demand is reported as unmet demand, not hidden.
- Tier weighting: T1–T3 count at full weight for required courses; historical take-rate discounting applies **only to electives/free-choice** courses in Phase 1 (ML take-rate forecasting is Phase 2).

### 7.4 Projection output contract
Per course: eligible students by tier, projected sections, instructor cap applied?, unmet demand by tier, assumption set ID. Registrar override (sections ±n, with reason) creates projection version v(n+1); provisional solve pins it.

---

## 8. Constraint Model

> **Status:** taxonomy deliberately deferred to planning (settled Q5). The *model* is settled: every constraint is per-institute configuration — `{statement, hard|soft, weight, enabled, parameters}` — versioned, effective-dated, never hardcoded in solver code. UniTime's distribution/preference model is the design reference. The table below is the **starting candidate list** for the planning workshop, not a frozen Phase 1 commitment.

### 8.1 Candidate hard constraints (solver must satisfy, else report infeasible + diagnostic)
- Room capacity and room eligibility/type/features (§6.1 partitions)
- Faculty: qualified for the course, not double-booked, declared unavailability respected
- Student: no time clash across enrolled sections (see §8.3 for override exceptions)
- Lecture ↔ lab/tutorial linkage (linked components move together for the cohort)
- Term dates, holidays, daily time grid from R1
- Projected section count ceiling from §7.3 (incl. instructor cap)

### 8.2 Candidate soft constraints (optimize; violation penalized and reported)
- Faculty preferred days/times; minimizing back-to-back teaching
- Time-of-day spread; avoiding peak-hour-only bottlenecks
- Room utilization balance across buildings/campuses (§6.1 affinities: home-building preference, minimizing student travel between consecutive classes)
- **Provisional→final drift penalty** (§4): penalize day/time moves after enrollment, weighted by affected students
- Instructor contact-hour limit (§8.4)

### 8.3 Registrar-override enrollment exceptions
Students force-enrolled by the Registrar into a clashing section expected the clash to be "fixed later." Treatment: imported in Snapshot 2 flagged as exceptions; solver must either resolve (move/reseat without creating new clashes) or list as **unresolved exceptions** in the impact report for Registrar decision. The system never silently accepts a student clash as valid.

### 8.4 Instructor contact-hour limit (settled)
- Per-instructor semester limit from R7; hours counted with configured component weights (§6.2).
- **High-penalty soft constraint:** solver first seeks zero over-limit assignments; it exceeds the limit only when no feasible solution exists otherwise, with penalty increasing per extra hour.
- Any over-limit solution is flagged in the impact report (`Instructor X: +4 hrs over limit`) and requires explicit Registrar approval (§11). Never silently abused; never allowed to cancel a required section by default.

---

## 9. Solver Specification

### 9.1 Kernel
OR-Tools CP-SAT (Python service), built from scratch (UniTime = design reference only). Runs behind an internal API boundary so the kernel is swappable later. Inputs: `{snapshotId, setupVersion, constraintConfigVersion, projectionVersion (Step A) or enrolledSections + provisionalSchedule (Step B), weightProfileId}` → output: schedule assignment (course-section → {room, faculty, meeting pattern}) + quality/penalty metrics + diagnostics.

### 9.2 Async job model (settled)
- `POST /solve` → `{jobId}`; job states: `QUEUED → RUNNING → FEASIBLE | INFEASIBLE | CANCELLED | FAILED`.
- UI polls job status; a **best-so-far feasible solution** (if one exists) is viewable while the job continues improving.
- Cancel + re-submit with different weights/config never loses the snapshot.
- Each job record stores: snapshot/setup/config/projection versions, weight profile, runtime, solution quality (hard-feasible?, soft penalty breakdown, overloads, unmet demand). This log is the dataset for setting production time budgets in Phase 2.

### 9.3 Two solve modes
- **Provisional solve (Step A):** from projected sections (§7.4); students known only as demand cohorts — student-clash constraints apply at *cohort/program-semester* level where enrollments don't yet exist (modeling detail for §14 refinement), room/faculty/hard constraints fully apply.
- **Re-optimization solve (Step B):** from actual enrollments (R6); objective includes drift penalty vs. provisional (§4) so changes are minimal-impact; override exceptions (§8.3) become explicit decision variables/report items.

### 9.4 Time budgets (settled, two-stage)
- **Phase 1 (measurement):** solver runs **unconstrained to proven optimal or proven infeasible**, purely to measure the time-to-optimal curve per institute dataset/config. No production time budget is guessed upfront.
- **Phase 2:** production budgets are set from Phase 1 measurements (§9.2 job records), as per-institute configuration.

### 9.5 Schedule options (settled)
2–3 **named weight profiles** configured per institute (e.g. `Least Student Disruption`, `Faculty-Friendly`, `Balanced`) — each is a separate solver pass with its own impact report. Registrar picks one in the structured UI. Fallback: if Phase 1 measurements show 3 passes impractical at institute scale, ship 1 profile and add profiles later without model change.

### 9.6 Infeasibility contract
Hard-infeasible ⇒ **no schedule is emitted as valid**. Output is a diagnostic: conflicting constraint set, affected courses/sections, and the minimum relaxations that would restore feasibility (for Registrar decision — relaxations are never auto-applied).

### 9.7 Impact report (per option, solver-computed — never LLM-authored in Phase 1 UI)
- Hard violations: none (guaranteed) or infeasibility diagnostic (§9.6)
- Student clashes created/resolved (incl. §8.3 exceptions resolved vs. unresolved), students affected count
- Faculty: overloads (§8.4), preference violations count
- Rooms: utilization by building/campus, eligibility respected
- Drift vs. provisional: sections moved (day/time/room/faculty), students affected by moves
- Unmet demand carried from projection (§7.3)

---

## 10. PeopleSoft Write-back / Export

All writes via IB REST (§5). Every export is a versioned batch.

### 10.1 Provisional export (Step A)
Create classes/sections in PeopleSoft **with provisional meeting patterns** from the approved provisional solve, so enrollment opens against real times and PeopleSoft clash-blocking works. Seat capacities from projection (§7.4).

### 10.2 Final export (Step B)
After Registrar approval of the chosen option (§11):
- **Idempotent per-section upserts** keyed by `(Term, Course, Section)` — re-running the same export batch is a no-op for already-applied sections.
- Pre-export re-validation (§5.2) before the batch starts.
- **Reconciliation report** per batch: sections applied / already-applied / failed (with IB error reason) / diverged-skipped. Partial failure is always visible to the Registrar; no blind auto-retry.
- Export batch records: batch ID, schedule version, option/profile, approver, timestamps, per-section outcomes.

---

## 11. Approval, Audit & Rollback

### 11.0 Registrar exception editor (Phase 1, settled)
The Registrar can hand-edit section placements (day/time/room/faculty) for conflicting or exceptional cases the solver cannot satisfy. Human space is deliberate: real-life issues need a human owner of the final schedule. A hand edit is governed exactly like a solver change:
- It forms a **versioned proposal** (§11 below) with a solver-computed impact preview (clashes created/resolved, students affected, overloads) shown before approval.
- It requires explicit Registrar approval and is recorded in the audit ledger.
- It is exported to PeopleSoft through the same idempotent batch path (§10.2).
- It is logged as a **solver gap** (input scenario + what the human did) so manual edits also feed later solver improvement. Manual edits are never silent.

- Every schedule change is a **versioned proposal**: `{baseVersion, proposedVersion, diff, impactReportId, requestedBy, approvedBy, status}`.
- Approval authority: Registrar role (Phase 1). No change reaches PeopleSoft without an approval record.
- **Rollback:** any approved version can be superseded by its predecessor via a new proposal + approval + export batch (PeopleSoft is re-written to the older pattern; the ledger preserves history).
- Audit ledger (append-only): setup edits (§6.4), projection overrides (§7.4), solve jobs (§9.2), approvals, exports (§10.2), partition/constraint config changes. Every record: actor, role, timestamp, before/after.

---

## 12. Phase 1 UI Scope (structured UI — no chat)

| Screen | Purpose |
|---|---|
| Institute configuration | Constraint config (§8), weight profiles (§9.5), drift rules (§4), caps/weights (§6.2) — versioned |
| One-time setup | Resource partitions (§6.1), study-plan maps, faculty data (§6.3); CSV import with validation (§6.4) |
| Term preparation | Trigger Snapshot 1; snapshot viewer (what was pulled, when, source gaps) |
| Projection review | Per-course demand by tier, projected sections, unmet demand; per-course override with reason (§7.4) |
| Solve management | Submit/cancel jobs, poll progress, best-so-far view (§9.2) |
| Schedule options & impact | Side-by-side options + impact reports (§9.7); Registrar picks one |
| Registrar exception editor | Hand-edit section placements for conflicting/exceptional cases the solver can't satisfy (§11.0) |
| Approval & export | Approve (§11), run export, reconciliation report (§10.2) |
| Audit ledger | Read-only history (§11) |

---

## 13. Acceptance Criteria — Phase 1 Gate (settled, Q16)

Phase 1 does not ship until, on a **replayed real completed term** at the pilot institute, compared against that institute's **manual** scheduling process:

1. **Zero hard-constraint violations** in solver output (rooms/eligibility, faculty double-booking, student clashes; Registrar-override exceptions reported separately per §8.3).
2. **Section counts match tiered demand** (§7.2–7.3), with any unmet demand explicitly listed.
3. **Instructor contact hours** within limits, or overloads flagged per §8.4 — zero silent overloads.
4. **Registrar effort measured**: solver wall-clock + review effort vs. manual days/weeks baseline.
5. **Registrar accepts the final schedule with no manual edits** — or every manual edit is logged as a solver gap that must be closed before pilot sign-off.

Plus: Phase 1 measurement runs (§9.4) record time-to-optimal per dataset/config; synthetic data is used for unit tests only, never for acceptance.

---

## 14. Open Technical Refinements (required before implementation planning completes)

These are consciously deferred decisions — to be resolved in deep technical refinement, not silently assumed:

1. **IB API contract per institute** (§5.3): exact endpoints/payloads for R1–R8 and §10 writes; auth; pagination; idempotency semantics; what PeopleSoft actually holds vs. what must live in-app setup (faculty preferences, study plans, CGPA caps). **Status:** no live IB sandbox/credentials or real institute term data is available during development (settled) — `FakeIB` is the working adapter, the real `PeopleSoftIB` is written behind the same port and wired in before integration testing, and the §13 acceptance replay runs when the institute provides the dataset.
2. **Constraint taxonomy freeze** (§8): final hard/soft list, default weights, per-institute configurability UX — workshop with pilot Registrar, UniTime model as reference.
3. **Time-grid modelling:** slot granularity (e.g. 30/60 min), standard meeting patterns (MWF, Tue/Thu…) vs. free-form, day-pattern drift rule parameters (§4).
4. **Provisional-phase student modelling** (§9.3): cohort-level clash avoidance before enrollments exist (program-semester cohorts via study plans).
5. **Component linkage modelling:** lecture/lab/tutorial coupling, cross-listed sections, shared-seat arrangements.
6. **Solver scaling:** institute size targets (#courses/sections/rooms/students), CP-SAT model formulation, symmetry/decision-strategy tuning; expected time-to-optimal ranges from Phase 1 measurement.
7. **Data volumes & performance:** snapshot pull sizes, CSV import limits, UI response expectations.
8. **Security & tenancy hardening:** single-tenant deployment topology per institute, secrets handling for IB credentials, backup/versioning of the audit ledger.
9. **Phase 2 definition:** conversational agent (LLM parse/phrase only; solver-generated proactive suggestions), ML take-rate forecasting for electives, production time budgets from §9.4 data, additional RBAC roles (§3) activation.

---

## 15. Decision Log (traceability)

| Q | Decision |
|---|---|
| Q1 | Provisional timetable published to PeopleSoft before enrollment; post-Add/Drop changes constrained (room/faculty free, same-day time shift, day-pattern change = exception). Registrar-override clashes handled as exceptions. |
| Q2 | Hybrid split: forecasting + deterministic solver + LLM only at conversation layer (Phase 2). LLM never emits schedules. |
| Q3 | Build solver from scratch (CP-SAT); UniTime reference only. |
| Q4/Q4-A | Tiered projection: eligibility = prereq + level + CGPA-capped units; tiers failed-repeat > graduating-blocked > on-study-plan > catch-up; capped by qualified instructors; unmet demand flagged. |
| Q5 | Constraints configurable per institute (hard/soft/weights); exact taxonomy deferred to §8/§14.2. |
| Q6 | Single-tenant-per-institute Phase 1; all variance as configuration. |
| Q7 | Strict human-in-the-loop: solver-computed impact, Registrar approves, versioned + auditable + rollback. |
| Q8 | Phased delivery. Phase 1 = projection + solver + IB export + structured UI. Phase 2 = chat agent + ML forecasting. |
| Q9 | Term snapshots; pre-export re-validation; no continuous sync. |
| Q10 | Resource partitions = one-time persistent master data (§6.1), hard eligibility, infeasibility ⇒ unmet demand. |
| Q11 | Phase 1 unconstrained-to-optimal measurement; production budgets set later from data. |
| Q12 | Sequence (i): provisional times in PeopleSoft before enrollment. |
| Q13 | Instructor contact-hours = high-penalty soft constraint, overloads flagged for approval. |
| Q14 | Idempotent per-section IB export + reconciliation report. |
| Q15/Q16 | Validation = replay real term vs. manual scheduling; 5 acceptance criteria (§13). |
| Q17 | 2–3 named weight-profile options with impact reports; 1-profile fallback. |
| Q18 | 8-item IB read scope (§5.1); gaps maintained in-app. |
| Q19 | Phase 2: solver suggests proactively; LLM only parses/phrases. |
| Q20 | RBAC structure upfront; pilot = Registrar-only role. |
| Q21 | Async background solver jobs (OR-Tools CP-SAT), decoupled from web app. |
| Q22 | Structured, validated one-time setup + validated CSV import; versioned/audited. |

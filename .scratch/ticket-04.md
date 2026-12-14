## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Async CP-SAT solver harness producing a provisional timetable from projected sections, with honest infeasibility reporting and Phase 1 time-to-optimal measurement.

- Solve runs as a background job decoupled from the web app: submit {snapshotId, setupVersion, projectionVersion, constraintConfigVersion, weightProfileId} → job ID; states QUEUED→RUNNING→FEASIBLE|INFEASIBLE|CANCELLED|FAILED; UI polls progress
- Best-so-far feasible solution viewable while the job continues improving; cancel + re-submit with different weights/config never loses the snapshot
- Hard constraints guaranteed on any emitted schedule: room capacity + eligibility/type (partitions), faculty qualified / not double-booked / declared unavailability respected, term dates/holidays, lecture↔lab/tutorial linkage, projected section-count ceiling
- Instructor contact-hour limit treated as high-penalty soft constraint: exceeded only when no feasible alternative exists, penalty rising per excess hour, overloads listed in job output
- Infeasible inputs yield a diagnostic (conflicting constraint set, affected courses/sections, minimum relaxations) — never a schedule presented as valid; relaxations never auto-applied
- Phase 1 measurement mode: runs unconstrained to proven optimal/infeasible; every job records runtime + solution quality (versions pinned, soft-penalty breakdown, overloads, unmet demand) for later production-budget setting
- Solver behind an internal API boundary (kernel swappable); UniTime is a design reference only

As a Registrar, I want a trustworthy provisional timetable built by a deterministic solver whose guarantees I can verify, so that published class times are defensible.

## Acceptance criteria

- [ ] Submitting a solve returns a job ID immediately; status polling reflects lifecycle states; a running job can be cancelled and re-submitted against the same snapshot
- [ ] Property-style tests over randomized instances: any emitted schedule has zero hard-constraint violations (room eligibility/capacity, faculty overlap, linkage)
- [ ] Contact-hour overloads appear only on instances infeasible without them, and are itemised (instructor, excess hours) in the job output
- [ ] A deliberately infeasible instance (e.g. two courses, one room, overlapping forced patterns) returns INFEASIBLE with a diagnostic naming the conflicting constraints/courses — no schedule marked valid
- [ ] Measurement runs record time-to-optimal and quality metrics per job; the record is queryable for budget-setting analysis

## Blocked by

Tickets 2 (one-time setup master data) and 3 (tiered section projection).

## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Snapshot 2 re-optimisation: after Add/Drop closes, actual enrollments are pulled and the solver adjusts the schedule with least disruption to the provisional pattern students enrolled against.

- Registrar triggers Snapshot 2; enrolments pulled via IB adapter, including Registrar override flags: students force-enrolled into time-clashing sections are imported as flagged exceptions
- Re-optimisation solve mode: input = enrolled sections + approved provisional schedule; objective includes a drift penalty vs. provisional
- Drift rules enforced: room and faculty may change freely; start time may shift within the same day (±60 min default, configurable); day-pattern change requires explicit Registrar exception approval + student-conflict re-check + impact warning
- Hard constraints now include enrolled-student no-clash (a student in two overlapping sections) and lecture↔lab/tutorial linkage for enrolled cohorts
- Override exceptions are decision items: solver resolves them where possible without creating new clashes, otherwise lists them as unresolved exceptions for Registrar decision — never silently accepts a student clash as valid
- Output is a proposed schedule version (not yet exported), with drift summary (sections moved by day/time/room/faculty, students affected)

As a Registrar, I want post-Add/Drop adjustments that fix clashes — including my own overrides — while changing as little as possible of what students already enrolled against.

## Acceptance criteria

- [ ] Snapshot 2 imports enrolments with override flags; a fixture student enrolled in two overlapping sections appears as a flagged exception, not a silent valid state
- [ ] A fixture where a clash is resolvable by a room/faculty swap yields a proposed schedule with zero student clashes and zero drift in day/time
- [ ] Day-pattern moves are absent from proposals unless the Registrar exception path is explicitly invoked (verified in tests)
- [ ] An unresolvable override clash is reported as an unresolved exception with the conflicting sections named; the proposal is marked as requiring Registrar decision
- [ ] Drift summary counts sections moved (day/time/room/faculty) and students affected, and matches the diff between provisional and proposed versions

## Blocked by

Ticket 5 (provisional approval + PeopleSoft provisional export).

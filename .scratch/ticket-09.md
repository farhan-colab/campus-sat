## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Constraint configurability hardening: every scheduling rule is per-institute configuration — hard/soft, weight, enabled, parameters — versioned and effective-dated, replacing any interim defaults from earlier tickets.

- Configuration UI for the full candidate taxonomy: hard candidates (room capacity/eligibility/type, faculty qualification + no-double-booking + unavailability, student no-clash, lecture↔lab linkage, term dates/holidays, instructor-capped section count) and soft candidates (faculty preferences, time-of-day spread, room-utilisation balance / home-building affinity, provisional→final drift penalty incl. ±60-min same-day window and day-pattern exception rule, instructor contact-hour limit with component weights)
- Each constraint carries {statement, hard|soft, weight, enabled, parameters}; changes publish a new constraint-config version (audited, effective-dated) that subsequent solves pin
- Solver consumes config versions in both solve modes (provisional and re-optimisation); disabling a constraint or flipping hard↔soft changes behaviour without code deployment
- This ticket freezes the deferred taxonomy decision (PRD §14.2) with the pilot Registrar converted into default configuration
- Contact-hour limit behaviour preserved: high-penalty soft, exceeded only when infeasible otherwise, overloads flagged

As a Solution Architect deploying to a new institute, I want constraint policy to be data, so that institute #2's rules never require a code change.

## Acceptance criteria

- [ ] Registrar can disable a soft constraint, change a weight, and flip a constraint hard↔soft in the UI; the next solve reflects the change with no deployment
- [ ] Every solve job record shows the exact constraint-config version it used; two jobs on the same snapshot with different configs produce config-attributable differences
- [ ] Publishing a config version is audited (actor, timestamp, before/after per constraint) and effective-dated; prior versions remain reproducible
- [ ] Drift parameters (same-day window minutes, day-pattern exception on/off) are configurable and honoured by the re-optimisation mode
- [ ] Contact-hour weights per component type (lecture/lab/tutorial) are configurable and visible in overload calculations

## Blocked by

Ticket 4 (solver harness + provisional solve job). Runs in parallel with tickets 6–8; ticket 10 depends on it.

## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Tiered section projection: from Snapshot 1 + a published setup version, the Registrar sees how many sections each course needs next term, and why.

- Eligibility per student per course: course is an unmet programme/study requirement; prerequisites satisfied (or co-requisite eligible); academic level allows the course (a Freshman is never projected into a 300/400-level course); fits the student's fetched term unit cap (CGPA-governed where applicable — never hardcoded)
- Demand tiers in priority order: failed-course repeats → graduating students blocked by the course → on-study-plan (by level/semester map) → off-track catch-up / elective demand
- Projected sections = min(ceil(tier-weighted demand ÷ target section capacity), max sections by qualified instructors). Never project a section with no qualified instructor
- Unmet demand (demand exceeding the instructor-capped sections) explicitly flagged per course/tier, never hidden
- Registrar can override a course's section count with a reason; overrides are audited and create a new projection version that the provisional solve pins

As a Registrar, I want demand-based section counts before enrollment opens, so that we open the right number of sections — failed repeats get seats first, and capacity shortfalls are visible decisions, not surprises.

## Acceptance criteria

- [ ] For a given snapshot + setup version, projection output per course shows: eligible students by tier, projected sections, instructor cap applied (yes/no), unmet demand by tier, and the assumption set used
- [ ] A student ineligible by prerequisite, level, or unit cap contributes zero demand to that course (verified with fixture data covering each gate, incl. a Freshman vs 300-level course and a CGPA-capped student)
- [ ] Tier ordering holds under scarcity: with seats for only one tier, failed repeats are served before on-plan, on-plan before catch-up
- [ ] Projected sections never exceed qualified-instructor availability; excess demand appears as unmet, not as extra sections
- [ ] Registrar override (+/− sections with mandatory reason) creates a new projection version recorded in the audit ledger; prior versions remain readable

## Blocked by

Tickets 1 (walking skeleton) and 2 (one-time setup master data).

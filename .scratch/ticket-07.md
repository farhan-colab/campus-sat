## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Schedule options with impact reports: after Snapshot 2 re-optimisation, the Registrar compares 2–3 named weight-profile options, each explained by solver-computed impact numbers.

- Named weight profiles configured per institute (e.g. Least Student Disruption, Faculty-Friendly, Balanced); each profile is a separate solver pass over the same Snapshot 2 inputs
- Options presented side-by-side in the structured UI; Registrar can view each option's full assignment (rooms, faculty, patterns)
- Per-option impact report, computed by the solver kernel (never authored prose): hard violations or infeasibility diagnostic; student clashes created/resolved incl. override exceptions resolved vs unresolved; students/faculty/rooms affected; faculty preference violations; instructor contact-hour overloads itemised; room utilisation by building/campus; drift vs provisional (sections moved, students affected); unmet demand carried from projection
- If Phase 1 time-to-optimal measurements show multiple passes impractical at pilot scale, ship 1 profile behind the same interface so additional profiles add later without model change

As a Registrar, I want trade-offs made explicit with verified numbers, so that picking an option is a defensible decision rather than a guess.

## Acceptance criteria

- [ ] At least two distinct named profiles can be run against the same snapshot and compared side-by-side (or one profile ships with a documented measurement-based decision, behind the same comparison interface)
- [ ] Each option's impact report numbers are derived from the solver output/diff — a test fixture with a known clash fix shows the exact clash count decrease, affected-student count, and any overload hours
- [ ] An infeasible profile option shows its diagnostic in place, without blocking comparison of feasible options
- [ ] Utilisation figures break down by building/campus and reconcile with the option's room assignments
- [ ] Impact reports are persisted with the option version so the approval in the next ticket references immutable numbers

## Blocked by

Ticket 6 (Snapshot 2 re-optimisation with drift + exceptions).

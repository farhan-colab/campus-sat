## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Acceptance replay: prove Phase 1 on a real completed term at the pilot institute, measured against their manual scheduling process, and produce the measurement report that sets Phase 2 production time budgets.

- Replay pipeline: load one real completed term's PeopleSoft data (via IB adapter or faithful extract) as Snapshot 1 equivalent inputs; run projection → provisional solve → (simulated or real) enrolment snapshot → re-optimisation → options → approval → export (fake IB) end-to-end
- Measure against the institute's manual baseline on the five acceptance criteria:
  1. Zero hard-constraint violations in solver output (Registrar-override exceptions reported separately)
  2. Section counts match tiered demand, unmet demand explicitly listed
  3. Instructor contact hours within limits or overloads flagged — zero silent overloads
  4. Registrar effort: solver wall-clock + review effort vs. manual days/weeks baseline
  5. Final schedule accepted with no manual edits, or every manual edit logged as a solver gap
- Publish the Phase 1 measurement report: time-to-optimal per dataset/config, quality metrics per weight profile, manual-vs-system comparison table, and the solver-gap log
- Derive recommended Phase 2 production time budgets (per institute scale) from the measurements — budgets are configuration, not code
- Synthetic data remains for automated tests only; this replay uses real institute data. UniTime is not a benchmark

As a pilot institute Registrar, I want go-live decided on objective evidence from my own term, not on demos or synthetic data.

## Acceptance criteria

- [ ] A real completed term is replayed end-to-end and the five acceptance criteria are each measured and reported pass/fail with evidence
- [ ] Any manual edit the Registrar makes to the solver's final schedule is captured in a solver-gap log with a severity classification
- [ ] Measurement report includes time-to-optimal distributions per job/config and a concrete Phase 2 budget recommendation per institute scale
- [ ] Registrar effort comparison (hours, system vs manual baseline) is quantified from the replay, not estimated
- [ ] Go/no-go recommendation for pilot sign-off is recorded against the acceptance criteria, with remaining gaps owned as follow-up tickets

## Blocked by

Tickets 8 (final approval, export, rollback) and 9 (constraint configurability hardening).

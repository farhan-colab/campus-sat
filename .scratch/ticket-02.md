## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

One-time setup master data the Registrar maintains in the application and that every later computation pins to a published setup version.

- Resource partitions: building↔campus, building↔programmes, room↔allowed course types/departments (e.g. Chemistry labs → Chemistry only; computer labs → IT/CS only)
- Study-plan level→semester→course maps per programme (where not fully available from PeopleSoft), with completeness validation
- Faculty data where absent in PeopleSoft: course qualifications, availability/blackouts, time preferences, semester contact-hour limits; component hour-weighting rules
- Structured web UI with validation on entry (capacity ≥ 0, faculty qualified for ≥1 course, no orphan partitions, references resolve, study-plan covers all levels)
- CSV bulk import as a secondary path under identical validation, with row-level errors surfaced; invalid rows rejected, never partially silently loaded
- PeopleSoft-fetched values pre-filled where available; Registrar edits/adds the rest
- Publishing creates an immutable, audited setup version; edits create a new version (who/when/old→new)

As a Registrar, I want stable relationships set up once and validated before first use, so that setup errors surface immediately instead of poisoning solves, and later terms need only delta edits.

## Acceptance criteria

- [ ] Registrar can create/edit partitions, study-plan maps, and faculty data in the UI; invalid entries (negative capacity, orphan room, unqualified faculty with no course, incomplete study plan) are rejected with reasons before saving
- [ ] CSV import applies the same validation, reports per-row errors, and loads only valid rows
- [ ] Publishing produces an immutable setup version; subsequent edits create a new version without mutating the published one
- [ ] Every setup change is in the audit ledger (actor, timestamp, before/after)
- [ ] Downstream tickets can reference a setup version ID (projection/solver pin it)

## Blocked by

Ticket 1 (walking skeleton: snapshot ingestion + shell).

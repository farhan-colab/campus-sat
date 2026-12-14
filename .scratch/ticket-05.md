## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Provisional approval and PeopleSoft provisional export: the Registrar approves the provisional timetable in the UI, and classes are created in PeopleSoft with real meeting patterns so students enrol against published times.

- Approval screen shows the provisional schedule from a completed solve job (sections, rooms, faculty, meeting patterns, seat capacities from projection)
- Registrar approval is recorded (who/when) and is a precondition for any PeopleSoft write — nothing exports unapproved
- Provisional export via IB adapter (fake in dev): creates classes/sections with provisional meeting patterns and projected seat capacities, as an idempotent per-section upsert keyed by (Term, Course, Section)
- Pre-export re-validation: touched PeopleSoft records are re-read; divergence from the snapshot aborts the export and marks the schedule version stale (forces a fresh snapshot)
- Reconciliation report per export batch: applied / already-applied / failed (IB error reason) / diverged-skipped; partial failures always visible, no blind auto-retry
- Export batch recorded in the audit ledger (batch ID, schedule version, approver, per-section outcomes)

As a Registrar, I want my approved provisional times published to PeopleSoft before enrollment, so that students pick sections against a real pattern and PeopleSoft clash-blocking works from day one.

## Acceptance criteria

- [ ] No PeopleSoft write occurs without a recorded Registrar approval of the exact schedule version being exported
- [ ] Re-running the same export batch is a no-op for already-applied sections (idempotency verified against the fake adapter)
- [ ] A simulated mid-batch failure produces a reconciliation report listing applied vs failed sections with reasons; failed sections are not silently retried
- [ ] Simulated PeopleSoft-side divergence between snapshot and export aborts the batch before any write, with a clear stale-version message
- [ ] Approval + export batch are fully reconstructible from the audit ledger

## Blocked by

Ticket 4 (solver harness + provisional solve job).

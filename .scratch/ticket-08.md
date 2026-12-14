## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Final approval, export, and rollback: the Registrar's chosen option becomes the schedule of record in PeopleSoft, and any mistake can be undone cleanly.

- Registrar picks one option and approves it; approval records {approver, timestamp, option version, impact report ID} and gates the export (nothing exports unapproved)
- Final export to PeopleSoft via IB adapter (fake in dev) as a versioned, idempotent per-section batch keyed by (Term, Course, Section), with pre-export re-validation (divergence aborts, forces fresh snapshot)
- Reconciliation report per batch: applied / already-applied / failed (IB error reason) / diverged-skipped; partial failures always visible, no blind auto-retry; re-running the batch is a no-op for applied sections
- Every change is a versioned proposal {base version, proposed version, diff, impact report, requestedBy, approvedBy, status}; rollback = a new proposal superseding with the predecessor version + fresh approval + fresh export batch
- Append-only audit ledger covers the full chain: setup edits, projection overrides, solve jobs, approvals, exports, rollbacks — any decision reconstructible end-to-end

As a Registrar, I want the final schedule in PeopleSoft to be exactly the option I approved — and reversible if reality changes.

## Acceptance criteria

- [ ] Export cannot start without a recorded approval referencing the exact option version and its immutable impact report
- [ ] Idempotent re-export verified: second run of the same batch reports already-applied for every section and changes nothing in PeopleSoft
- [ ] Mid-batch failure scenario yields a reconciliation report with per-section outcomes and reasons; Registrar can safely re-run after fixing the cause
- [ ] Rollback of an approved+exported version produces a new proposal + approval + export restoring the predecessor pattern in PeopleSoft, with the full chain in the audit ledger
- [ ] Audit ledger query reconstructs, for any section, the complete history: projection → provisional → approval → final export (and any rollback)

## Blocked by

Ticket 7 (schedule options + impact reports).

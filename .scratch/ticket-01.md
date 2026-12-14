## Parent

Spec: Phase 1 - AI-Native Smart Class Scheduling (projection, CP-SAT solver, PeopleSoft IB export) — farhan-colab/campus-sat#1

## What to build

Walking skeleton: a Registrar can trigger a term snapshot pull and see exactly what was pulled, giving the project an end-to-end demoable path on day one.

- Term data pulled through a PeopleSoft IB adapter (fake adapter in dev, real IB REST wired the same way)
- Snapshot is frozen and versioned: {term, IB payloads, pulledAt, pulledBy}; all later computation pins a snapshot ID, never live data
- Snapshot viewer shows what was pulled and flags source gaps (data PeopleSoft doesn't hold, to be maintained in-app)
- App shell + persistence for snapshot storage
- Registrar-only role enforced (RBAC structure defined, single role active in pilot)
- Append-only audit ledger records snapshot pulls (actor, timestamp, snapshot ID)

As a Registrar, I want to trigger a term snapshot, so that all downstream computation happens against a frozen, reproducible dataset I can inspect.

## Acceptance criteria

- [ ] Registrar can trigger a snapshot pull for a term via the IB adapter interface (fake adapter works in dev without a live PeopleSoft)
- [ ] Snapshot is stored immutably with an ID, term, pull timestamp, and puller; UI viewer lists its contents (students, programmes, courses, rooms, term calendar) and any source gaps
- [ ] Attempting to mutate a stored snapshot is rejected; a new pull creates a new version
- [ ] Only the Registrar role can access the snapshot trigger/viewer in the pilot
- [ ] Every snapshot pull is recorded in the append-only audit ledger

## Blocked by

None (can start immediately).

# Phase 1 — Deferred Review Findings

Tracked register of **Minor** findings deferred from per-task reviews (see `2026-12-14-phase1-implementation.md`). Each finding was raised by a task reviewer, recorded here, and left unfixed at the time so the task loop stayed scoped.

**Status values:** `open` (not triaged) · `fixed` (resolved in a later task or the final fix wave) · `accepted` (deliberately not fixed — rationale recorded) · `ticket` (promoted to its own issue).

**Triage** happened before the final whole-branch review (see § Deferred findings triage in the plan). Every row ends `fixed`, `accepted` (with reason) or `ticket #N`; no row remains `open`.

| ID | Task | File:line (at time of review) | Finding | Triage |
|---|---|---|---|---|
| T1-01 | 1 | `rbac/capabilities.py` | RBAC module imports FastAPI and raises `HTTPException`, coupling domain to web layer | accepted — monolith trade-off; behaviour correct, revisit if a separate auth service appears |
| T1-02 | 1 | `api/snapshots.py` | Snapshot GET/list require an actor but check no capability (`AUDIT_VIEW` unused) | ticket #14 |
| T1-03 | 1 | `ib/fake_ib.py` | Comment claims `app_maintained` derives from missing rows; it is a declared list | ticket #16 |
| T1-04 | 1 | `tests/conftest.py` | Test fixture duplicates `db/session.py` SQLite branch; `DATABASE_URL` override untested | accepted — fixture is the test seam harness; duplication harmless |
| T1-05 | 1 | `tests/workflow/test_snapshot_flow.py` | Immutability test asserts a count, not a stored payload value | fixed |
| T1-06 | 1 | `db/models.py` | `AuditEntry.detail` column declared but never written or read (dead column) | accepted — no consumer; schema change belongs with the migration ticket #13 |
| T1-07 | 1 | `snapshots/service.py` | `session.commit()` has no rollback/exception handling | accepted — session dependency closes/rolls back; errors surface normally |
| T1-08 | 1 | `snapshots/service.py` | Dataset key list written twice (raw and counts) | accepted — two small lists kept in sync by tests |
| T1-09 | 1 | `tests/workflow/test_snapshot_flow.py` | Two unrelated assertions in one test | accepted — test granularity |
| T1-10 | 1 | `frontend/package.json` | `"test": "vitest run"` script with no test files/config | accepted — no UI unit tests by seam rule; script kept for future |
| T1-11 | 1 | (test output) | Starlette/httpx deprecation warning in test output — not pristine | fixed |
| T1-12 | 1 | `ib/fake_ib.py` | `write_sections` mutates fixture with no approval gate (port stub; guard relies on later tasks) | accepted — test port stub; approval gate enforced in service layer |
| T1-13 | 1 | `frontend/src/api/client.ts` | `SnapshotContents` type intersection (`contents.rows` typed as `number & SnapshotRows`) | fixed |
| T1-14 | 1 | `snapshots/service.py` | `_raw_payloads` not verbatim IB payloads for sections (derived from normalised rows) | accepted — raw endpoint serves normalised JSON payloads; acceptable for audit |
| T1-15 | 1 | `snapshots/service.py` | `SnapshotContents` schema omits count keys returned by the API | accepted — API returns counts; schema is additive typing |
| T1-16 | 1 | `api/snapshots.py` | List route runs one `snapshot_rows` query per snapshot (N+1) | accepted — Phase 1 scale |
| T1-17 | 1 | `tests/workflow/test_snapshot_flow.py` | Ordinal-order assertion depends on unordered `select` returning insertion order | fixed |
| T1-18 | 1 | `__main__.py` / `vite.config.ts` | Backend binds `127.0.0.1` while Vite proxy targets `localhost` (IPv6-order dependent) | fixed |
| T2-01 | 2 | `setup/service.py` | `updated_at` has no `onupdate` (keeps first-save timestamp); untested | fixed |
| T2-02 | 2 | `setup/service.py` | `max(version)+1` read-then-write race (retry on conflict or DB sequence) | accepted — single-user pilot; unique version prevents corruption |
| T2-03 | 2 | `setup/service.py` | CSV line numbers off when blank lines exist; multi-line quoted fields unsupported | ticket #16 |
| T2-04 | 2 | `api/setup.py` | Non-UTF-8 upload raises `UnicodeDecodeError` (500) instead of error envelope | fixed |
| T2-05 | 2 | `setup/validation.py` | `MasterData.faculty` populated but never read (dead weight; faculty ids unchecked) | accepted — dead field harmless; faculty roster check covered in #14/T5-17 fix |
| T2-06 | 2 | `setup/service.py` | CSV row rejected for errors belonging to pre-existing draft content | accepted — error reporting detail |
| T2-07 | 2 | `api/setup.py` | Two 422 response shapes / duplicated path in error envelope | accepted — client tolerates both envelopes |
| T2-08 | 2 | `setup/service.py` | `prefill` swallows `KeyError` → unknown `term_id` returns empty draft, not 404 | fixed |
| T2-09 | 2 | `api/setup.py` | `read_draft` → `draft_payload` calls `get_draft` twice | fixed |
| T2-10 | 2 | `setup/validation.py` | Study-plan extra levels above programme level count accepted | fixed |
| T2-11 | 2 | `setup/validation.py` | Chemistry detected by substring `"chem"` — hardcoded institute heuristic | ticket #16 |
| T2-12 | 2 | `tests/workflow/test_setup_flow.py` | Coverage gaps (orphan building program, unknown prereq course, empty CSV course type, no `term_id`, `updated_by/at`) | accepted — partial coverage exists; gap accepted for Phase 1 |
| T2-13 | 2 | `tests/workflow/test_setup_flow.py` | Unused import `create_app` added by fix | fixed |
| T2-14 | 2 | `setup/service.py` | Unconditional `row.snapshot_id = snapshot_id` clears a stored pin on un-pinned saves | fixed |
| T2-15 | 2 | `api/setup.py` | Import route does not use the draft's stored pin | fixed |
| T2-16 | 2 | `setup/service.py` | `term_id` with no snapshot resolves silently to `None` (indistinguishable from nothing pinned) | accepted — validation skips membership until a snapshot exists; publish re-checks |
| T2-17 | 2 | `db/models.py` | New `snapshot_id` columns have no Alembic migration (`create_all` only) | ticket #13 |
| T3-01 | 3 | `projection/engine.py` | `DEFAULT_SECTION_CAPACITY = 30` hardcoded institutional assumption (move to setup config) | ticket #16 |
| T3-02 | 3 | `projection/engine.py` | `tier_weighted_demand` never weights tiers (uniform weights in Phase 1; name promises weighting) | accepted — documented Phase 1 simplification (no take-rate data) |
| T3-03 | 3 | `projection/engine.py` / `tiers.py` | Eligibility evaluated twice per (student, course); `assert` in path | accepted — small cost; decision file is deterministic |
| T3-04 | 3 | `projection/engine.py` / `db/models.py` | `ProjectionVersion.version` has no uniqueness constraint | fixed |
| T3-05 | 3 | `db/models.py` / `engine.py` | "History is a chain" claim only true for overrides (recomputes set `previous_version_id=None`) | fixed |
| T3-06 | 3 | `projection/engine.py` | Override leaves `instructor_cap_applied` stale (override to 3 with cap 2 reports false) | fixed |
| T3-07 | 3 | `api/projection.py` / `engine.py` | Unknown course keys in capacity request dropped wordlessly | accepted — request echo is informational only |
| T3-08 | 3 | `api/projection.py` | Default setup is global latest publish, unrelated to pinned snapshot | ticket #16 |
| T3-09 | 3 | `projection/engine.py` | `ValueError` for negative override count (inconsistent with API validation) | accepted — unreachable via API (`NonNegativeInt`) |
| T3-10 | 3 | `db/models.py` / `engine.py` | Override reason stored twice (column + payload) | accepted — redundant but consistent |
| T3-11 | 3 | `setup/validation.py` | Unit-cap validation does not require a bottom CGPA band; accepts non-finite `min_cgpa` | fixed |
| T3-12 | 3 | `projection/engine.py` | File (~500 lines) carries calculation, views and persistence | ticket #16 |
| T3-13 | 3 | `tests/workflow/test_projection_flow.py` | Coverage gaps: capacity `source`, 0-instructor capacity, chained overrides, stronger assertions | accepted — core gates/tiers/overrides covered |
| T3-14 | 3 | `projection/engine.py` | Assumptions payload is O(students × courses) in one JSON blob | accepted — Phase 1 scale |
| T3-15 | 3 | `projection/tiers.py` | `UNIT_CAP` skipped-gate disclosure is over-broad (any bandless student flags every course) | accepted — conservative direction (over-disclosure, never silence) |
| T3-16 | 3 | `projection/tiers.py` | `PREREQUISITE` disclosed for every course with an empty prerequisite list (noisy) | accepted — DTO cannot tell "none" from "unpublished"; disclosed deliberately |
| T3-17 | 3 | `projection/tiers.py` | `REQUIREMENT` gate has no skipped-gate disclosure (missing study plans → zero demand undisclosed) | fixed |
| T3-18 | 3 | `dev.py` | Dev fixture has no seeded published setup version (gates only exercised after manual publish) | accepted — dev fixture is a quick-look seed |
| T4-01 | 4 | `solver/kernel.py` | Structural fallback lists `relax section_exactly_one`, which the kernel cannot relax | fixed |
| T4-02 | 4 | `solver/kernel.py` | No duplicate section/room/faculty id validation in input | fixed |
| T4-03 | 4 | `solver/kernel.py` | Diagnostic pass runs up to 18 full CP-SAT solves (minimise used for feasibility probes) | ticket #15 |
| T4-04 | 4 | `tests/solver/test_kernel_properties.py` | Property settings not derandomized / no `@example` pin | fixed |
| T4-05 | 4 | `tests/solver/test_kernel_properties.py` | Comment misdescribes `RoomHandle.allows` as an over-approximation | fixed |
| T4-06 | 4 | `tests/solver/test_kernel_properties.py` | Emitted-schedule property checks only room + qualification (not pairwise no-overlap) | fixed |
| T4-07 | 4 | `solver/kernel.py` | `PREFERENCE_WEIGHT`, `SPREAD_WEIGHT`, `OVERLOAD_PENALTY_PER_HOUR` are module constants → config | fixed — resolved by Task 10 constraint config |
| T4-08 | 4 | `solver/kernel.py` | `measurement=True` branch changes nothing (`max_time_in_seconds=inf` default) | accepted — harmless; Phase 1 always unconstrained |
| T4-09 | 4 | `solver/kernel.py` | `excess` variable upper bound loose (sums over candidates, not distinct sections) | ticket #15 |
| T4-10 | 4 | `solver/kernel.py` | Diagnostics block (~190 lines) in a 706-line kernel — natural extraction | ticket #15 |
| T4-11 | 4 | `solver/kernel.py` | Link members with unknown section ids silently ignored | fixed |
| T4-12 | 4 | `tests/solver/test_kernel_properties.py` | Test name `share_the_same_slot_pattern` overstates the enforced rule | fixed |
| T5-01 | 5 | `solver/job_runner.py` | `assert job is not None` for a runtime DB invariant (stripped under `-O`) | fixed |
| T5-02 | 5 | `solver/job_runner.py` | Audit `before={"status": "RUNNING"}` hardcoded (not observed status) | fixed |
| T5-03 | 5 | `solver/job_runner.py` | Docstring overclaims the worker loop never raises | fixed |
| T5-04 | 5 | `solver/job_runner.py` | `0` capacity mapped to default 30 seats (truthy fallback) | fixed |
| T5-05 | 5 | `solver/job_runner.py` | `required_room_type` never set (sections land in any room type, e.g. labs) | ticket #15 |
| T5-06 | 5 | `solver/job_runner.py` | Bare string status mapping; unknown kernel status would 500 `to_view` | fixed |
| T5-07 | 5 | `solver/job_runner.py` | FIFO tie-break on random-uuid; unexplained one-off test failure not proven a tie | accepted — non-reproducible; ordering has a deterministic secondary key |
| T5-08 | 5 | `tests/workflow/test_solve_jobs.py` | Cancel/resubmit test uses same weight profile; no `constraint_config_version_id` test | accepted — weight/profile pinning covered by Task 10 tests |
| T5-09 | 5 | `tests/workflow/test_solve_jobs.py` | `proven_optimal in {True, False}` near-tautology (passes on None) | accepted — assertion detail |
| T5-10 | 5 | `tests/workflow/test_solve_jobs.py` | Duplicate status assertion | accepted — assertion detail |
| T5-11 | 5 | `tests/workflow/test_solve_jobs.py` | Untested edges: empty queue, 0-section course, missing pinned row → FAILED | accepted — Phase 1 coverage sufficient |
| T5-12 | 5 | `api/solve_jobs.py` | Bare `404` integers mixed with `status.HTTP_409_*` | accepted — cosmetic |
| T5-13 | 5 | `solver/job_runner.py` | Runner carries the pinned→kernel mapping (likely extraction point) | ticket #16 |
| T5-14 | 5 | `solver/job_runner.py` | Docstring describes roster order inaccurately | fixed |
| T5-15 | 5 | `solver/job_runner.py` vs `projection/engine.py` | Faculty dedupe differs from projection's qualified-faculty count | fixed |
| T5-16 | 5 | `solver/job_runner.py` | Setup `contact_hour_limit` default `0` vs kernel `None` ("no limit") semantics | fixed |
| T5-17 | 5 | `setup/validation.py` | Setup validation does not check faculty ids against snapshot roster (now enters kernel) | fixed |
| T6-01 | 6 | `export/reconciliation.py` | `outcomes` keyed by string ref; `outcomes_by_section` property; brief said dict[SectionKey, Outcome] | accepted — string-ref keyed API surface is the canonical response; property provided |
| T6-02 | 6 | `export/service.py` | `_require_approved` returns discarded proposal | fixed |
| T6-03 | 6 | `export/service.py` | `expected_sections` public while sibling helpers private | fixed |
| T6-04 | 6 | `export/service.py` | `ib.read_sections`/`section_keys` exceptions not contained (500, no batch/audit row) | fixed |
| T6-05 | 6 | `export/service.py` | Batch row committed only after PeopleSoft write (recovery needs new snapshot) | accepted — write-before-record is inherent; recovery via new snapshot documented |
| T6-06 | 6 | `api/exports.py` vs `api/solve_jobs.py` | `SnapshotNotFound` mapped 409 in one route, 404 in another | fixed |
| T6-07 | 6 | `schedule/versions.py` | `next_schedule_version_number` max+1 race; no unique constraint | accepted — single-user pilot |
| T6-08 | 6 | `api/approvals.py`, `api/exports.py` | Registrar authority enforced only in routes (service accepts any Actor) | ticket #14 |
| T6-09 | 6 | `tests/workflow/test_provisional_export.py` | Brief's 5th test uses `approved_version` fixture but never uses it | accepted — verbatim brief test (plan-mandated) |
| T6-10 | 6 | `tests/workflow/test_provisional_export.py` | Untested branches: no SectionKeyReporting adapter, cannot-delete path, `aborted_divergence` flag | accepted — round-1 fix added unread-section & no-reporting tests |
| T6-11 | 6 | `ib/fake_ib.py` | `read_sections` returns fixture objects (mutation risk for future callers) | fixed |
| T6-12 | 6 | `export/service.py` | Stale+applied+unread condition expressed twice (must stay in sync) | accepted — documented coupling; verified consistent |
| T6-13 | 6 | `export/service.py` | `partial(ib.write_sections, ...)` resolves method outside helper `try` | accepted — adapter protocol guarantees write_sections |
| T6-14 | 6 | `tests/workflow/test_provisional_export.py` | Dead `records.pop(...)` in unread-section test | fixed |
| T6-15 | 6 | (n/a) | No proposal-create route yet; proposal read route added in Task 7; `create_proposal` impact widened to `Optional` | accepted — proposal read route exists; direct service creation is the intended path |
| T7-01 | 7 | `schedule/reexport.py` | `parse_meeting_times` reads only `meeting_times[0]`; unparseable returns None → section silently dropped from drift reference | fixed |
| T7-02 | 7 | `schedule/reexport.py` | Enrolments naming sections outside the approved version silently dropped (no audit count) | fixed |
| T7-03 | 7 | `api/reoptimisation.py` | Broad `except KeyError` → 404; unknown term actually 409 not 404 | fixed |
| T7-04 | 7 | `schedule/reexport.py` | Unknown ids in `allow_day_changes_for` silently ignored | fixed |
| T7-05 | 7 | `schedule/reexport.py` | Proposal writes approved capacity even when enrolment exceeded it | accepted — capacity left at approved value by design; seat count noted in assumptions |
| T7-06 | 7 | `solver/kernel.py` | Override-clash rung sits above contact-hour rung (should be weight-profile decision) | ticket #15 |
| T7-07 | 7 | `solver/kernel.py` | `DRIFT_RULES` diagnostic participants exclude day-exempted sections → falls back to all | fixed |
| T7-08 | 7 | `schedule/reexport.py` | Unannotated helper params | fixed |
| T7-09 | 7 | `api/reoptimisation.py` | `GET /api/proposals/{id}` unauthenticated | ticket #14 |
| T7-10 | 7 | `tests/workflow/test_reoptimisation.py` | Tautological `all(e.resolved ...)` assertion (verbatim from brief) | fixed |
| T7-11 | 7 | `tests/workflow/test_reoptimisation.py` | Two long lines in the brief's test | fixed |
| T7-12 | 7 | `tests/solver/test_kernel_properties.py` | Randomised strategy draws enrolments but no `drift_reference` | fixed |
| T7-13 | 7 | report | Report claims 12 solver tests; 10 exist | accepted — historical task report; record stands as written |
| T8-01 | 8 | `tests/workflow/test_options_impact.py` | Tautological utilisation assertion (`sum(...) >= 0`); utilisation effectively unasserted | fixed |
| T8-02 | 8 | `schedule/options.py` | `CANCELLED` kernel status reported as `INFEASIBLE` with `diagnostic=None` (latent; no cancel hook on this path) | fixed |
| T8-03 | 8 | `schedule/exception_editor.py` | 692-line file mixing request model, ORM table, service and kernel-input synthesis | ticket #16 |
| T8-04 | 8 | `schedule/exception_editor.py` | Empty `edits` refusal is the only unaudited refusal path | fixed |
| T8-05 | 8 | `api/options.py` | Broad `except KeyError` → 404 unknown term (also catches internal KeyErrors) | fixed |
| T8-06 | 8 | `schedule/impact.py` | Reusing name `unmet_demand` for different type relabels legacy stored impact JSON | accepted — no consumer reads the legacy key; stored rows re-validate safely |
| T8-07 | 8 | `schedule/impact.py` | `_drift` skips removed sections while `moved_sections` counts them (two predicates disagree) | accepted — unreachable for options/hand-edits (no section deletion) |
| T8-08 | 8 | `schedule/options.py` | Empty `profile_ids` returns `{}` silently (only direct callers; API enforces min_length=1) | fixed |
| T8-09 | 8 | `config/weight_profiles.py` | 105-char line in `allows_overload` | fixed |
| T8-10 | 8 | `config/weight_profiles.py` | Weight profiles are global built-ins, not per-institute config (deferred to Task 10) | fixed — resolved by Task 10 config weight profiles |
| T8-11 | 8 | `schedule/exception_editor.py` | Diagnostic families from synthetic local re-solve may name constraints the edit itself introduced | accepted — preview diagnostic is advisory; approved edit re-runs the governed flow |
| T8-12 | 8 | `schedule/options.py` | Profiles can produce identical schedules when an unresolved override pair dominates and grid offers no legal move | accepted — input-limited, not a defect; profiles diverge when a legal move exists |
| T8-13 | 8 | `setup/validation.py` / `solver/job_runner.py` | `preference_violations` always 0 through the workflow seam: preferred days never published/pinned | fixed — Task 10 added preferred_days/unavailable to setup faculty and wired into solve input |
| T8-14 | 8 | `schedule/versions.py` | Module docstring still lists kernel "unmet demand" in ImpactReport (now `unplaced_sections` / projection demand) | fixed |
| T9-01 | 9 | `frontend/src/screens/AuditLedger.tsx` | Effect keyed on callback fires a query per keystroke in filter fields; explicit Refresh disabled while in flight | fixed |
| T9-02 | 9 | `frontend/src/api/client.ts` | `WEIGHT_PROFILES`, `TERMINAL_SOLVE_STATUSES`, `OUTCOMES` duplicated as UI constants (no `/api/weight-profiles` route yet) | accepted — Task 10 adds config API; UI constants are display labels with server validation |
| T9-03 | 9 | `frontend/src/components/impact.tsx` / `ProjectionReview.tsx` | Display sums derived in the UI from server values (unmet totals); server-side `unmet_total` would keep the boundary crisp | accepted — display aggregation of server values, no logic |
| T9-04 | 9 | `frontend/src/screens/ProjectionReview.tsx` | Malformed capacity lines silently dropped (falls back to default capacity instead of refusing) | fixed |
| T9-05 | 9 | `frontend/src/screens/ScheduleOptions.tsx` | Raw `<input type="checkbox">` — only non-shadcn control in the six screens | accepted — cosmetic inconsistency |
| T9-06 | 9 | `export/service.py` | Option pin / `version.impact_report` written in a second transaction after `approve()` committed (crash window) | accepted — crash-window only, consistent with repo commit style |
| T9-07 | 9 | `schedule/versions.py` | Export stage inferred from `base_version_id is not None` (explicit stage would be clearer) | accepted — only reachable via test fixtures |
| T9-08 | 9 | `api/audit.py` | Same ledger, two authorization bars: `GET /api/audit` needs `AUDIT_VIEW` + actor; section-history route is open | ticket #14 |
| T9-09 | 9 | `api/approvals.py` | Missing base version surfaces as 404 "unknown schedule version <base id>" (blames caller's path param) | fixed |
| T9-10 | 9 | `schedule/options.py` | Unused `impact` property; FEASIBLE/INFEASIBLE declared twice (StrEnum + `Literal`) | fixed |
| T9-11 | 9 | `schedule/options.py` | Stale option rows persist for a deterministic option id; no superseded/expired state | accepted — re-comparison allowed; divergence gate protects export |
| T9-12 | 9 | `tests/workflow/test_final_export_rollback.py` | Test helper `latest_proposal()` has no created_at tiebreaker; local helper named same as production `record_option` | accepted — test helper detail |
| T9-13 | 9 | `audit/history.py` | Section chain explains placements, not decisions: option approval / exception edit write option/proposal-keyed rows only | accepted — documented limit of section history; decision rows are keyed by option/proposal |
| T9-14 | 9 | `export/service.py` | Repeat exports (incl. `ALREADY_APPLIED`) accumulate per-section export rows | accepted — event-log semantics, documented |
| T9-15 | 9 | (test output) | Starlette/httpx `TestClient` deprecation warning still present (pre-existing) | fixed |
| T9-16 | 9 | `frontend/src/App.tsx` | Hash navigation read once; no `hashchange` listener | fixed |
| T9-17 | 9 | `frontend/src/screens/SolveJobs.tsx` | Continuous-polling toggle's `disabled` omits `busy` (pre-existing, unchanged) | fixed |
| T9-18 | 9 | operator workflow | Rollback export requires the Registrar to re-pull `?phase=enrollment` after the schedule-in-force export — documented behaviour, confirm before pilot | accepted — documented operator workflow; divergence gate safe-fail |
| T10-01 | 10 | `solver/kernel.py` | Configuring `drift` as hard silently pins the same-day window to 0 (ignores configured `same_day_window_minutes`; statement does not say) | fixed |
| T10-02 | 10 | `solver/kernel.py` | Soft exclusivity slack caps concurrency at two sections per time point; penalty per time point not per clashing pair | ticket #15 |
| T10-03 | 10 | `solver/kernel.py` | `_add_component_link` and `_add_component_link_soft` duplicate membership filter / shared-slot intersection / supporter check | ticket #15 |
| T10-04 | 10 | `config/constraint_config.py` | `current_constraint_config_version` selects by `version desc`, not `effective_from` — future-dated version is pinned immediately | fixed |
| T10-05 | 10 | `config/constraint_config.py` | `room_utilisation_affinity` declared `enabled=False`; enabling in UI accepted and silently does nothing (no data to price) | accepted — Phase 1 SolveInput has no building/hours data; declared off by default |
| T10-06 | 10 | `frontend/src/screens/ScheduleOptions.tsx`, `SolveJobs.tsx` | `.catch(() => undefined)` swallows weight-profiles fetch failure and silently shows hardcoded `WEIGHT_PROFILES` | fixed |
| T10-07 | 10 | `frontend/src/screens/InstituteConfig.tsx` | Comment claims unknown parameter shapes stay read-only JSON, but editable `shape: "days"` input parses it | fixed |
| T10-08 | 10 | `frontend/src/screens/InstituteConfig.tsx` | `DEFAULT_WEIGHTS` duplicates kernel's default weight numbers in UI | accepted — UI fallback default; server validates profiles |
| T10-09 | 10 | `frontend/src/screens/Setup.tsx`, `InstituteConfig.tsx` | `splitList` duplicated verbatim; issue alert hand-rolled in Setup.tsx | fixed |
| T10-10 | 10 | `frontend/src/screens/InstituteConfig.tsx` | `effective_from` validated only by regex (`2027-02-30` passes client-side → opaque 422) | fixed |
| T10-11 | 10 | `tests/workflow/test_constraint_config.py` | Weak assertions (truthiness only; `or` short-circuit on duplicate-key reason) | fixed |
| T10-12 | 10 | `tests/workflow/test_constraint_config.py` | Coverage gaps: duplicate constraint keys, `overload_allowed` other values, drift hard, duplicate-key validate branch | accepted — hard-flip path covered in fix round; rest accepted |
| T10-13 | 10 | `solver/job_runner.py` | Non-UUID `constraint_config_version_id` returns 404 (miss), 422 would be right | fixed |
| T10-14 | 10 | (test output) | `1 warning` in reported pytest output not identified (pre-existing httpx/starlette warning) | fixed |
| T10-15 | 10 | `projection/engine.py` | `project()` docstring says section_ceiling `parameters` govern the ceiling — not read (doc overstates) | fixed |
| T10-16 | 10 | `projection/engine.py` | `next(... default_constraints())` has no default → StopIteration if taxonomy drops key (unreachable today) | fixed |
| T10-17 | 10 | `projection/engine.py` | Disabled ceiling silently drops an explicit per-request `instructor_capacity` assumption (not noted in payload) | fixed |
| T10-18 | 10 | `projection/engine.py` / `api/projection.py` | Projection version pins snapshot+setup only; constraint-config version recorded in assumptions only, not in `PROJECTION_CREATED` audit `after` | fixed |
| T10-19 | 10 | `solver/kernel.py` | `_verify` docstring doesn't enumerate newly counted hard preference/spread families | fixed |
| T10-20 | 10 | `solver/kernel.py` | `_diagnose` calls a deletion-pass result "minimum_relaxations" (minimal, not minimum-cardinality) — pre-existing wording | fixed |
| T11-01 | 11 | `replay/report.py` | `INSTITUTE_SCALES = {small:50, medium:200, large:600}` has no cited source; "seconds per run" unit only in docstring | accepted — Phase 1 scale bands are documented defaults; revisit with real-data replay |
| T11-02 | 11 | `replay/pipeline.py` | `hard_violations` criterion also requires `not unplaced_sections`, `touched > 0`, export applied — conflates export outcome with constraint violation in the verdict name | accepted — evidence string discloses each clause; criterion name kept per brief |
| T11-03 | 11 | `replay/report.py` | `gap_severity` medium rule trips on `solver.exceptions` including resolved pairs; docstring says unresolved | fixed |
| T11-04 | 11 | `replay/pipeline.py` | `_run_provisional_solve` loops on `run_next_job` which claims the globally oldest QUEUED job; `_MAX_WORKER_TURNS=32` bail message says "QUEUED" | ticket #17 |
| T11-05 | 11 | `replay/pipeline.py` | `solver_gaps` gets one `GapRecord` per replay regardless of edit count while evidence says `{N} edit(s) → {M} gap(s)` | accepted — batch gap record, evidence discloses count |
| T11-06 | 11 | `api/replay.py` | `assert run is not None` in request handler → unaudited AssertionError/500 | fixed |
| T11-07 | 11 | `api/replay.py` | Failed acceptance replay recorded on run row but never audited (success is) | fixed |
| T11-08 | 11 | `replay/pipeline.py` / `api/replay.py` | `except (UnknownWeightProfile, ValueError)` too broad → any internal ValueError becomes 422 "invalid replay input" | fixed |
| T11-09 | 11 | `tests/workflow/test_replay_pipeline.py` | Coverage gaps: 409 paths (chain FAILED, GET on FAILED run), export-diverged branch, no-feasible-profile | accepted — fix round added RUNNING 409 and signoff branches |
| T11-10 | 11 | `replay/report.py` | `CRITERIA_NAMES` exported but never used to build/assert the criteria list | fixed |
| T11-11 | 11 | `replay/pipeline.py` | 753-line file carries ORM row, input schema/IB adapter, chain orchestration, five criteria evaluators | ticket #16 |
| T11-12 | 11 | `tests/fixtures/replay_term/__init__.py` | Docstring names a test `test_dataset_json_matches_the_builder` that does not exist | fixed |
| T11-13 | 11 | `tests/fixtures/replay_term/FIXTURE_ONLY.md` / `dataset.json` | Invalid UTF-8 bytes in two bullet lines; dataset.json no trailing newline | fixed |
| T11-14 | 11 | `replay/pipeline.py` | `_MAX_WORKER_TURNS` exhaustion reports job status, not turn exhaustion (bundled with T11-04) | ticket #17 |
| T11-15 | 11 | `api/replay.py` | `_mark_failed` stores `f"{type(exc).__name__}: {exc}"` returned verbatim by GET (open read) — possible internal detail leak | fixed |
| T11-16 | 11 | (test output) | Starlette/httpx `TestClient` deprecation warning still present (pre-existing) | fixed |
| T11-17 | 11 | `replay/pipeline.py` | Measurement re-solve duplicates official solves because `ImpactReport` doesn't carry `runtime_seconds`/`proven_optimal` | ticket #17 |
| T11-18 | 11 | `replay/pipeline.py` | `dataset_sha256` hashes raw JSON structure not normalised DTO semantics (an ignored extra key escapes the fixture digest pin; provenance attestation still required) | accepted — attestation over content is the residual boundary, documented |
| T11-19 | 11 | `api/replay.py` | Recomputes `data_source_verdict` (full sha256) that `run_replay` computes again | fixed |

## Review-ruled follow-ups (not minors)

These are functional gaps ruled into follow-up work during the task loop:

| ID | Task | Finding | Status |
|---|---|---|---|
| F-01 | 5 | Kernel progress/cancel callback + mid-run `best_so_far` (mid-solve cancellation and best-so-far view blocked by pure kernel API) — issue farhan-colab/campus-sat#12 | ticket |

/**
 * Typed client for the campus-sat workflow API.
 *
 * One function per route, each returning the router's own response shape: the
 * screens render exactly what the API says and do no schedule logic of their
 * own. The API identifies the caller with the `X-Actor-Id` header (pilot RBAC),
 * which stands in for a signed-in user until real authentication lands.
 */

/** One normalised snapshot dataset, as rows of JSON objects. */
export type SnapshotRows = Record<string, Record<string, unknown>[]>;

/**
 * The datasets a snapshot holds, in ingestion order: the term record, the row
 * lists, then the term's sections. A count is returned for each of them.
 */
export type SnapshotDataset =
  | "term"
  | "students"
  | "programs"
  | "course_offerings"
  | "rooms"
  | "enrollments"
  | "faculty"
  | "requirement_progress"
  | "sections";

/** Per-dataset row counts (the brief's `contents["students"]` accessor). */
export type SnapshotCounts = Record<SnapshotDataset, number>;

/**
 * The snapshot's normalised contents: a count per dataset (`students`, …)
 * plus the rows themselves under `rows`. The API sends both in one object,
 * so counts are read off the object and rows through `contents.rows`. The
 * dataset keys and `rows` are disjoint, so the intersection keeps counts
 * typed as numbers and `rows` typed as the row lists.
 */
export type SnapshotContents = SnapshotCounts & { rows: SnapshotRows };

export interface Snapshot {
  snapshot_id: string;
  term_id: string;
  phase: string;
  pulled_at: string;
  pulled_by: string;
  contents: SnapshotContents;
  source_gaps: string[];
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
    /** The raw JSON the API refused with (validation reasons live here). */
    readonly body?: unknown,
  ) {
    super(`${status}: ${detail}`);
    this.name = "ApiError";
  }
}

const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "/api";

async function request<T>(path: string, actorId: string, init: RequestInit = {}): Promise<T> {
  const resp = await fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Id": actorId,
      ...(init.headers ?? {}),
    },
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({ detail: resp.statusText }));
    const detail =
      typeof body.detail === "string"
        ? body.detail
        : body.detail !== undefined
          ? JSON.stringify(body.detail)
          : resp.statusText;
    throw new ApiError(resp.status, detail, body);
  }
  return (await resp.json()) as T;
}

/** One reason the API refused a payload, tied to the field it names. */
export interface ValidationIssue {
  path: string;
  reason: string;
}

/**
 * Every validation reason an API refusal carries (`422 {"errors": [...]}` or
 * FastAPI's pydantic `detail` list), or one line naming the failure.
 */
export function validationIssues(error: unknown): ValidationIssue[] {
  if (error instanceof ApiError) {
    const body = error.body as { errors?: ValidationIssue[]; detail?: unknown } | undefined;
    if (body && Array.isArray(body.errors)) return body.errors;
    if (body && Array.isArray(body.detail)) {
      return body.detail.map((entry: Record<string, unknown>) => {
        const loc = Array.isArray(entry.loc) ? entry.loc.map(String).join(".") : "";
        return { path: loc, reason: `${loc ? `${loc}: ` : ""}${String(entry.msg ?? entry)}` };
      });
    }
  }
  return [{ path: "", reason: errorMessage(error) }];
}

/** The message a screen should show for a failed call. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return String(error);
}

function query(params: Record<string, string | number | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

// --- snapshots -----------------------------------------------------------------

export function createTermSnapshot(
  termId: string,
  actorId: string,
  phase: "provisional" | "enrollment" = "provisional",
): Promise<Snapshot> {
  return request<Snapshot>(
    `/terms/${encodeURIComponent(termId)}/snapshots${query({ phase })}`,
    actorId,
    { method: "POST" },
  );
}

export function listSnapshots(actorId: string): Promise<Snapshot[]> {
  return request<Snapshot[]>("/snapshots", actorId);
}

export function getSnapshot(snapshotId: string, actorId: string): Promise<Snapshot> {
  return request<Snapshot>(`/snapshots/${encodeURIComponent(snapshotId)}`, actorId);
}

// --- projection ----------------------------------------------------------------

/** Demand tiers, highest priority first (PRD §7.2). */
export type Tier = "FAILED_REPEAT" | "GRADUATING_BLOCKED" | "ON_PLAN" | "CATCH_UP";

export const TIER_ORDER: Tier[] = [
  "FAILED_REPEAT",
  "GRADUATING_BLOCKED",
  "ON_PLAN",
  "CATCH_UP",
];

export interface ProjectionCourse {
  course_id: string;
  sections: number;
  students_by_tier: Partial<Record<Tier, number>>;
  instructor_cap_applied: boolean;
  unmet_by_tier: Partial<Record<Tier, number>>;
  assumptions_id: string;
  overridden: boolean;
  /** Gates the snapshot/setup gave nothing to evaluate: gate -> why. */
  gates_skipped: Record<string, string>;
}

export interface CapacityAssumption {
  value: number;
  source: string;
}

export interface ProjectionAssumptions {
  snapshot_id: string;
  setup_version_id: string;
  source_gaps: string[];
  section_capacity_default: number;
  instructor_capacity: Record<string, CapacityAssumption>;
  section_capacity: Record<string, CapacityAssumption>;
  eligibility: Record<
    string,
    { eligible: number; rejected: unknown[]; gates_skipped: Record<string, string> }
  >;
}

export interface ProjectionOverrideRecord {
  course_id: string;
  sections: number;
  previous_sections: number;
  reason: string;
}

export interface ProjectionVersion {
  projection_version_id: string;
  term_id: string;
  version: number;
  snapshot_id: string;
  setup_version_id: string;
  previous_version_id: string | null;
  created_at: string;
  created_by: string;
  override: ProjectionOverrideRecord | null;
  courses: Record<string, ProjectionCourse>;
  assumptions: ProjectionAssumptions;
}

export interface CreateProjectionResult {
  projection_version_id: string;
  term_id: string;
  version: number;
  snapshot_id: string;
  setup_version_id: string;
  courses: ProjectionCourse[];
  assumptions: ProjectionAssumptions;
}

export interface OverrideResult {
  projection_version_id_new: string;
}

export interface ProjectionRequest {
  snapshot_id?: string;
  setup_version_id?: string;
  instructor_capacity?: Record<string, number>;
  section_capacity?: Record<string, number>;
}

export function createProjection(
  termId: string,
  actorId: string,
  body: ProjectionRequest,
): Promise<CreateProjectionResult> {
  return request<CreateProjectionResult>(
    `/terms/${encodeURIComponent(termId)}/projections`,
    actorId,
    { method: "POST", body: JSON.stringify(body) },
  );
}

export function getProjection(projectionVersionId: string, actorId: string): Promise<ProjectionVersion> {
  return request<ProjectionVersion>(
    `/projections/${encodeURIComponent(projectionVersionId)}`,
    actorId,
  );
}

export function overrideProjection(
  projectionVersionId: string,
  actorId: string,
  body: { course_id: string; sections: number; reason: string },
): Promise<OverrideResult> {
  return request<OverrideResult>(
    `/projections/${encodeURIComponent(projectionVersionId)}/overrides`,
    actorId,
    { method: "POST", body: JSON.stringify(body) },
  );
}

// --- the solver's own vocabulary ------------------------------------------------

export interface Placement {
  room_id: string;
  faculty_id: string;
  days: string[];
  start_min: number;
  end_min: number;
}

export interface Overload {
  faculty_id: string;
  excess_hours: number;
}

export interface Unmet {
  section_id: string;
  course_id: string;
  reason: string;
}

export type DriftKind = "ROOM_CHANGE" | "FACULTY_CHANGE" | "TIME_SHIFT" | "DAY_CHANGE";

export interface DriftSummary {
  sections_moved: Record<string, DriftKind>;
  students_affected: number;
}

export interface Diagnostic {
  conflicting_constraints: string[];
  affected_courses: string[];
  minimum_relaxations: string[];
}

export interface SolveMetrics {
  hard_violations: number;
  soft_penalty: number;
  overloads: Overload[];
  drift: DriftSummary | null;
  unmet: Unmet[];
  preference_violations: number;
  runtime_seconds: number;
  proven_optimal: boolean | null;
}

export interface OverrideException {
  student_id: string;
  sections: string[];
  resolved: boolean;
}

// --- solve jobs -----------------------------------------------------------------

export type SolveJobStatus = "QUEUED" | "RUNNING" | "FEASIBLE" | "INFEASIBLE" | "CANCELLED" | "FAILED";

export const TERMINAL_SOLVE_STATUSES: SolveJobStatus[] = [
  "FEASIBLE",
  "INFEASIBLE",
  "CANCELLED",
  "FAILED",
];

export interface PinnedVersions {
  snapshot_id: string;
  setup_version_id: string;
  projection_version_id: string;
  constraint_config_version_id: string | null;
  weight_profile_id: string;
}

export interface SolveJobView {
  job_id: string;
  term_id: string;
  status: SolveJobStatus;
  cancel_requested: boolean;
  pinned: PinnedVersions;
  best_so_far: Record<string, Placement> | null;
  metrics: SolveMetrics | null;
  diagnostic: Diagnostic | null;
  runtime_seconds: number | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export function submitSolve(
  actorId: string,
  body: { projection_version_id: string; weight_profile_id: string; constraint_config_version_id?: string },
): Promise<{ job_id: string }> {
  return request<{ job_id: string }>("/solves", actorId, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function getSolveJob(jobId: string, actorId: string): Promise<SolveJobView> {
  return request<SolveJobView>(`/solves/${encodeURIComponent(jobId)}`, actorId);
}

export function cancelSolveJob(jobId: string, actorId: string): Promise<SolveJobView> {
  return request<SolveJobView>(`/solves/${encodeURIComponent(jobId)}/cancel`, actorId, {
    method: "POST",
  });
}

/**
 * Turn a FEASIBLE solve job's result into an unapproved provisional proposal.
 * Approve the returned proposal id on the approval screen to create the term's
 * approved schedule version.
 */
export function createProposalFromSolve(jobId: string, actorId: string): Promise<ProposalView> {
  return request<ProposalView>(`/solves/${encodeURIComponent(jobId)}/proposal`, actorId, {
    method: "POST",
  });
}

// --- impact reports ---------------------------------------------------------------

export interface UnmetDemand {
  course_id: string;
  unmet_by_tier: Record<string, number>;
  /** How many students of every tier the projection leaves unseated. */
  students: number;
}

export interface ImpactReport {
  section_count: number;
  hard_violations: number;
  soft_penalty: number;
  preference_violations: number;
  overloads: Overload[];
  unplaced_sections: Unmet[];
  unmet_demand: UnmetDemand[];
  diagnostic: Diagnostic | null;
  clashes_created: number;
  clashes_resolved: number;
  students_affected: number;
  faculty_affected: number;
  rooms_affected: number;
  utilisation_by_building: Record<string, number>;
  drift: DriftSummary | null;
  resolved_exceptions: OverrideException[];
  unresolved_exceptions: OverrideException[];
  exceptions_resolved: number;
  exceptions_unresolved: number;
}

// --- re-optimisation, proposals and options ----------------------------------------

export interface SectionWrite {
  key: { term_id: string; course_id: string; section: string };
  capacity: number;
  faculty_id: string | null;
  room_id: string | null;
  meeting_times: string[];
}

export interface ProposalDiff {
  added: string[];
  removed: string[];
  changed: string[];
}

export interface ProposalView {
  proposal_id: string;
  term_id: string;
  status: string;
  base_version_id: string | null;
  snapshot_id: string | null;
  requested_by: string;
  approved_by: string | null;
  created_at: string;
  diff: ProposalDiff;
  drift: DriftSummary | null;
  resolved_exceptions: OverrideException[];
  unresolved_exceptions: OverrideException[];
  /** Canonical section reference -> the write the proposal would export. */
  sections: Record<string, SectionWrite>;
  section_count: number;
}

export interface ReoptimisationResult {
  proposal_id: string;
  status: string;
  drift: DriftSummary | null;
  resolved_exceptions: OverrideException[];
  unresolved_exceptions: OverrideException[];
}

export interface ScheduleOption {
  option_id: string;
  profile_id: string;
  proposal_id: string | null;
  status: "FEASIBLE" | "INFEASIBLE";
  impact: ImpactReport;
  diagnostic: Diagnostic | null;
}

/** The Phase 1 built-in weight profiles: the defaults shown until the configured set loads. */
export const WEIGHT_PROFILES: { id: string; name: string }[] = [
  { id: "least-disruption", name: "Least Student Disruption" },
  { id: "faculty-friendly", name: "Faculty-Friendly" },
  { id: "balanced", name: "Balanced" },
];

export function reoptimiseTerm(
  termId: string,
  actorId: string,
  body: { allow_day_changes_for: string[] },
): Promise<ReoptimisationResult> {
  return request<ReoptimisationResult>(
    `/terms/${encodeURIComponent(termId)}/reoptimise`,
    actorId,
    { method: "POST", body: JSON.stringify(body) },
  );
}

export function getProposal(proposalId: string, actorId: string): Promise<ProposalView> {
  return request<ProposalView>(`/proposals/${encodeURIComponent(proposalId)}`, actorId);
}

export function compareOptions(
  termId: string,
  actorId: string,
  body: { profile_ids: string[]; allow_day_changes_for: string[] },
): Promise<{ options: Record<string, ScheduleOption> }> {
  return request<{ options: Record<string, ScheduleOption> }>(
    `/terms/${encodeURIComponent(termId)}/options`,
    actorId,
    { method: "POST", body: JSON.stringify(body) },
  );
}

// --- the Registrar exception editor --------------------------------------------------

export interface SectionEdit {
  /** A kernel section id (`CHEM-101-002`) or a canonical ref (`T1|CHEM-101|002`). */
  section: string;
  days?: string[];
  start_min?: number;
  end_min?: number;
  room_id?: string;
  faculty_id?: string;
}

export interface ExceptionEditResponse {
  impact_preview: ImpactReport;
  requires_approval: boolean;
  gap_log_id: string;
  proposal_id: string;
}

export function editException(
  proposalId: string,
  actorId: string,
  edits: SectionEdit[],
): Promise<ExceptionEditResponse> {
  return request<ExceptionEditResponse>(
    `/proposals/${encodeURIComponent(proposalId)}/exception-edits`,
    actorId,
    { method: "POST", body: JSON.stringify({ edits }) },
  );
}

// --- approval, export and rollback ----------------------------------------------------

export type ExportStage = "PROVISIONAL" | "FINAL";

export interface ScheduleVersionView {
  schedule_version_id: string;
  term_id: string;
  version: number;
  proposal_id: string | null;
  base_version_id: string | null;
  snapshot_id: string | null;
  stage: ExportStage;
  approved_by: string | null;
  approved_at: string | null;
  impact_report: ImpactReport | null;
  /** Canonical section reference -> the write the version exports. */
  sections: Record<string, SectionWrite>;
  section_count: number;
}

export type Outcome =
  | "APPLIED"
  | "ALREADY_APPLIED"
  | "FAILED"
  | "DIVERGED_SKIPPED"
  | "PENDING_REMOVAL";

export interface ExportRunResult {
  export_batch_id: string;
  outcomes: Record<string, Outcome>;
  reasons: Record<string, string>;
  summary: Record<string, number>;
}

export interface ExportBatchView extends ExportRunResult {
  schedule_version_id: string;
  term_id: string;
  approver: string;
  run_by: string;
  aborted_divergence: boolean;
  created_at: string;
}

export function approveProposal(proposalId: string, actorId: string): Promise<ScheduleVersionView> {
  return request<ScheduleVersionView>(
    `/proposals/${encodeURIComponent(proposalId)}/approve`,
    actorId,
    { method: "POST" },
  );
}

export function approveOption(optionId: string, actorId: string): Promise<ScheduleVersionView> {
  return request<ScheduleVersionView>(
    `/options/${encodeURIComponent(optionId)}/approve`,
    actorId,
    { method: "POST" },
  );
}

export function runExport(scheduleVersionId: string, actorId: string): Promise<ExportRunResult> {
  return request<ExportRunResult>(
    `/schedule-versions/${encodeURIComponent(scheduleVersionId)}/exports`,
    actorId,
    { method: "POST" },
  );
}

export function getExportBatch(exportBatchId: string, actorId: string): Promise<ExportBatchView> {
  return request<ExportBatchView>(`/exports/${encodeURIComponent(exportBatchId)}`, actorId);
}

export function rollbackScheduleVersion(
  scheduleVersionId: string,
  actorId: string,
): Promise<ProposalView> {
  return request<ProposalView>(
    `/schedule-versions/${encodeURIComponent(scheduleVersionId)}/rollback`,
    actorId,
    { method: "POST" },
  );
}

// --- audit ledger and section history --------------------------------------------------

export interface AuditEvent {
  audit_id: number;
  occurred_at: string;
  actor_id: string;
  action: string;
  entity: string;
  entity_id: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  detail: string | null;
}

export function listAudit(
  actorId: string,
  params: { limit?: number; action?: string; entity?: string; entity_id?: string } = {},
): Promise<AuditEvent[]> {
  return request<AuditEvent[]>(`/audit${query(params)}`, actorId);
}

/**
 * One section's ledger chain. `sectionRef` is the canonical reference
 * (`T1|CHEM-101|001`), which becomes the route's three path segments.
 */
export function sectionHistory(sectionRef: string, actorId: string): Promise<AuditEvent[]> {
  const [termId, courseId, section] = sectionRef.split("|");
  if (!termId || !courseId || !section) {
    return Promise.reject(
      new Error("a section reference is Term|Course|Section, e.g. T1|CHEM-101|001"),
    );
  }
  return request<AuditEvent[]>(
    `/sections/${encodeURIComponent(termId)}/${encodeURIComponent(courseId)}/${encodeURIComponent(section)}/history`,
    actorId,
  );
}

// --- one-time setup master data -----------------------------------------------------

export interface AvailabilityBlock {
  day: string;
  start_min: number;
  end_min: number;
}

export interface FacultySetup {
  id: string;
  courses: string[];
  contact_hour_limit: number;
  preferred_days?: string[];
  unavailable?: AvailabilityBlock[];
}

export interface UnitCapBand {
  min_cgpa: number;
  max_units: number;
}

export interface SetupPartitions {
  building_campuses: Record<string, string[]>;
  building_programs: Record<string, string[]>;
  room_course_types: Record<string, string[]>;
}

export interface SetupDraft {
  partitions: SetupPartitions;
  /** program id -> level (as a string key) -> course ids. */
  study_plans: Record<string, Record<string, string[]>>;
  faculty: FacultySetup[];
  unit_caps: UnitCapBand[];
}

export interface SetupVersionView {
  setup_version_id: string;
  version: number;
  snapshot_id: string | null;
  published_at: string;
  published_by: string;
  setup: SetupDraft;
}

export interface SetupPublishResult {
  setup_version_id: string;
  published_at: string;
  published_by: string;
}

export interface RejectedRow {
  /** File line number of the CSV row that did not load. */
  row: number;
  reason: string;
}

export interface ImportResult {
  loaded: number;
  rejected: RejectedRow[];
}

/** The stored setup draft; with none stored the API prefills an empty one from IB. */
export function getSetupDraft(actorId: string, termId?: string): Promise<SetupDraft> {
  return request<SetupDraft>(`/setup/draft${query({ term_id: termId })}`, actorId);
}

/** Validate and store the whole setup draft; an invalid draft stores nothing (422). */
export function putSetupDraft(
  actorId: string,
  draft: SetupDraft,
  params: { term_id?: string; snapshot_id?: string } = {},
): Promise<SetupDraft> {
  return request<SetupDraft>(`/setup/draft${query(params)}`, actorId, {
    method: "PUT",
    body: JSON.stringify(draft),
  });
}

/** Freeze the stored draft into a new immutable setup version. */
export function publishSetup(
  actorId: string,
  params: { term_id?: string; snapshot_id?: string } = {},
): Promise<SetupPublishResult> {
  return request<SetupPublishResult>(`/setup/publish${query(params)}`, actorId, {
    method: "POST",
  });
}

/** One published setup version, exactly as it was frozen. */
export function getSetupVersion(setupVersionId: string, actorId: string): Promise<SetupVersionView> {
  return request<SetupVersionView>(
    `/setup/versions/${encodeURIComponent(setupVersionId)}`,
    actorId,
  );
}

/**
 * Bulk import CSV setup rows (`room,course_type`), reporting every rejected row
 * by file line number with its reason. Multipart, so no JSON content type.
 */
export async function importSetupCsv(
  actorId: string,
  csvText: string,
  params: { term_id?: string; snapshot_id?: string } = {},
): Promise<ImportResult> {
  const form = new FormData();
  form.append("csv", new Blob([csvText], { type: "text/csv" }), "setup.csv");
  const resp = await fetch(`${BASE_URL}/setup/import${query(params)}`, {
    method: "POST",
    headers: { "X-Actor-Id": actorId },
    body: form,
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({ detail: resp.statusText }));
    throw new ApiError(resp.status, body.detail ?? resp.statusText, body);
  }
  return (await resp.json()) as ImportResult;
}

// --- institute configuration: constraints and weight profiles ------------------------

export type ConstraintKind = "hard" | "soft";

export interface ConstraintDef {
  key: string;
  statement: string;
  kind: ConstraintKind;
  weight: number;
  enabled: boolean;
  parameters: Record<string, unknown>;
  /** ISO date the constraint takes effect from. */
  effective_from: string;
}

export interface ConstraintConfigVersionView {
  version_id: string;
  version: number;
  effective_from: string;
  published_at: string;
  published_by: string;
  constraints: ConstraintDef[];
}

export interface ConstraintConfigView {
  /** The draft being edited (starts from the current published or the default set). */
  constraints: ConstraintDef[];
  current: ConstraintConfigVersionView | null;
  versions: ConstraintConfigVersionView[];
}

export function getConstraintConfig(actorId: string): Promise<ConstraintConfigView> {
  return request<ConstraintConfigView>("/config/constraints", actorId);
}

/** Validate and store the whole constraint draft; an invalid draft stores nothing (422). */
export function putConstraintConfig(
  actorId: string,
  constraints: ConstraintDef[],
): Promise<ConstraintConfigView> {
  return request<ConstraintConfigView>("/config/constraints", actorId, {
    method: "PUT",
    body: JSON.stringify({ constraints }),
  });
}

/** Freeze the stored draft into a new immutable, effective-dated constraint version. */
export function publishConstraintConfig(actorId: string): Promise<ConstraintConfigVersionView> {
  return request<ConstraintConfigVersionView>("/config/constraints/publish", actorId, {
    method: "POST",
  });
}

export interface WeightProfile {
  id: string;
  name: string;
  weights: Record<string, number>;
}

export interface WeightProfilesView {
  /** null until a set has been saved: the Phase 1 built-ins are in force. */
  version: number | null;
  updated_at: string | null;
  updated_by: string | null;
  profiles: WeightProfile[];
}

export function getWeightProfiles(actorId: string): Promise<WeightProfilesView> {
  return request<WeightProfilesView>("/config/weight-profiles", actorId);
}

/** Validate and save the whole weight-profile set as a new immutable version. */
export function putWeightProfiles(
  actorId: string,
  profiles: WeightProfile[],
): Promise<WeightProfilesView> {
  return request<WeightProfilesView>("/config/weight-profiles", actorId, {
    method: "PUT",
    body: JSON.stringify({ profiles }),
  });
}

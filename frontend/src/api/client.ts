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

/** Per-dataset row counts (the brief's `contents["students"]` accessor). */
export type SnapshotCounts = Record<string, number>;

/**
 * The snapshot's normalised contents: a count per dataset (`students`, …)
 * plus the rows themselves under `rows`. The API sends both in one object,
 * so counts are read off the object and rows through `contents.rows`.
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
    throw new ApiError(resp.status, body.detail ?? resp.statusText);
  }
  return (await resp.json()) as T;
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

/** The Phase 1 built-in weight profiles (ids the options route accepts). */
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

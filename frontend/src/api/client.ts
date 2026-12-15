/**
 * Typed client for the campus-sat workflow API.
 *
 * The API identifies the caller with the `X-Actor-Id` header (pilot RBAC).
 */

export interface Snapshot {
  snapshot_id: string;
  term_id: string;
  pulled_at: string;
  pulled_by: string;
  contents: Record<string, number>;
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

export function createTermSnapshot(termId: string, actorId: string): Promise<Snapshot> {
  return request<Snapshot>(`/terms/${encodeURIComponent(termId)}/snapshots`, actorId, {
    method: "POST",
  });
}

export function listSnapshots(actorId: string): Promise<Snapshot[]> {
  return request<Snapshot[]>("/snapshots", actorId);
}

export function getSnapshot(snapshotId: string, actorId: string): Promise<Snapshot> {
  return request<Snapshot>(`/snapshots/${encodeURIComponent(snapshotId)}`, actorId);
}

import { useCallback, useEffect, useState } from "react";

import { ApiError, createTermSnapshot, listSnapshots, type Snapshot } from "../api/client";

interface SnapshotsProps {
  actorId: string;
}

/** Lists term snapshots and triggers a new one ("Prepare term"). */
export function Snapshots({ actorId }: SnapshotsProps) {
  const [termId, setTermId] = useState("");
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setSnapshots(await listSnapshots(actorId));
      setError(null);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    }
  }, [actorId]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function prepareTerm() {
    if (!termId.trim()) return;
    setBusy(true);
    try {
      await createTermSnapshot(termId.trim(), actorId);
      setTermId("");
      await refresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <h2>Term snapshots</h2>
      <div>
        <input
          aria-label="Term id"
          placeholder="e.g. 2026-FALL"
          value={termId}
          onChange={(event) => setTermId(event.target.value)}
        />
        <button onClick={prepareTerm} disabled={busy || !termId.trim()}>
          {busy ? "Preparing…" : "Prepare term"}
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
      <table>
        <thead>
          <tr>
            <th>Term</th>
            <th>Pulled at</th>
            <th>Pulled by</th>
            <th>Students</th>
            <th>Sections</th>
            <th>Source gaps</th>
          </tr>
        </thead>
        <tbody>
          {snapshots.map((snapshot) => (
            <tr key={snapshot.snapshot_id}>
              <td>{snapshot.term_id}</td>
              <td>{snapshot.pulled_at}</td>
              <td>{snapshot.pulled_by}</td>
              <td>{snapshot.contents.students}</td>
              <td>{snapshot.contents.sections}</td>
              <td>{snapshot.source_gaps.join(", ")}</td>
            </tr>
          ))}
          {snapshots.length === 0 && (
            <tr>
              <td colSpan={6}>No snapshots yet.</td>
            </tr>
          )}
        </tbody>
      </table>
    </section>
  );
}

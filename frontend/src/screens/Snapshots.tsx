import { useCallback, useEffect, useState } from "react";

import { createTermSnapshot, errorMessage, listSnapshots, type Snapshot } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ErrorAlert, Field } from "@/components/workflow";

/**
 * Lists term snapshots and triggers a new one ("Prepare term"): Snapshot 1 (the
 * provisional pull the projection reads) or Snapshot 2 (the enrolment-phase pull
 * after Add/Drop that re-optimisation reads).
 */
export function Snapshots({ actorId }: { actorId: string }) {
  const [termId, setTermId] = useState("");
  const [phase, setPhase] = useState<"provisional" | "enrollment">("provisional");
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setSnapshots(await listSnapshots(actorId));
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, [actorId]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function prepareTerm() {
    if (!termId.trim()) return;
    setBusy(true);
    try {
      await createTermSnapshot(termId.trim(), actorId, phase);
      setTermId("");
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Term snapshots</CardTitle>
        <CardDescription>
          A snapshot is a frozen pull of one term from IB. Nothing later reads live IB.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid gap-3 md:grid-cols-[1fr_14rem_auto] md:items-end">
          <Field label="Term id">
            <Input
              aria-label="Term id"
              placeholder="e.g. 2026-FALL"
              value={termId}
              onChange={(event) => setTermId(event.target.value)}
            />
          </Field>
          <Field label="Phase">
            <Select value={phase} onValueChange={(value) => setPhase(value as typeof phase)}>
              <SelectTrigger aria-label="Snapshot phase">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="provisional">provisional (Snapshot 1)</SelectItem>
                <SelectItem value="enrollment">enrollment (Snapshot 2)</SelectItem>
              </SelectContent>
            </Select>
          </Field>
          <Button onClick={() => void prepareTerm()} disabled={busy || !termId.trim()}>
            {busy ? "Preparing…" : "Prepare term"}
          </Button>
        </div>
        <ErrorAlert error={error} />
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Term</TableHead>
              <TableHead>Phase</TableHead>
              <TableHead>Pulled at</TableHead>
              <TableHead>Pulled by</TableHead>
              <TableHead>Students</TableHead>
              <TableHead>Sections</TableHead>
              <TableHead>Enrollments</TableHead>
              <TableHead>Source gaps</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {snapshots.map((snapshot) => (
              <TableRow key={snapshot.snapshot_id}>
                <TableCell className="font-medium">{snapshot.term_id}</TableCell>
                <TableCell>{snapshot.phase}</TableCell>
                <TableCell className="whitespace-nowrap">{snapshot.pulled_at}</TableCell>
                <TableCell>{snapshot.pulled_by}</TableCell>
                <TableCell>{snapshot.contents.students}</TableCell>
                <TableCell>{snapshot.contents.sections}</TableCell>
                <TableCell>{snapshot.contents.enrollments}</TableCell>
                <TableCell>{snapshot.source_gaps.join(", ")}</TableCell>
              </TableRow>
            ))}
            {snapshots.length === 0 && (
              <TableRow>
                <TableCell colSpan={8} className="text-muted-foreground">
                  No snapshots yet.
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </CardContent>
    </Card>
  );
}

import { useEffect, useState } from "react";

import { errorMessage, listAudit, sectionHistory, type AuditEvent } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ErrorAlert, Field, Json, StatusBadge } from "@/components/workflow";

/** The ledger's action names, as the screens of this phase write them. */
const KNOWN_ACTIONS = [
  "PROJECTED",
  "PROJECTION_OVERRIDDEN",
  "PROVISIONAL_EXPORTED",
  "FINAL_EXPORTED",
  "SECTION_REMOVED",
  "EXPORT_RUN",
  "OPTION_APPROVED",
  "PROPOSAL_APPROVED",
  "ROLLBACK_PROPOSED",
];

/**
 * The audit ledger, read-only: the whole ledger newest first, and one section's
 * own chain in the order it happened (the projection that produced the section,
 * then every export that applied it). Nothing here writes; the ledger has no
 * update or delete path at all.
 */
export function AuditLedger({ actorId }: { actorId: string }) {
  const [limit, setLimit] = useState("50");
  const [action, setAction] = useState("");
  const [entity, setEntity] = useState("");
  const [entityId, setEntityId] = useState("");
  const [rows, setRows] = useState<AuditEvent[]>([]);
  const [sectionRef, setSectionRef] = useState("");
  const [history, setHistory] = useState<AuditEvent[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  /**
   * Read the ledger with the filters as they now stand. Filters are applied
   * when asked for (Refresh, or Enter in a filter field) rather than on every
   * keystroke, so typing a filter does not fire a query per character.
   */
  async function refresh() {
    setBusy(true);
    try {
      setRows(
        await listAudit(actorId, {
          limit: Number(limit) || 50,
          action: action.trim() || undefined,
          entity: entity.trim() || undefined,
          entity_id: entityId.trim() || undefined,
        }),
      );
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    void refresh();
    // Read once for the acting user; filters apply through the Refresh button.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [actorId]);

  function loadHistory() {
    void (async () => {
      setBusy(true);
      try {
        setHistory(await sectionHistory(sectionRef.trim(), actorId));
        setError(null);
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(false);
      }
    })();
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Audit ledger</CardTitle>
          <CardDescription>
            Append-only. Newest first, narrowed by action, entity or entity id.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void refresh();
            }}
          >
            <div className="grid gap-3 md:grid-cols-4">
              <Field label="Limit">
                <Input
                  aria-label="Ledger limit"
                  inputMode="numeric"
                  value={limit}
                  onChange={(event) => setLimit(event.target.value)}
                />
              </Field>
              <Field label="Action">
                <Input
                  aria-label="Action filter"
                  list="known-actions"
                  value={action}
                  onChange={(event) => setAction(event.target.value)}
                />
                <datalist id="known-actions">
                  {KNOWN_ACTIONS.map((name) => (
                    <option key={name} value={name} />
                  ))}
                </datalist>
              </Field>
              <Field label="Entity">
                <Input
                  aria-label="Entity filter"
                  value={entity}
                  onChange={(event) => setEntity(event.target.value)}
                />
              </Field>
              <Field label="Entity id">
                <Input
                  aria-label="Entity id filter"
                  value={entityId}
                  onChange={(event) => setEntityId(event.target.value)}
                />
              </Field>
            </div>
            <Button type="submit" variant="outline" disabled={busy}>
              Refresh
            </Button>
          </form>
          <ErrorAlert error={error} />
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>#</TableHead>
                <TableHead>When</TableHead>
                <TableHead>Actor</TableHead>
                <TableHead>Action</TableHead>
                <TableHead>Entity</TableHead>
                <TableHead>Entity id</TableHead>
                <TableHead>Recorded state</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.audit_id}>
                  <TableCell>{row.audit_id}</TableCell>
                  <TableCell className="whitespace-nowrap">{row.occurred_at}</TableCell>
                  <TableCell>{row.actor_id}</TableCell>
                  <TableCell>
                    <StatusBadge value={row.action} />
                  </TableCell>
                  <TableCell>{row.entity}</TableCell>
                  <TableCell className="font-mono text-xs">{row.entity_id}</TableCell>
                  <TableCell className="space-y-1">
                    <Json value={row.before} summary="before" />
                    <Json value={row.after} summary="after" />
                  </TableCell>
                </TableRow>
              ))}
              {rows.length === 0 && (
                <TableRow>
                  <TableCell colSpan={7} className="text-muted-foreground">
                    No ledger rows match.
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Section history</CardTitle>
          <CardDescription>
            One section's chain in the order it happened, joined by its canonical reference
            (Term|Course|Section).
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-end gap-2">
            <Field label="Section reference" className="min-w-[22rem] flex-1">
              <Input
                aria-label="Section reference"
                placeholder="e.g. 2026-FALL|CS101|001"
                value={sectionRef}
                onChange={(event) => setSectionRef(event.target.value)}
              />
            </Field>
            <Button onClick={loadHistory} disabled={busy || !sectionRef.trim()}>
              Read history
            </Button>
          </div>
          {history && (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>#</TableHead>
                  <TableHead>When</TableHead>
                  <TableHead>Actor</TableHead>
                  <TableHead>Action</TableHead>
                  <TableHead>Recorded state</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {history.map((row) => (
                  <TableRow key={row.audit_id}>
                    <TableCell>{row.audit_id}</TableCell>
                    <TableCell className="whitespace-nowrap">{row.occurred_at}</TableCell>
                    <TableCell>{row.actor_id}</TableCell>
                    <TableCell>
                      <StatusBadge value={row.action} />
                    </TableCell>
                    <TableCell>
                      <Json value={row.after} summary="what happened" />
                    </TableCell>
                  </TableRow>
                ))}
                {history.length === 0 && (
                  <TableRow>
                    <TableCell colSpan={5} className="text-muted-foreground">
                      No projection or export has touched this section.
                    </TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

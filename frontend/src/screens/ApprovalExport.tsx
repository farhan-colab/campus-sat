import { useState, type ReactNode } from "react";

import {
  approveOption,
  approveProposal,
  errorMessage,
  getExportBatch,
  rollbackScheduleVersion,
  runExport,
  type ExportBatchView,
  type ExportRunResult,
  type ProposalView,
  type ScheduleVersionView,
} from "@/api/client";
import { ImpactReportCard } from "@/components/impact";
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
import {
  ErrorAlert,
  Field,
  KeyValues,
  StatusBadge,
  formatSectionWrite,
} from "@/components/workflow";

/** The five outcomes an export batch reports, in a stable display order. */
const OUTCOMES = [
  "APPLIED",
  "ALREADY_APPLIED",
  "FAILED",
  "DIVERGED_SKIPPED",
  "PENDING_REMOVAL",
] as const;

/**
 * Approval, export and rollback. Approval is the Registrar's decision and needs
 * an actor; export is the idempotent PeopleSoft path with one reconciliation
 * outcome per touched section; a rollback is a new proposal restoring the
 * schedule the named version superseded, which takes the same approval and
 * export cycle.
 */
export function ApprovalExport({ actorId }: { actorId: string }) {
  const [optionId, setOptionId] = useState("");
  const [proposalId, setProposalId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [version, setVersion] = useState<ScheduleVersionView | null>(null);
  const [batch, setBatch] = useState<ExportRunResult | null>(null);
  const [report, setReport] = useState<ExportBatchView | null>(null);
  const [rollback, setRollback] = useState<ProposalView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function run(task: () => Promise<void>) {
    setBusy(true);
    try {
      await task();
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  function approveTheOption() {
    void run(async () => {
      const approved = await approveOption(optionId.trim(), actorId);
      setVersion(approved);
      setVersionId(approved.schedule_version_id);
      setBatch(null);
      setReport(null);
    });
  }

  function approveTheProposal() {
    void run(async () => {
      const approved = await approveProposal(proposalId.trim(), actorId);
      setVersion(approved);
      setVersionId(approved.schedule_version_id);
      setBatch(null);
      setReport(null);
    });
  }

  function exportVersion() {
    void run(async () => {
      setBatch(await runExport(versionId.trim(), actorId));
      setReport(null);
    });
  }

  function readReport(exportBatchId: string) {
    void run(async () => {
      setReport(await getExportBatch(exportBatchId, actorId));
    });
  }

  function rollBack() {
    void run(async () => {
      const proposed = await rollbackScheduleVersion(versionId.trim(), actorId);
      setRollback(proposed);
      // The rollback is a proposal: hand its id to the approval card above.
      setProposalId(proposed.proposal_id);
    });
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Approve</CardTitle>
          <CardDescription>
            Approval is the Registrar's decision and creates the immutable schedule version export
            answers to. An option carries its own impact report; approving it pins that report on
            the version.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-[1fr_auto] md:items-end">
            <Field label="Option id">
              <Input
                aria-label="Option id"
                value={optionId}
                onChange={(event) => setOptionId(event.target.value)}
              />
            </Field>
            <Button onClick={approveTheOption} disabled={busy || !optionId.trim()}>
              Approve option
            </Button>
          </div>
          <div className="grid gap-3 md:grid-cols-[1fr_auto] md:items-end">
            <Field label="Proposal id">
              <Input
                aria-label="Proposal id"
                value={proposalId}
                onChange={(event) => setProposalId(event.target.value)}
              />
            </Field>
            <Button variant="outline" onClick={approveTheProposal} disabled={busy || !proposalId.trim()}>
              Approve proposal
            </Button>
          </div>
          <ErrorAlert error={error} />
        </CardContent>
      </Card>

      {version && (
        <>
          <Card>
            <CardHeader>
              <CardTitle>
                Schedule version {version.version} <StatusBadge value={version.stage} />
              </CardTitle>
              <CardDescription>{version.schedule_version_id}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <KeyValues
                items={[
                  ["term", version.term_id],
                  ["approved by", version.approved_by ?? "nobody"],
                  ["approved at", version.approved_at ?? "-"],
                  ["approving proposal", version.proposal_id ?? "none"],
                  [
                    "supersedes",
                    version.base_version_id ?? "nothing: this is the term's first schedule",
                  ],
                  ["pinned snapshot", version.snapshot_id ?? "none"],
                  ["sections", version.section_count],
                ]}
              />
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Section</TableHead>
                    <TableHead>Capacity</TableHead>
                    <TableHead>Room / faculty / meetings</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {Object.entries(version.sections).map(([ref, write]) => (
                    <TableRow key={ref}>
                      <TableCell className="font-medium">{ref}</TableCell>
                      <TableCell>{write.capacity}</TableCell>
                      <TableCell>{formatSectionWrite(write)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
          {version.impact_report && (
            <ImpactReportCard impact={version.impact_report} title="Pinned impact report" />
          )}
        </>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Export to PeopleSoft</CardTitle>
          <CardDescription>
            Every touched section is re-validated against the pinned snapshot before anything is
            written, then written once. The batch reports one outcome per section.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-[1fr_auto] md:items-end">
            <Field label="Schedule version id">
              <Input
                aria-label="Schedule version id"
                value={versionId}
                onChange={(event) => setVersionId(event.target.value)}
              />
            </Field>
            <Button onClick={exportVersion} disabled={busy || !versionId.trim()}>
              Run export
            </Button>
          </div>

          {batch && (
            <div className="space-y-3">
              <KeyValues
                items={[
                  ["export batch", batch.export_batch_id],
                  ...OUTCOMES.map(
                    (outcome) => [outcome, batch.summary[outcome] ?? 0] as [string, ReactNode],
                  ),
                ]}
              />
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Section</TableHead>
                    <TableHead>Outcome</TableHead>
                    <TableHead>Why</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {Object.entries(batch.outcomes).map(([ref, outcome]) => (
                    <TableRow key={ref}>
                      <TableCell className="font-medium">{ref}</TableCell>
                      <TableCell>
                        <StatusBadge value={outcome} />
                      </TableCell>
                      <TableCell>{batch.reasons[ref] ?? ""}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <Button variant="outline" size="sm" onClick={() => readReport(batch.export_batch_id)}>
                Read the reconciliation report
              </Button>
            </div>
          )}

          {report && (
            <KeyValues
              items={[
                ["batch", report.export_batch_id],
                ["schedule version", report.schedule_version_id],
                ["term", report.term_id],
                ["approver", report.approver],
                ["run by", report.run_by],
                ["ran at", report.created_at],
                ["aborted for divergence", report.aborted_divergence ? "yes" : "no"],
              ]}
            />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Roll back to the superseded schedule</CardTitle>
          <CardDescription>
            Rolling back is a new proposal whose schedule is the one this version replaced. It is
            not applied here: approve it and export it like any other change. If PeopleSoft has
            moved since the term's frozen picture was taken, refresh that picture first.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <Button variant="outline" onClick={rollBack} disabled={busy || !versionId.trim()}>
            Propose the rollback
          </Button>
          {rollback && (
            <div className="space-y-2">
              <KeyValues
                items={[
                  ["proposal", rollback.proposal_id],
                  ["status", <StatusBadge value={rollback.status} />],
                  ["base version", rollback.base_version_id ?? "none"],
                  [
                    "diff",
                    `added ${rollback.diff.added.length}, removed ${rollback.diff.removed.length}, changed ${rollback.diff.changed.length}`,
                  ],
                ]}
              />
              <p className="text-xs text-muted-foreground">
                Its proposal id is filled into the approval card above: approve it, then export the
                version that approval creates.
              </p>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

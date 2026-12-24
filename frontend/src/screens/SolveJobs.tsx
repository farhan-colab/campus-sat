import { useEffect, useRef, useState } from "react";

import {
  cancelSolveJob,
  createProposalFromSolve,
  errorMessage,
  getSolveJob,
  getWeightProfiles,
  submitSolve,
  TERMINAL_SOLVE_STATUSES,
  WEIGHT_PROFILES,
  type ProposalView,
  type SolveJobView,
} from "@/api/client";
import { DiagnosticBlock } from "@/components/impact";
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
import { ErrorAlert, Field, KeyValues, StatusBadge, formatPlacement } from "@/components/workflow";

/** How often a polled job is re-read while it is still queued or running. */
const POLL_MS = 2000;

/**
 * Solve management: submit a solve job for one projection version, follow its
 * state, read the best-so-far schedule, the kernel's metrics and its diagnostic
 * for an infeasible term, and cancel it. A FEASIBLE result can also be turned
 * into an unapproved provisional proposal (`POST /api/solves/{id}/proposal`),
 * whose id the Registrar approves on the Approval screen. No request runs the
 * solver: the worker does, and polling is how a job's progress is seen.
 */
export function SolveJobs({ actorId }: { actorId: string }) {
  const [projectionVersionId, setProjectionVersionId] = useState("");
  const [profileList, setProfileList] = useState<{ id: string; name: string }[]>(WEIGHT_PROFILES);
  const [weightProfileId, setWeightProfileId] = useState(WEIGHT_PROFILES[0].id);
  const [jobId, setJobId] = useState("");
  const [job, setJob] = useState<SolveJobView | null>(null);
  // The proposal last created from a job's result, tagged with the job it came
  // from so a different polled job never shows a stale proposal id.
  const [proposal, setProposal] = useState<{ jobId: string; view: ProposalView } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [polling, setPolling] = useState(false);
  const timer = useRef<number | null>(null);

  // The configured weight-profile set (Institute configuration), not a UI constant.
  // A failure to load it is shown, so the built-in fallback names are never
  // presented as if they were the configured set.
  useEffect(() => {
    let cancelled = false;
    void getWeightProfiles(actorId)
      .then((view) => {
        if (cancelled) return;
        const configured = view.profiles.map((profile) => ({
          id: profile.id,
          name: profile.name,
        }));
        if (configured.length === 0) {
          setProfileError(
            "No weight profiles are configured; the built-in default names are shown.",
          );
          return;
        }
        setProfileList(configured);
        setWeightProfileId((current) =>
          configured.some((profile) => profile.id === current) ? current : configured[0].id,
        );
        setProfileError(null);
      })
      .catch((err) => {
        if (cancelled) return;
        setProfileError(
          `Could not load the configured weight profiles (${errorMessage(err)}); ` +
            "the built-in default names are shown.",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [actorId]);

  useEffect(() => {
    if (!polling || !jobId.trim()) return;
    let cancelled = false;
    async function tick() {
      try {
        const polled = await getSolveJob(jobId.trim(), actorId);
        if (cancelled) return;
        setJob(polled);
        setError(null);
        if (TERMINAL_SOLVE_STATUSES.includes(polled.status)) setPolling(false);
      } catch (err) {
        if (!cancelled) {
          setError(errorMessage(err));
          setPolling(false);
        }
      }
    }
    void tick();
    timer.current = window.setInterval(() => void tick(), POLL_MS);
    return () => {
      cancelled = true;
      if (timer.current !== null) window.clearInterval(timer.current);
    };
  }, [polling, jobId, actorId]);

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

  function submit() {
    void run(async () => {
      const accepted = await submitSolve(actorId, {
        projection_version_id: projectionVersionId.trim(),
        weight_profile_id: weightProfileId,
      });
      setJobId(accepted.job_id);
      setJob(null);
      setProposal(null);
      setPolling(true);
    });
  }

  /** One GET of the job's current state. Continuous polling is the separate toggle. */
  function pollOnce() {
    void run(async () => {
      setJob(await getSolveJob(jobId.trim(), actorId));
    });
  }

  function cancel() {
    void run(async () => {
      const cancelled = await cancelSolveJob(jobId.trim(), actorId);
      setJob(cancelled);
      if (TERMINAL_SOLVE_STATUSES.includes(cancelled.status)) setPolling(false);
    });
  }

  /** Turn the FEASIBLE job's result into an unapproved proposal; approval is separate. */
  function createProposal() {
    if (!job) return;
    const fromJobId = job.job_id;
    void run(async () => {
      setProposal({
        jobId: fromJobId,
        view: await createProposalFromSolve(fromJobId, actorId),
      });
    });
  }

  const running = job !== null && !TERMINAL_SOLVE_STATUSES.includes(job.status);
  const createdProposal =
    job !== null && proposal !== null && proposal.jobId === job.job_id ? proposal.view : null;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Submit a solve job</CardTitle>
          <CardDescription>
            The job pins the snapshot, setup version, projection version and weight profile it
            reads; nothing later reaches it. A worker runs the kernel.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-3">
            <Field label="Projection version id">
              <Input
                aria-label="Projection version id"
                value={projectionVersionId}
                onChange={(event) => setProjectionVersionId(event.target.value)}
              />
            </Field>
            <Field label="Weight profile">
              <Select value={weightProfileId} onValueChange={setWeightProfileId}>
                <SelectTrigger aria-label="Weight profile">
                  <SelectValue placeholder="Choose a profile" />
                </SelectTrigger>
                <SelectContent>
                  {profileList.map((profile) => (
                    <SelectItem key={profile.id} value={profile.id}>
                      {profile.name} ({profile.id})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
            <div className="flex items-end">
              <Button onClick={submit} disabled={busy || !projectionVersionId.trim()}>
                Submit solve
              </Button>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Input
              aria-label="Solve job id"
              className="max-w-sm"
              placeholder="or read a job id"
              value={jobId}
              onChange={(event) => setJobId(event.target.value)}
            />
            <Button variant="outline" onClick={pollOnce} disabled={busy || !jobId.trim()}>
              Poll once
            </Button>
            <Button
              variant="outline"
              onClick={() => setPolling((current) => !current)}
              disabled={busy || !jobId.trim()}
            >
              {polling ? "Stop polling" : "Poll every 2s"}
            </Button>
            {job && running && (
              <Button
                variant="destructive"
                onClick={cancel}
                disabled={busy || job.cancel_requested}
              >
                {job.cancel_requested ? "Cancellation requested" : "Cancel job"}
              </Button>
            )}
          </div>
          <ErrorAlert error={profileError} />
          <ErrorAlert error={error} />
        </CardContent>
      </Card>

      {job && (
        <Card>
          <CardHeader>
            <CardTitle>
              Job <StatusBadge value={job.status} />
            </CardTitle>
            <CardDescription>{job.job_id}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <KeyValues
              items={[
                ["term", job.term_id],
                ["cancel requested", job.cancel_requested ? "yes" : "no"],
                ["submitted", job.created_at],
                ["started", job.started_at ?? "-"],
                ["finished", job.finished_at ?? "-"],
                ["runtime (s)", job.runtime_seconds ?? "-"],
                ["pinned snapshot", job.pinned.snapshot_id],
                ["pinned setup version", job.pinned.setup_version_id],
                ["pinned projection version", job.pinned.projection_version_id],
                ["weight profile", job.pinned.weight_profile_id],
                ["error", job.error ?? "none"],
              ]}
            />

            {job.metrics && (
              <KeyValues
                items={[
                  ["hard violations", job.metrics.hard_violations],
                  ["soft penalty", job.metrics.soft_penalty],
                  ["faculty preference violations", job.metrics.preference_violations],
                  ["proven optimal", job.metrics.proven_optimal === null ? "unknown" : String(job.metrics.proven_optimal)],
                  [
                    "overloads",
                    job.metrics.overloads.length === 0
                      ? "none"
                      : job.metrics.overloads
                          .map((overload) => `${overload.faculty_id} +${overload.excess_hours}h`)
                          .join(", "),
                  ],
                  [
                    "unplaced sections",
                    job.metrics.unmet.length === 0
                      ? "none"
                      : job.metrics.unmet
                          .map((unmet) => `${unmet.section_id} (${unmet.reason})`)
                          .join(", "),
                  ],
                ]}
              />
            )}

            {job.diagnostic && <DiagnosticBlock diagnostic={job.diagnostic} />}

            {job.status === "FEASIBLE" && (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Button onClick={createProposal} disabled={busy}>
                    Create proposal from result
                  </Button>
                  <span className="text-xs text-muted-foreground">
                    Turns this job&apos;s result into an unapproved provisional proposal; approving
                    the proposal is the Registrar&apos;s separate decision.
                  </span>
                </div>
                {createdProposal && (
                  <div className="space-y-1">
                    <KeyValues
                      items={[
                        ["proposal id", createdProposal.proposal_id],
                        ["status", <StatusBadge value={createdProposal.status} />],
                        ["sections", createdProposal.section_count],
                        ["pinned snapshot", createdProposal.snapshot_id ?? "none"],
                      ]}
                    />
                    <p className="text-xs text-muted-foreground">
                      Copy the proposal id into the Approval screen&apos;s Proposal id field and
                      click &quot;Approve proposal&quot; to create the term&apos;s approved
                      schedule version.
                    </p>
                  </div>
                )}
              </div>
            )}

            {job.best_so_far && (
              <div className="space-y-1">
                <p className="text-sm font-medium">Best so far</p>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Section</TableHead>
                      <TableHead>Placement</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {Object.entries(job.best_so_far).map(([sectionId, placement]) => (
                      <TableRow key={sectionId}>
                        <TableCell className="font-medium">{sectionId}</TableCell>
                        <TableCell>{formatPlacement(placement)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </CardContent>
        </Card>
      )}
    </div>
  );
}

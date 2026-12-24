import { useEffect, useState } from "react";

import {
  compareOptions,
  createTermSnapshot,
  errorMessage,
  getProposal,
  getWeightProfiles,
  reoptimiseTerm,
  WEIGHT_PROFILES,
  type ProposalView,
  type ReoptimisationResult,
  type ScheduleOption,
  type Snapshot,
} from "@/api/client";
import { DiagnosticBlock, ImpactReportCard } from "@/components/impact";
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
import { Textarea } from "@/components/ui/textarea";
import {
  ErrorAlert,
  Field,
  KeyValues,
  StatusBadge,
  formatSectionWrite,
} from "@/components/workflow";

/** `CHEM-101-002` / `T1|CHEM-101|002` lines -> the list the API accepts. */
function parseReferences(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((entry) => entry.trim())
    .filter(Boolean);
}

/**
 * Re-optimisation, options and impact: pull the post-Add/Drop enrolment snapshot
 * (Snapshot 2), re-optimise from it, and compare weight-profile options side by
 * side with their solver-derived impact reports - an infeasible profile stands in
 * place with its diagnostic instead of blocking the comparison.
 */
export function ScheduleOptions({ actorId }: { actorId: string }) {
  const [termId, setTermId] = useState("");
  const [dayChangeText, setDayChangeText] = useState("");
  const [profileList, setProfileList] = useState<{ id: string; name: string }[]>(WEIGHT_PROFILES);
  const [profiles, setProfiles] = useState<string[]>(
    WEIGHT_PROFILES.slice(0, 2).map((profile) => profile.id),
  );
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [reoptimised, setReoptimised] = useState<ReoptimisationResult | null>(null);
  const [proposal, setProposal] = useState<ProposalView | null>(null);
  const [options, setOptions] = useState<ScheduleOption[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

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
        setProfiles((current) => {
          const kept = current.filter((id) => configured.some((profile) => profile.id === id));
          return kept.length > 0 ? kept : configured.slice(0, 2).map((profile) => profile.id);
        });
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

  function pullEnrolmentSnapshot() {
    void run(async () => {
      setSnapshot(await createTermSnapshot(termId.trim(), actorId, "enrollment"));
    });
  }

  function reoptimise() {
    void run(async () => {
      setReoptimised(
        await reoptimiseTerm(termId.trim(), actorId, {
          allow_day_changes_for: parseReferences(dayChangeText),
        }),
      );
    });
  }

  function readProposal(proposalId: string) {
    void run(async () => {
      setProposal(await getProposal(proposalId, actorId));
    });
  }

  function compare() {
    void run(async () => {
      const result = await compareOptions(termId.trim(), actorId, {
        profile_ids: profiles,
        allow_day_changes_for: parseReferences(dayChangeText),
      });
      setOptions(profiles.map((profileId) => result.options[profileId]).filter(Boolean));
    });
  }

  function toggleProfile(profileId: string) {
    setProfiles((current) =>
      current.includes(profileId)
        ? current.filter((entry) => entry !== profileId)
        : [...current, profileId],
    );
  }

  const profileName = (profileId: string) =>
    profileList.find((profile) => profile.id === profileId)?.name ?? profileId;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Enrolment snapshot and re-optimisation</CardTitle>
          <CardDescription>
            Snapshot 2 is a fresh pull after Add/Drop: the term's actual enrolments and the
            Registrar's override flags. Re-optimising from it proposes one schedule change.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-2">
            <Field label="Term id">
              <Input
                aria-label="Term id"
                placeholder="e.g. 2026-FALL"
                value={termId}
                onChange={(event) => setTermId(event.target.value)}
              />
            </Field>
            <Field label="Sections allowed to change teaching day (one id or ref per line)">
              <Textarea
                aria-label="Day-change exemptions"
                placeholder={"CHEM-101-002\nT1|MATH-101|001"}
                value={dayChangeText}
                onChange={(event) => setDayChangeText(event.target.value)}
              />
            </Field>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              onClick={pullEnrolmentSnapshot}
              disabled={busy || !termId.trim()}
            >
              Pull enrolment snapshot
            </Button>
            <Button onClick={reoptimise} disabled={busy || !termId.trim()}>
              Re-optimise from Snapshot 2
            </Button>
          </div>
          <ErrorAlert error={error} />

          {snapshot && (
            <KeyValues
              items={[
                ["snapshot", `${snapshot.snapshot_id} (${snapshot.phase})`],
                ["pulled", `${snapshot.pulled_at} by ${snapshot.pulled_by}`],
                ["enrollments held", snapshot.contents.enrollments ?? 0],
                ["sections held", snapshot.contents.sections ?? 0],
              ]}
            />
          )}

          {reoptimised && (
            <div className="space-y-2">
              <KeyValues
                items={[
                  ["proposal", reoptimised.proposal_id],
                  ["status", <StatusBadge value={reoptimised.status} />],
                  [
                    "drift",
                    reoptimised.drift && Object.keys(reoptimised.drift.sections_moved).length > 0
                      ? Object.entries(reoptimised.drift.sections_moved)
                          .map(([sectionId, kind]) => `${sectionId}: ${kind}`)
                          .join(", ")
                      : "nothing moved",
                  ],
                  [
                    "override exceptions",
                    `${reoptimised.resolved_exceptions.length} resolved, ${reoptimised.unresolved_exceptions.length} unresolved`,
                  ],
                ]}
              />
              <Button
                variant="outline"
                size="sm"
                onClick={() => readProposal(reoptimised.proposal_id)}
              >
                Read the proposal
              </Button>
            </div>
          )}

          {proposal && (
            <div className="space-y-2">
              <KeyValues
                items={[
                  ["proposal", proposal.proposal_id],
                  ["status", <StatusBadge value={proposal.status} />],
                  ["base version", proposal.base_version_id ?? "none"],
                  ["pinned snapshot", proposal.snapshot_id ?? "none"],
                  ["requested by", proposal.requested_by],
                  [
                    "diff",
                    `added ${proposal.diff.added.length}, removed ${proposal.diff.removed.length}, changed ${proposal.diff.changed.length}`,
                  ],
                ]}
              />
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Section</TableHead>
                    <TableHead>Room / faculty / meetings</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {Object.entries(proposal.sections).map(([sectionRef, write]) => (
                    <TableRow key={sectionRef}>
                      <TableCell className="font-medium">{sectionRef}</TableCell>
                      <TableCell>{formatSectionWrite(write)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Compare weight-profile options</CardTitle>
          <CardDescription>
            Each profile is a separate solve over the same Snapshot 2 and the same pinned rules;
            only the weights differ. Two or three profiles compare side by side.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <ErrorAlert error={profileError} />
          <div className="flex flex-wrap items-center gap-4">
            {profileList.map((profile) => (
              <label key={profile.id} className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={profiles.includes(profile.id)}
                  onChange={() => toggleProfile(profile.id)}
                />
                {profile.name}
              </label>
            ))}
            <Button onClick={compare} disabled={busy || !termId.trim() || profiles.length === 0}>
              Compare {profiles.length} profile{profiles.length === 1 ? "" : "s"}
            </Button>
          </div>

          {options && (
            <div className="grid gap-4 lg:grid-cols-2 xl:grid-cols-3">
              {options.map((option) => (
                <div key={option.option_id} className="space-y-2">
                  <Card>
                    <CardHeader>
                      <CardTitle>
                        {profileName(option.profile_id)} <StatusBadge value={option.status} />
                      </CardTitle>
                      <CardDescription>
                        option {option.option_id}
                        {option.proposal_id ? ` - proposal ${option.proposal_id}` : ""}
                      </CardDescription>
                    </CardHeader>
                    <CardContent className="space-y-2">
                      {option.status === "FEASIBLE" && option.proposal_id && (
                        <Button
                          variant="outline"
                          size="sm"
                          onClick={() => readProposal(option.proposal_id as string)}
                        >
                          Read its proposal
                        </Button>
                      )}
                      {option.status === "INFEASIBLE" && option.diagnostic && (
                        <DiagnosticBlock diagnostic={option.diagnostic} />
                      )}
                    </CardContent>
                  </Card>
                  <ImpactReportCard impact={option.impact} title="Impact report" />
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

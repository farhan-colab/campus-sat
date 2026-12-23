import { useState } from "react";

import {
  editException,
  errorMessage,
  getProposal,
  type ExceptionEditResponse,
  type ProposalView,
  type SectionEdit,
} from "@/api/client";
import { ImpactReportCard } from "@/components/impact";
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
import {
  ErrorAlert,
  Field,
  KeyValues,
  StatusBadge,
  clockToMinutes,
  formatSectionWrite,
  sectionIdOf,
} from "@/components/workflow";

/**
 * The Registrar exception editor: pick a proposal, hand-edit one section's
 * placement (days, time, room, faculty), see the solver-computed impact preview
 * and submit the edit as a new unapproved proposal. The edit is governed like
 * any other change: it is audited, logged as a solver gap and waits for
 * approval; nothing is applied here.
 */
export function ExceptionEditor({ actorId }: { actorId: string }) {
  const [proposalId, setProposalId] = useState("");
  const [proposal, setProposal] = useState<ProposalView | null>(null);
  const [sectionRef, setSectionRef] = useState("");
  const [days, setDays] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [roomId, setRoomId] = useState("");
  const [facultyId, setFacultyId] = useState("");
  const [results, setResults] = useState<ExceptionEditResponse[]>([]);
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

  function load() {
    void run(async () => {
      const loaded = await getProposal(proposalId.trim(), actorId);
      setProposal(loaded);
      setSectionRef(Object.keys(loaded.sections)[0] ?? "");
      setResults([]);
    });
  }

  /** Only the fields the Registrar filled in travel: the API edits what changes. */
  function buildEdit(): SectionEdit {
    const edit: SectionEdit = { section: sectionRef };
    const dayList = days
      .split(/[\s,]+/)
      .map((day) => day.trim().toUpperCase())
      .filter(Boolean);
    if (dayList.length > 0) edit.days = dayList;
    if (start.trim()) {
      const minutes = clockToMinutes(start);
      if (minutes === null) throw new Error("start time must be HH:MM");
      edit.start_min = minutes;
    }
    if (end.trim()) {
      const minutes = clockToMinutes(end);
      if (minutes === null) throw new Error("end time must be HH:MM");
      edit.end_min = minutes;
    }
    if (roomId.trim()) edit.room_id = roomId.trim();
    if (facultyId.trim()) edit.faculty_id = facultyId.trim();
    return edit;
  }

  function submit() {
    void run(async () => {
      const edit = buildEdit();
      const result = await editException(proposalId.trim(), actorId, [edit]);
      setResults((current) => [result, ...current]);
      setDays("");
      setStart("");
      setEnd("");
      setRoomId("");
      setFacultyId("");
    });
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Choose a proposal to edit</CardTitle>
          <CardDescription>
            A base schedule to hand-edit: the proposal the solver (or an earlier edit) produced.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-end gap-2">
            <Field label="Proposal id" className="min-w-[22rem] flex-1">
              <Input
                aria-label="Proposal id"
                value={proposalId}
                onChange={(event) => setProposalId(event.target.value)}
              />
            </Field>
            <Button onClick={load} disabled={busy || !proposalId.trim()}>
              Read proposal
            </Button>
          </div>
          <ErrorAlert error={error} />
          {proposal && (
            <>
              <KeyValues
                items={[
                  ["term", proposal.term_id],
                  ["status", <StatusBadge value={proposal.status} />],
                  ["base version", proposal.base_version_id ?? "none"],
                  ["requested by", proposal.requested_by],
                  ["approved by", proposal.approved_by ?? "nobody yet"],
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
                  {Object.entries(proposal.sections).map(([ref, write]) => (
                    <TableRow key={ref}>
                      <TableCell className="font-medium">
                        {ref} <span className="text-muted-foreground">({sectionIdOf(ref)})</span>
                      </TableCell>
                      <TableCell>{write.capacity}</TableCell>
                      <TableCell>{formatSectionWrite(write)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </>
          )}
        </CardContent>
      </Card>

      {proposal && (
        <Card>
          <CardHeader>
            <CardTitle>Edit one section's placement</CardTitle>
            <CardDescription>
              Set any of days, start time, end time, room or faculty; whatever is left blank keeps
              the section's current value. Days are comma separated (MON,WED); times are HH:MM.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="grid gap-3 md:grid-cols-3">
              <Field label="Section">
                <Select value={sectionRef} onValueChange={setSectionRef}>
                  <SelectTrigger aria-label="Section to edit">
                    <SelectValue placeholder="Choose a section" />
                  </SelectTrigger>
                  <SelectContent>
                    {Object.keys(proposal.sections).map((ref) => (
                      <SelectItem key={ref} value={ref}>
                        {ref}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label="Days (e.g. MON,WED)">
                <Input
                  aria-label="Teaching days"
                  value={days}
                  onChange={(event) => setDays(event.target.value)}
                />
              </Field>
              <Field label="Room id">
                <Input
                  aria-label="Room id"
                  value={roomId}
                  onChange={(event) => setRoomId(event.target.value)}
                />
              </Field>
              <Field label="Start (HH:MM)">
                <Input
                  aria-label="Start time"
                  placeholder="e.g. 10:00"
                  value={start}
                  onChange={(event) => setStart(event.target.value)}
                />
              </Field>
              <Field label="End (HH:MM)">
                <Input
                  aria-label="End time"
                  placeholder="e.g. 11:00"
                  value={end}
                  onChange={(event) => setEnd(event.target.value)}
                />
              </Field>
              <Field label="Faculty id">
                <Input
                  aria-label="Faculty id"
                  value={facultyId}
                  onChange={(event) => setFacultyId(event.target.value)}
                />
              </Field>
            </div>
            <Button onClick={submit} disabled={busy || !sectionRef}>
              Preview impact and propose the edit
            </Button>
            <p className="text-xs text-muted-foreground">
              The edit becomes a new unapproved proposal; it reaches PeopleSoft only after the
              Registrar approves it and an export runs.
            </p>
          </CardContent>
        </Card>
      )}

      {results.map((result) => (
        <div key={result.proposal_id} className="space-y-3">
          <Card>
            <CardHeader>
              <CardTitle>Edit proposal <StatusBadge value="PROPOSED" /></CardTitle>
              <CardDescription>{result.proposal_id}</CardDescription>
            </CardHeader>
            <CardContent>
              <KeyValues
                items={[
                  ["proposal", result.proposal_id],
                  ["solver gap record", result.gap_log_id],
                  ["requires approval", result.requires_approval ? "yes" : "no"],
                ]}
              />
            </CardContent>
          </Card>
          <ImpactReportCard impact={result.impact_preview} title="Impact preview" />
        </div>
      ))}
    </div>
  );
}

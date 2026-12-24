import { useState } from "react";

import {
  createProjection,
  errorMessage,
  getProjection,
  overrideProjection,
  TIER_ORDER,
  type ProjectionVersion,
} from "@/api/client";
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
import { Textarea } from "@/components/ui/textarea";
import { ErrorAlert, Field, KeyValues } from "@/components/workflow";

/**
 * `CHEM-101=6` lines -> `{ "CHEM-101": 6 }`. Every non-blank line must be a
 * course and a positive seat count; a line that is not is reported back so the
 * screen refuses the run instead of quietly falling back to the default
 * capacity for that course.
 */
function parseCapacityLines(text: string): {
  capacity: Record<string, number>;
  malformed: string[];
} {
  const capacity: Record<string, number> = {};
  const malformed: string[] = [];
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const parts = trimmed.split("=").map((part) => part.trim());
    const [courseId, seats] = parts;
    const value = Number(seats);
    if (
      parts.length !== 2 ||
      !courseId ||
      !seats ||
      !Number.isFinite(value) ||
      value <= 0
    ) {
      malformed.push(trimmed);
      continue;
    }
    capacity[courseId] = value;
  }
  return { capacity, malformed };
}

function tierCells(values: Partial<Record<string, number>> | undefined) {
  return TIER_ORDER.map((tier) => values?.[tier] ?? 0);
}

/**
 * Projection review: project a term, read per-course tiers, caps and unmet
 * demand with whatever gates the snapshot/setup could not evaluate, and override
 * a course's section count with a reason (which is a new projection version).
 */
export function ProjectionReview({ actorId }: { actorId: string }) {
  const [termId, setTermId] = useState("");
  const [snapshotId, setSnapshotId] = useState("");
  const [setupVersionId, setSetupVersionId] = useState("");
  const [capacityText, setCapacityText] = useState("");
  const [projection, setProjection] = useState<ProjectionVersion | null>(null);
  const [projectionId, setProjectionId] = useState("");
  const [overrideCourse, setOverrideCourse] = useState("");
  const [overrideSections, setOverrideSections] = useState("");
  const [overrideReason, setOverrideReason] = useState("");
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

  async function load(versionId: string) {
    const loaded = await getProjection(versionId, actorId);
    setProjection(loaded);
    setProjectionId(loaded.projection_version_id);
    setOverrideCourse(Object.keys(loaded.courses)[0] ?? "");
  }

  function projectTerm() {
    void run(async () => {
      const { capacity, malformed } = parseCapacityLines(capacityText);
      if (malformed.length > 0) {
        throw new Error(
          'Section capacity lines must be "COURSE=SEATS" with a positive number of seats; fix: ' +
            malformed.map((line) => JSON.stringify(line)).join(", "),
        );
      }
      const created = await createProjection(termId.trim(), actorId, {
        snapshot_id: snapshotId.trim() || undefined,
        setup_version_id: setupVersionId.trim() || undefined,
        section_capacity: capacity,
      });
      await load(created.projection_version_id);
    });
  }

  function readVersion() {
    void run(async () => {
      await load(projectionId.trim());
    });
  }

  function override() {
    void run(async () => {
      const sections = Number(overrideSections);
      if (!overrideSections.trim() || !Number.isInteger(sections) || sections < 0) {
        throw new Error("sections must be a whole, non-negative number");
      }
      const result = await overrideProjection(projectionId.trim(), actorId, {
        course_id: overrideCourse,
        sections,
        reason: overrideReason.trim(),
      });
      setOverrideReason("");
      await load(result.projection_version_id_new);
    });
  }

  const courses = projection ? Object.values(projection.courses) : [];

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Project a term</CardTitle>
          <CardDescription>
            The projection reads one frozen snapshot plus one published setup version. Snapshot
            and setup default to the term's latest when left empty.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-3">
            <Field label="Term id">
              <Input
                aria-label="Term id"
                placeholder="e.g. 2026-FALL"
                value={termId}
                onChange={(event) => setTermId(event.target.value)}
              />
            </Field>
            <Field label="Snapshot id (optional)">
              <Input
                aria-label="Snapshot id"
                value={snapshotId}
                onChange={(event) => setSnapshotId(event.target.value)}
              />
            </Field>
            <Field label="Setup version id (optional)">
              <Input
                aria-label="Setup version id"
                value={setupVersionId}
                onChange={(event) => setSetupVersionId(event.target.value)}
              />
            </Field>
          </div>
          <Field label="Seats per section, one course per line (optional): CHEM-101=6">
            <Textarea
              aria-label="Section capacity per course"
              placeholder={"CHEM-101=6\nMATH-101=6"}
              value={capacityText}
              onChange={(event) => setCapacityText(event.target.value)}
            />
          </Field>
          <div className="flex flex-wrap items-center gap-2">
            <Button onClick={projectTerm} disabled={busy || !termId.trim()}>
              Run projection
            </Button>
            <Input
              aria-label="Projection version id"
              className="max-w-sm"
              placeholder="or read a projection version id"
              value={projectionId}
              onChange={(event) => setProjectionId(event.target.value)}
            />
            <Button variant="outline" onClick={readVersion} disabled={busy || !projectionId.trim()}>
              Read version
            </Button>
          </div>
          <ErrorAlert error={error} />
        </CardContent>
      </Card>

      {projection && (
        <Card>
          <CardHeader>
            <CardTitle>Projection version {projection.version}</CardTitle>
            <CardDescription>
              {projection.projection_version_id}
              {projection.previous_version_id
                ? ` supersedes ${projection.previous_version_id}`
                : ""}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <KeyValues
              items={[
                ["term", projection.term_id],
                ["pinned snapshot", projection.snapshot_id],
                ["pinned setup version", projection.setup_version_id],
                ["created", `${projection.created_at} by ${projection.created_by}`],
                [
                  "source gaps",
                  projection.assumptions.source_gaps.join(", ") || "none",
                ],
                [
                  "override",
                  projection.override
                    ? `${projection.override.course_id}: ${projection.override.previous_sections} -> ${projection.override.sections} (${projection.override.reason})`
                    : "none",
                ],
              ]}
            />

            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Course</TableHead>
                  <TableHead>Sections</TableHead>
                  <TableHead>Capacity / section</TableHead>
                  <TableHead>Instructor cap</TableHead>
                  {TIER_ORDER.map((tier) => (
                    <TableHead key={tier}>{tier}</TableHead>
                  ))}
                  <TableHead>Unmet (all tiers)</TableHead>
                  <TableHead>Gates skipped</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {courses.map((course) => {
                  const unmetTotal = Object.values(course.unmet_by_tier).reduce(
                    (total, count) => total + (count ?? 0),
                    0,
                  );
                  const capacity = projection.assumptions.section_capacity[course.course_id];
                  const skipped = Object.entries(course.gates_skipped);
                  return (
                    <TableRow key={course.course_id}>
                      <TableCell className="font-medium">
                        {course.course_id}
                        {course.overridden ? " (overridden)" : ""}
                      </TableCell>
                      <TableCell>{course.sections}</TableCell>
                      <TableCell>
                        {capacity ? `${capacity.value} (${capacity.source})` : "-"}
                      </TableCell>
                      <TableCell>
                        {course.instructor_cap_applied ? "applied" : "not reached"}
                      </TableCell>
                      {tierCells(course.students_by_tier).map((count, index) => (
                        <TableCell key={TIER_ORDER[index]}>{count}</TableCell>
                      ))}
                      <TableCell>{unmetTotal}</TableCell>
                      <TableCell>
                        {skipped.length === 0
                          ? "none"
                          : skipped.map(([gate, why]) => `${gate}: ${why}`).join("; ")}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      )}

      {projection && (
        <Card>
          <CardHeader>
            <CardTitle>Override one course</CardTitle>
            <CardDescription>
              An override never edits a version: it appends a new one that supersedes it. The
              reason is mandatory and audited.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="grid gap-3 md:grid-cols-4">
              <Field label="Course">
                <Select value={overrideCourse} onValueChange={setOverrideCourse}>
                  <SelectTrigger aria-label="Course to override">
                    <SelectValue placeholder="Choose a course" />
                  </SelectTrigger>
                  <SelectContent>
                    {courses.map((course) => (
                      <SelectItem key={course.course_id} value={course.course_id}>
                        {course.course_id} ({course.sections} sections)
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label="Sections">
                <Input
                  aria-label="Override section count"
                  inputMode="numeric"
                  value={overrideSections}
                  onChange={(event) => setOverrideSections(event.target.value)}
                />
              </Field>
              <Field label="Reason" className="md:col-span-2">
                <Input
                  aria-label="Override reason"
                  placeholder="e.g. new lab cohort"
                  value={overrideReason}
                  onChange={(event) => setOverrideReason(event.target.value)}
                />
              </Field>
            </div>
            <Button
              onClick={override}
              disabled={busy || !overrideCourse || !overrideReason.trim()}
            >
              Override and read the new version
            </Button>
          </CardContent>
        </Card>
      )}
    </div>
  );
}

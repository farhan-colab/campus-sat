import { useEffect, useState } from "react";

import {
  errorMessage,
  getSetupDraft,
  importSetupCsv,
  publishSetup,
  putSetupDraft,
  validationIssues,
  type AvailabilityBlock,
  type FacultySetup,
  type ImportResult,
  type SetupDraft,
  type SetupPublishResult,
  type ValidationIssue,
} from "@/api/client";
import { Alert } from "@/components/ui/alert";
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
  clockToMinutes,
  minutesToClock,
} from "@/components/workflow";

/** One faculty member as the editable row of the setup form. */
interface FacultyRow {
  id: string;
  courses: string;
  contact_hour_limit: string;
  preferred_days: string;
  /** Blackout windows as `DAY HH:MM-HH:MM`, one per `;`/newline. */
  unavailable: string;
}

/** One CGPA unit-cap band as an editable row. */
interface UnitCapRow {
  min_cgpa: string;
  max_units: string;
}

interface PartitionTexts {
  building_campuses: string;
  building_programs: string;
  room_course_types: string;
}

const EMPTY_PARTITIONS: PartitionTexts = {
  building_campuses: "",
  building_programs: "",
  room_course_types: "",
};

function splitList(text: string): string[] {
  return text
    .split(",")
    .map((entry) => entry.trim())
    .filter(Boolean);
}

function splitWords(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((entry) => entry.trim())
    .filter(Boolean);
}

function linesOf(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

function formatPartitionLines(map: Record<string, string[]>): string {
  return Object.entries(map)
    .map(([key, values]) => `${key}: ${values.join(", ")}`)
    .join("\n");
}

function parsePartitionLines(
  text: string,
  path: string,
  issues: ValidationIssue[],
): Record<string, string[]> {
  const map: Record<string, string[]> = {};
  for (const line of linesOf(text)) {
    const index = line.indexOf(":");
    if (index < 0) {
      issues.push({ path, reason: `line ${JSON.stringify(line)} is not "key: value1, value2"` });
      continue;
    }
    const key = line.slice(0, index).trim();
    if (!key) {
      issues.push({ path, reason: `line ${JSON.stringify(line)} has no key before ":"` });
      continue;
    }
    const values = splitList(line.slice(index + 1));
    map[key] = Array.from(new Set([...(map[key] ?? []), ...values]));
  }
  return map;
}

function formatStudyPlanLines(plans: Record<string, Record<string, string[]>>): string {
  const lines: string[] = [];
  for (const [program, levels] of Object.entries(plans)) {
    for (const [level, courses] of Object.entries(levels)) {
      lines.push(`${program} | ${level} | ${courses.join(", ")}`);
    }
  }
  return lines.join("\n");
}

function parseStudyPlanLines(
  text: string,
  issues: ValidationIssue[],
): Record<string, Record<string, string[]>> {
  const plans: Record<string, Record<string, string[]>> = {};
  for (const line of linesOf(text)) {
    const parts = line.split("|").map((part) => part.trim());
    if (parts.length !== 3 || !parts[0] || !parts[1]) {
      issues.push({
        path: "study_plans",
        reason: `line ${JSON.stringify(line)} is not "program | level | course1, course2"`,
      });
      continue;
    }
    const [program, level, courses] = parts;
    const levels = (plans[program] ??= {});
    levels[level] = splitList(courses);
  }
  return plans;
}

function formatUnavailable(blocks: AvailabilityBlock[]): string {
  return blocks
    .map(
      (block) =>
        `${block.day} ${minutesToClock(block.start_min)}-${minutesToClock(block.end_min)}`,
    )
    .join("; ");
}

function parseUnavailable(
  text: string,
): { blocks: AvailabilityBlock[]; bad: string[] } {
  const blocks: AvailabilityBlock[] = [];
  const bad: string[] = [];
  for (const raw of text
    .split(/[;\n]+/)
    .map((entry) => entry.trim())
    .filter(Boolean)) {
    const parts = raw.split(/\s+/);
    const day = parts[0];
    const window = parts[1];
    const [startClock, endClock] = (window ?? "").split("-");
    const start = startClock ? clockToMinutes(startClock) : null;
    const end = endClock ? clockToMinutes(endClock) : null;
    if (!day || start === null || end === null) {
      bad.push(raw);
      continue;
    }
    blocks.push({ day, start_min: start, end_min: end });
  }
  return { blocks, bad };
}

function facultyRowsOf(faculty: FacultySetup[]): FacultyRow[] {
  return faculty.map((member) => ({
    id: member.id,
    courses: member.courses.join(", "),
    contact_hour_limit: String(member.contact_hour_limit),
    preferred_days: (member.preferred_days ?? []).join(", "),
    unavailable: formatUnavailable(member.unavailable ?? []),
  }));
}

function unitCapRowsOf(draft: SetupDraft): UnitCapRow[] {
  return draft.unit_caps.map((band) => ({
    min_cgpa: String(band.min_cgpa),
    max_units: String(band.max_units),
  }));
}

/**
 * One-time setup master data (PRD §6): resource partitions, study-plan level
 * maps, faculty qualifications/availability/contact-hour limits and CGPA
 * unit-cap bands, plus CSV bulk import. Validation runs before anything is
 * saved: the screen lists every field reason the draft is refused with, and
 * every CSV row that did not load is shown with its file line and reason.
 */
export function Setup({ actorId }: { actorId: string }) {
  const [termId, setTermId] = useState("");
  const [snapshotId, setSnapshotId] = useState("");
  const [partitions, setPartitions] = useState<PartitionTexts>(EMPTY_PARTITIONS);
  const [studyPlanText, setStudyPlanText] = useState("");
  const [facultyRows, setFacultyRows] = useState<FacultyRow[]>([]);
  const [unitCapRows, setUnitCapRows] = useState<UnitCapRow[]>([]);
  const [issues, setIssues] = useState<ValidationIssue[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [published, setPublished] = useState<SetupPublishResult | null>(null);
  const [csvText, setCsvText] = useState("room,course_type\n");
  const [importResult, setImportResult] = useState<ImportResult | null>(null);
  const [busy, setBusy] = useState(false);

  function applyDraft(draft: SetupDraft) {
    setPartitions({
      building_campuses: formatPartitionLines(draft.partitions.building_campuses),
      building_programs: formatPartitionLines(draft.partitions.building_programs),
      room_course_types: formatPartitionLines(draft.partitions.room_course_types),
    });
    setStudyPlanText(formatStudyPlanLines(draft.study_plans));
    setFacultyRows(facultyRowsOf(draft.faculty));
    setUnitCapRows(unitCapRowsOf(draft));
  }

  async function loadDraft() {
    setBusy(true);
    try {
      applyDraft(await getSetupDraft(actorId, termId.trim() || undefined));
      setIssues([]);
      setError(null);
      setNotice(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    void loadDraft();
    // Load once for the acting user; a term is applied with the "Load draft" button.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [actorId]);

  function params() {
    return {
      term_id: termId.trim() || undefined,
      snapshot_id: snapshotId.trim() || undefined,
    };
  }

  /** The structured draft the form's text areas describe, plus any parse reasons. */
  function buildDraft(): { draft: SetupDraft; parseIssues: ValidationIssue[] } {
    const parseIssues: ValidationIssue[] = [];
    const parsedPartitions = {
      building_campuses: parsePartitionLines(
        partitions.building_campuses,
        "partitions.building_campuses",
        parseIssues,
      ),
      building_programs: parsePartitionLines(
        partitions.building_programs,
        "partitions.building_programs",
        parseIssues,
      ),
      room_course_types: parsePartitionLines(
        partitions.room_course_types,
        "partitions.room_course_types",
        parseIssues,
      ),
    };
    const studyPlans = parseStudyPlanLines(studyPlanText, parseIssues);

    const faculty: FacultySetup[] = [];
    facultyRows.forEach((row, index) => {
      const id = row.id.trim();
      const path = `faculty.${id || `#${index + 1}`}`;
      const limit = Number(row.contact_hour_limit);
      if (row.contact_hour_limit.trim() === "" || !Number.isInteger(limit)) {
        parseIssues.push({
          path,
          reason: `contact_hour_limit ${JSON.stringify(row.contact_hour_limit)} is not a whole number`,
        });
      }
      const { blocks, bad } = parseUnavailable(row.unavailable);
      for (const entry of bad) {
        parseIssues.push({
          path: `${path}.unavailable`,
          reason: `${JSON.stringify(entry)} is not "DAY HH:MM-HH:MM"`,
        });
      }
      const member: FacultySetup = {
        id,
        courses: splitList(row.courses),
        contact_hour_limit: Number.isInteger(limit) ? limit : 0,
      };
      const preferred = splitWords(row.preferred_days);
      if (preferred.length) member.preferred_days = preferred;
      if (blocks.length) member.unavailable = blocks;
      faculty.push(member);
    });

    const unitCaps = [];
    for (const [index, row] of unitCapRows.entries()) {
      const minCgpa = Number(row.min_cgpa);
      const maxUnits = Number(row.max_units);
      if (row.min_cgpa.trim() === "" || Number.isNaN(minCgpa)) {
        parseIssues.push({
          path: `unit_caps.${row.min_cgpa || index}`,
          reason: `min_cgpa ${JSON.stringify(row.min_cgpa)} is not a number`,
        });
      }
      if (row.max_units.trim() === "" || !Number.isInteger(maxUnits)) {
        parseIssues.push({
          path: `unit_caps.${row.min_cgpa || index}`,
          reason: `max_units ${JSON.stringify(row.max_units)} is not a whole number`,
        });
      }
      if (!Number.isNaN(minCgpa) && Number.isInteger(maxUnits)) {
        unitCaps.push({ min_cgpa: minCgpa, max_units: maxUnits });
      }
    }

    return {
      draft: {
        partitions: parsedPartitions,
        study_plans: studyPlans,
        faculty,
        unit_caps: unitCaps,
      },
      parseIssues,
    };
  }

  function saveDraft() {
    const { draft, parseIssues } = buildDraft();
    if (parseIssues.length) {
      // Validation errors are surfaced before anything is sent or saved.
      setIssues(parseIssues);
      setError(null);
      setNotice("Not saved: fix the validation errors first.");
      return;
    }
    setBusy(true);
    void (async () => {
      try {
        const saved = await putSetupDraft(actorId, draft, params());
        applyDraft(saved);
        setIssues([]);
        setError(null);
        setNotice("Draft validated and saved.");
      } catch (err) {
        setIssues(validationIssues(err));
        setError(null);
        setNotice("Not saved: the draft failed validation.");
      } finally {
        setBusy(false);
      }
    })();
  }

  function publish() {
    const { draft, parseIssues } = buildDraft();
    if (parseIssues.length) {
      // Publishing must never silently ignore what is on screen: a parse error
      // stops it before anything is sent, exactly like Save draft.
      setIssues(parseIssues);
      setError(null);
      setPublished(null);
      setNotice("Not published: fix the validation errors first.");
      return;
    }
    setBusy(true);
    void (async () => {
      try {
        // What is published is what the form shows: validate and save the draft
        // first, then publish that saved draft. Either step failing aborts.
        const saved = await putSetupDraft(actorId, draft, params());
        applyDraft(saved);
        const result = await publishSetup(actorId, params());
        setPublished(result);
        setIssues([]);
        setError(null);
        setNotice("Published: a new immutable setup version is in force.");
      } catch (err) {
        setIssues(validationIssues(err));
        setError(null);
        setPublished(null);
        setNotice("Not published.");
      } finally {
        setBusy(false);
      }
    })();
  }

  function runImport() {
    if (!csvText.trim()) return;
    setBusy(true);
    void (async () => {
      try {
        const result = await importSetupCsv(actorId, csvText, params());
        setImportResult(result);
        setError(null);
        setNotice(
          `CSV import: ${result.loaded} row${result.loaded === 1 ? "" : "s"} loaded, ` +
            `${result.rejected.length} rejected.`,
        );
        if (result.loaded > 0) await loadDraft();
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(false);
      }
    })();
  }

  function updateFaculty(index: number, changes: Partial<FacultyRow>) {
    setFacultyRows((rows) =>
      rows.map((row, position) => (position === index ? { ...row, ...changes } : row)),
    );
  }

  function updateUnitCap(index: number, changes: Partial<UnitCapRow>) {
    setUnitCapRows((rows) =>
      rows.map((row, position) => (position === index ? { ...row, ...changes } : row)),
    );
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Setup terms and snapshot</CardTitle>
          <CardDescription>
            Validation is pinned to one term's snapshot: the Registrar's setup rules are checked
            against the rooms, programs, courses and faculty that snapshot holds.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-[1fr_1fr_auto] md:items-end">
            <Field label="Term id">
              <Input
                aria-label="Setup term id"
                placeholder="e.g. 2026-FALL"
                value={termId}
                onChange={(event) => setTermId(event.target.value)}
              />
            </Field>
            <Field label="Snapshot id (optional)">
              <Input
                aria-label="Setup snapshot id"
                placeholder="default: the term's latest snapshot"
                value={snapshotId}
                onChange={(event) => setSnapshotId(event.target.value)}
              />
            </Field>
            <Button variant="outline" onClick={() => void loadDraft()} disabled={busy}>
              Load draft
            </Button>
          </div>
          <ErrorAlert error={error} />
          {notice && (
            <Alert variant={issues.length > 0 ? "destructive" : "default"}>{notice}</Alert>
          )}
          {issues.length > 0 && (
            <Alert variant="destructive">
              <p className="mb-1 font-medium">Validation errors (nothing was saved)</p>
              <ul className="list-disc space-y-1 pl-4 text-xs">
                {issues.map((issue, index) => (
                  <li key={`${issue.path}-${index}`}>
                    <span className="font-mono">{issue.path || "(request)"}</span>:{" "}
                    {issue.reason}
                  </li>
                ))}
              </ul>
            </Alert>
          )}
          {published && (
            <KeyValues
              items={[
                ["setup version", published.setup_version_id],
                ["published at", published.published_at],
                ["published by", published.published_by],
              ]}
            />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Resource partitions</CardTitle>
          <CardDescription>
            Registrar-curated eligibility layered over IB: building ↔ campus, building ↔
            programme, and room ↔ allowed course types (chemistry labs host chemistry only). One
            mapping per line as <span className="font-mono">key: value1, value2</span>.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 md:grid-cols-3">
            <Field label="Building ↔ campuses">
              <Textarea
                aria-label="Building campuses"
                placeholder={"B01: C01"}
                value={partitions.building_campuses}
                onChange={(event) =>
                  setPartitions((current) => ({
                    ...current,
                    building_campuses: event.target.value,
                  }))
                }
              />
            </Field>
            <Field label="Building ↔ programmes">
              <Textarea
                aria-label="Building programmes"
                placeholder={"B01: P1, P2"}
                value={partitions.building_programs}
                onChange={(event) =>
                  setPartitions((current) => ({
                    ...current,
                    building_programs: event.target.value,
                  }))
                }
              />
            </Field>
            <Field label="Room ↔ allowed course types">
              <Textarea
                aria-label="Room course types"
                placeholder={"B01-R1: CS, PHY\nB01-LAB1: PHY"}
                value={partitions.room_course_types}
                onChange={(event) =>
                  setPartitions((current) => ({
                    ...current,
                    room_course_types: event.target.value,
                  }))
                }
              />
            </Field>
          </div>

          <Field label="Study-plan level maps (program | level | courses)">
            <Textarea
              aria-label="Study plan maps"
              placeholder={"P1 | 1 | CS101, MATH101\nP1 | 2 | CS201"}
              value={studyPlanText}
              onChange={(event) => setStudyPlanText(event.target.value)}
            />
          </Field>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Faculty setup</CardTitle>
          <CardDescription>
            Qualifications, semester contact-hour limits, preferred teaching days and declared
            unavailability (blackouts). Blackouts are <span className="font-mono">DAY HH:MM-HH:MM</span>{" "}
            windows separated by <span className="font-mono">;</span>.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Faculty id</TableHead>
                <TableHead>Qualified courses</TableHead>
                <TableHead>Contact-hour limit</TableHead>
                <TableHead>Preferred days</TableHead>
                <TableHead>Unavailable windows</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {facultyRows.map((row, index) => (
                <TableRow key={`faculty-${index}`}>
                  <TableCell>
                    <Input
                      aria-label={`Faculty ${index + 1} id`}
                      value={row.id}
                      onChange={(event) => updateFaculty(index, { id: event.target.value })}
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Faculty ${index + 1} courses`}
                      placeholder="CS101, MATH101"
                      value={row.courses}
                      onChange={(event) => updateFaculty(index, { courses: event.target.value })}
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Faculty ${index + 1} contact-hour limit`}
                      value={row.contact_hour_limit}
                      onChange={(event) =>
                        updateFaculty(index, { contact_hour_limit: event.target.value })
                      }
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Faculty ${index + 1} preferred days`}
                      placeholder="MON, WED"
                      value={row.preferred_days}
                      onChange={(event) =>
                        updateFaculty(index, { preferred_days: event.target.value })
                      }
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Faculty ${index + 1} unavailable windows`}
                      placeholder="MON 09:00-12:00; TUE 13:00-15:00"
                      value={row.unavailable}
                      onChange={(event) =>
                        updateFaculty(index, { unavailable: event.target.value })
                      }
                    />
                  </TableCell>
                  <TableCell>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() =>
                        setFacultyRows((rows) => rows.filter((_, position) => position !== index))
                      }
                    >
                      Remove
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <Button
            variant="outline"
            size="sm"
            onClick={() =>
              setFacultyRows((rows) => [
                ...rows,
                {
                  id: "",
                  courses: "",
                  contact_hour_limit: "0",
                  preferred_days: "",
                  unavailable: "",
                },
              ])
            }
          >
            Add faculty
          </Button>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>CGPA unit-cap bands</CardTitle>
          <CardDescription>
            The term unit cap each CGPA band allows (PRD §6.2); the projection reads the bands,
            never a hardcoded cap.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Minimum CGPA</TableHead>
                <TableHead>Maximum units</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {unitCapRows.map((row, index) => (
                <TableRow key={`unit-cap-${index}`}>
                  <TableCell>
                    <Input
                      aria-label={`Unit cap ${index + 1} minimum CGPA`}
                      value={row.min_cgpa}
                      onChange={(event) => updateUnitCap(index, { min_cgpa: event.target.value })}
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Unit cap ${index + 1} maximum units`}
                      value={row.max_units}
                      onChange={(event) => updateUnitCap(index, { max_units: event.target.value })}
                    />
                  </TableCell>
                  <TableCell>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() =>
                        setUnitCapRows((rows) => rows.filter((_, position) => position !== index))
                      }
                    >
                      Remove
                    </Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => setUnitCapRows((rows) => [...rows, { min_cgpa: "0", max_units: "18" }])}
            >
              Add band
            </Button>
            <Button onClick={saveDraft} disabled={busy}>
              Save draft (validated)
            </Button>
            <Button variant="outline" onClick={publish} disabled={busy}>
              Publish setup version
            </Button>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>CSV bulk import</CardTitle>
          <CardDescription>
            Secondary path under the same validator: header{" "}
            <span className="font-mono">room,course_type</span>. Valid rows load; every rejected
            row is listed with its file line number and the reason.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <Field label="CSV rows">
            <Textarea
              aria-label="Setup CSV"
              rows={5}
              value={csvText}
              onChange={(event) => setCsvText(event.target.value)}
            />
          </Field>
          <Button onClick={runImport} disabled={busy || !csvText.trim()}>
            Import CSV
          </Button>
          {importResult && (
            <div className="space-y-2">
              <KeyValues
                items={[
                  ["rows loaded", importResult.loaded],
                  ["rows rejected", importResult.rejected.length],
                ]}
              />
              {importResult.rejected.length > 0 && (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>File line</TableHead>
                      <TableHead>Why the row was rejected</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {importResult.rejected.map((row) => (
                      <TableRow key={`rejected-${row.row}`}>
                        <TableCell className="font-medium">{row.row}</TableCell>
                        <TableCell>{row.reason}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

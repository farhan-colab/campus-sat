import { useEffect, useState } from "react";

import {
  errorMessage,
  getConstraintConfig,
  getWeightProfiles,
  publishConstraintConfig,
  putConstraintConfig,
  putWeightProfiles,
  validationIssues,
  type ConstraintConfigView,
  type ConstraintDef,
  type ConstraintKind,
  type ValidationIssue,
  type WeightProfile,
  type WeightProfilesView,
} from "@/api/client";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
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
  Issues,
  KeyValues,
  clockToMinutes,
  minutesToClock,
  splitList,
} from "@/components/workflow";

/** One constraint as the editable row of the configuration form. */
interface ConstraintRow {
  key: string;
  statement: string;
  kind: ConstraintKind;
  weight: string;
  enabled: boolean;
  effective_from: string;
  parameters: ParamRow[];
}

/** One parameter value as editable text, with the shape it parses back to. */
interface ParamRow {
  name: string;
  value: string;
  shape: "number" | "days" | "slots" | "json";
}

interface ProfileRow {
  id: string;
  name: string;
  /** Known weight key -> editable number text ("" means the key is unset). */
  weights: Record<string, string>;
}

/** The weight keys a profile may set (PRD §9.5), in display order. */
const WEIGHT_KEYS = [
  "preference",
  "spread",
  "time_shift_per_student",
  "day_change_per_student",
  "overload_allowed",
];

const DEFAULT_WEIGHTS: Record<string, string> = {
  preference: "1",
  spread: "1",
  time_shift_per_student: "10",
  day_change_per_student: "50",
  overload_allowed: "1",
};

/** A real calendar date as `YYYY-MM-DD`; `2027-02-30` is not one. */
function isIsoDate(text: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return false;
  const date = new Date(`${text}T00:00:00Z`);
  return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === text;
}

function paramRowOf(name: string, value: unknown): ParamRow {
  if (typeof value === "number") {
    return { name, value: String(value), shape: "number" };
  }
  if (Array.isArray(value) && value.every((entry) => typeof entry === "string")) {
    return { name, value: (value as string[]).join(", "), shape: "days" };
  }
  if (
    Array.isArray(value) &&
    value.every((entry) => Array.isArray(entry) && entry.length === 2)
  ) {
    const slots = (value as number[][]).map(
      ([start, end]) => `${minutesToClock(start)}-${minutesToClock(end)}`,
    );
    return { name, value: slots.join(", "), shape: "slots" };
  }
  // Unknown shapes stay read-only as their raw JSON (`shape: "json"`), so they
  // survive a save untouched and nothing is silently lost.
  return { name, value: JSON.stringify(value), shape: "json" };
}

function constraintRowsOf(defs: ConstraintDef[]): ConstraintRow[] {
  return defs.map((definition) => ({
    key: definition.key,
    statement: definition.statement,
    kind: definition.kind,
    weight: String(definition.weight),
    enabled: definition.enabled,
    effective_from: definition.effective_from,
    parameters: Object.entries(definition.parameters ?? {}).map(([name, value]) =>
      paramRowOf(name, value),
    ),
  }));
}

function parseParam(row: ParamRow, path: string, issues: ValidationIssue[]): unknown {
  if (row.shape === "number") {
    const value = Number(row.value);
    if (row.value.trim() === "" || Number.isNaN(value)) {
      issues.push({ path, reason: `${row.name} ${JSON.stringify(row.value)} is not a number` });
      return 0;
    }
    return value;
  }
  if (row.shape === "slots") {
    const slots: number[][] = [];
    for (const entry of splitList(row.value)) {
      const [startClock, endClock] = entry.split("-");
      const start = startClock ? clockToMinutes(startClock) : null;
      const end = endClock ? clockToMinutes(endClock) : null;
      if (start === null || end === null) {
        issues.push({
          path,
          reason: `${row.name}: ${JSON.stringify(entry)} is not "HH:MM-HH:MM"`,
        });
        continue;
      }
      slots.push([start, end]);
    }
    return slots;
  }
  if (row.shape === "json") {
    try {
      return JSON.parse(row.value);
    } catch {
      issues.push({ path, reason: `${row.name} ${JSON.stringify(row.value)} is not valid JSON` });
      return null;
    }
  }
  return splitList(row.value);
}

function constraintDefOf(
  row: ConstraintRow,
  issues: ValidationIssue[],
): ConstraintDef {
  const path = `constraints.${row.key}`;
  const weight = Number(row.weight);
  if (row.weight.trim() === "" || Number.isNaN(weight)) {
    issues.push({ path: `${path}.weight`, reason: `weight ${JSON.stringify(row.weight)} is not a number` });
  }
  if (!isIsoDate(row.effective_from)) {
    issues.push({
      path: `${path}.effective_from`,
      reason: `effective_from ${JSON.stringify(row.effective_from)} is not a real date (YYYY-MM-DD)`,
    });
  }
  const parameters: Record<string, unknown> = {};
  for (const param of row.parameters) {
    parameters[param.name] = parseParam(param, `${path}.parameters`, issues);
  }
  return {
    key: row.key,
    statement: row.statement,
    kind: row.kind,
    weight: Number.isNaN(weight) ? 0 : weight,
    enabled: row.enabled,
    parameters,
    effective_from: row.effective_from,
  };
}

function profileRowsOf(view: WeightProfilesView): ProfileRow[] {
  return view.profiles.map((profile) => {
    const keys = Array.from(new Set([...WEIGHT_KEYS, ...Object.keys(profile.weights)]));
    const weights: Record<string, string> = {};
    for (const key of keys) {
      weights[key] = profile.weights[key] === undefined ? "" : String(profile.weights[key]);
    }
    return { id: profile.id, name: profile.name, weights };
  });
}

/**
 * Institute configuration (PRD §8, P3): the per-constraint taxonomy and the
 * weight profiles, both editable configuration, versioned and audited.
 *
 * The constraint list shows every constraint's statement, hard/soft status,
 * weight, enabled flag, parameters and effective date. An edit is saved as a
 * draft and published as a new immutable, effective-dated version; the version
 * history below it is read-only. The weight-profile editor edits the named
 * weight sets the options comparison runs.
 */
export function InstituteConfig({ actorId }: { actorId: string }) {
  const [view, setView] = useState<ConstraintConfigView | null>(null);
  const [rows, setRows] = useState<ConstraintRow[]>([]);
  const [profilesView, setProfilesView] = useState<WeightProfilesView | null>(null);
  const [profileRows, setProfileRows] = useState<ProfileRow[]>([]);
  const [constraintIssues, setConstraintIssues] = useState<ValidationIssue[]>([]);
  const [profileIssues, setProfileIssues] = useState<ValidationIssue[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function refresh() {
    setBusy(true);
    try {
      const config = await getConstraintConfig(actorId);
      const weights = await getWeightProfiles(actorId);
      setView(config);
      setRows(constraintRowsOf(config.constraints));
      setProfilesView(weights);
      setProfileRows(profileRowsOf(weights));
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    void refresh();
    // Refresh once for the acting user; saves refresh the view themselves.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [actorId]);

  function updateRow(index: number, changes: Partial<ConstraintRow>) {
    setRows((current) =>
      current.map((row, position) => (position === index ? { ...row, ...changes } : row)),
    );
  }

  function updateParam(index: number, paramIndex: number, value: string) {
    setRows((current) =>
      current.map((row, position) =>
        position === index
          ? {
              ...row,
              parameters: row.parameters.map((param, p) =>
                p === paramIndex ? { ...param, value } : param,
              ),
            }
          : row,
      ),
    );
  }

  function editedConstraints(): { defs: ConstraintDef[]; issues: ValidationIssue[] } {
    const issues: ValidationIssue[] = [];
    const defs = rows.map((row) => constraintDefOf(row, issues));
    return { defs, issues };
  }

  async function saveDraft(): Promise<boolean> {
    const { defs, issues } = editedConstraints();
    if (issues.length) {
      setConstraintIssues(issues);
      setNotice("Not saved: fix the validation errors first.");
      return false;
    }
    setBusy(true);
    try {
      const saved = await putConstraintConfig(actorId, defs);
      setView(saved);
      setRows(constraintRowsOf(saved.constraints));
      setConstraintIssues([]);
      setError(null);
      setNotice("Draft validated and saved.");
      return true;
    } catch (err) {
      setConstraintIssues(validationIssues(err));
      setNotice("Not saved: the draft failed validation.");
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function publish() {
    const wasSaved = await saveDraft();
    if (!wasSaved) return;
    setBusy(true);
    try {
      const version = await publishConstraintConfig(actorId);
      await refresh();
      setConstraintIssues([]);
      setNotice(
        `Published constraint configuration v${version.version} (effective ${version.effective_from}); ` +
          "it is immutable and audited.",
      );
    } catch (err) {
      setConstraintIssues(validationIssues(err));
      setNotice("Not published.");
    } finally {
      setBusy(false);
    }
  }

  function updateProfile(index: number, changes: Partial<ProfileRow>) {
    setProfileRows((current) =>
      current.map((row, position) => (position === index ? { ...row, ...changes } : row)),
    );
  }

  function updateWeight(index: number, key: string, value: string) {
    setProfileRows((current) =>
      current.map((row, position) =>
        position === index ? { ...row, weights: { ...row.weights, [key]: value } } : row,
      ),
    );
  }

  function profilesForSave(): { profiles: WeightProfile[]; issues: ValidationIssue[] } {
    const issues: ValidationIssue[] = [];
    const profiles: WeightProfile[] = profileRows.map((row, index) => {
      const weights: Record<string, number> = {};
      for (const [key, text] of Object.entries(row.weights)) {
        if (text.trim() === "") continue;
        const value = Number(text);
        if (Number.isNaN(value)) {
          issues.push({
            path: `profiles.${row.id || index}.${key}`,
            reason: `${key} ${JSON.stringify(text)} is not a number`,
          });
          continue;
        }
        weights[key] = value;
      }
      return { id: row.id.trim(), name: row.name.trim(), weights };
    });
    return { profiles, issues };
  }

  async function saveProfiles() {
    const { profiles, issues } = profilesForSave();
    if (issues.length) {
      setProfileIssues(issues);
      setNotice("Weight profiles not saved: fix the validation errors first.");
      return;
    }
    setBusy(true);
    try {
      const saved = await putWeightProfiles(actorId, profiles);
      setProfilesView(saved);
      setProfileRows(profileRowsOf(saved));
      setProfileIssues([]);
      setError(null);
      setNotice(`Weight profiles saved as version ${saved.version}.`);
    } catch (err) {
      setProfileIssues(validationIssues(err));
      setNotice("Weight profiles not saved: the API refused the set.");
    } finally {
      setBusy(false);
    }
  }

  const weightKeys =
    profileRows.length > 0
      ? Array.from(new Set([...WEIGHT_KEYS, ...Object.keys(profileRows[0].weights)]))
      : WEIGHT_KEYS;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Constraint configuration</CardTitle>
          <CardDescription>
            Every constraint is per-institute configuration - statement, hard or soft, weight,
            enabled, parameters and effective date - never hardcoded in the solver. Saving edits
            the draft; publishing freezes a new immutable, effective-dated, audited version.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <ErrorAlert error={error} />
          {view && (
            <KeyValues
              items={[
                [
                  "current published version",
                  view.current
                    ? `v${view.current.version} (${view.current.version_id}) - effective ${view.current.effective_from}`
                    : "none yet - the frozen default taxonomy is in force",
                ],
                ["versions published", view.versions.length],
              ]}
            />
          )}
          {notice && <Alert>{notice}</Alert>}
          <Issues issues={constraintIssues} title="Constraint configuration rejected" />

          <div className="flex flex-wrap gap-2">
            <Button onClick={() => void saveDraft()} disabled={busy || rows.length === 0}>
              Save draft (validated)
            </Button>
            <Button variant="outline" onClick={() => void publish()} disabled={busy || rows.length === 0}>
              Publish new version
            </Button>
            <Button variant="ghost" onClick={() => void refresh()} disabled={busy}>
              Reload
            </Button>
          </div>

          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Constraint</TableHead>
                <TableHead>Statement</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Weight</TableHead>
                <TableHead>Enabled</TableHead>
                <TableHead>Parameters</TableHead>
                <TableHead>Effective from</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row, index) => (
                <TableRow key={row.key}>
                  <TableCell className="align-top font-mono text-xs">{row.key}</TableCell>
                  <TableCell className="max-w-md align-top text-xs">{row.statement}</TableCell>
                  <TableCell className="align-top">
                    <Select
                      value={row.kind}
                      onValueChange={(value) =>
                        updateRow(index, { kind: value as ConstraintKind })
                      }
                    >
                      <SelectTrigger aria-label={`${row.key} kind`} className="w-24">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="hard">hard</SelectItem>
                        <SelectItem value="soft">soft</SelectItem>
                      </SelectContent>
                    </Select>
                  </TableCell>
                  <TableCell className="align-top">
                    <Input
                      aria-label={`${row.key} weight`}
                      className="w-24"
                      value={row.weight}
                      onChange={(event) => updateRow(index, { weight: event.target.value })}
                    />
                  </TableCell>
                  <TableCell className="align-top">
                    <label className="flex items-center gap-2 text-xs">
                      <input
                        type="checkbox"
                        aria-label={`${row.key} enabled`}
                        checked={row.enabled}
                        onChange={(event) => updateRow(index, { enabled: event.target.checked })}
                      />
                      {row.enabled ? "on" : "off"}
                    </label>
                  </TableCell>
                  <TableCell className="align-top">
                    {row.parameters.length === 0 ? (
                      <span className="text-xs text-muted-foreground">-</span>
                    ) : (
                      <div className="space-y-1">
                        {row.parameters.map((param, paramIndex) => (
                          <label key={param.name} className="block text-xs">
                            <span className="font-mono text-muted-foreground">
                              {param.name}
                              {param.shape === "json" ? " (JSON, read-only)" : ""}
                            </span>
                            <Input
                              aria-label={`${row.key} ${param.name}`}
                              className="mt-1 h-8"
                              value={param.value}
                              readOnly={param.shape === "json"}
                              onChange={
                                param.shape === "json"
                                  ? undefined
                                  : (event) =>
                                      updateParam(index, paramIndex, event.target.value)
                              }
                            />
                          </label>
                        ))}
                      </div>
                    )}
                  </TableCell>
                  <TableCell className="align-top">
                    <Input
                      aria-label={`${row.key} effective from`}
                      type="date"
                      className="w-36"
                      value={row.effective_from}
                      onChange={(event) =>
                        updateRow(index, { effective_from: event.target.value })
                      }
                    />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Version history</CardTitle>
          <CardDescription>
            Published versions are immutable: what a solve pinned is always what it scored with.
            The latest version is the current configuration.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {view && view.versions.length === 0 && (
            <p className="text-sm text-muted-foreground">No version has been published yet.</p>
          )}
          {view && view.versions.length > 0 && (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Version</TableHead>
                  <TableHead>Effective from</TableHead>
                  <TableHead>Published at</TableHead>
                  <TableHead>Published by</TableHead>
                  <TableHead>Constraints</TableHead>
                  <TableHead>Details</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {view.versions.map((version) => (
                  <TableRow key={version.version_id}>
                    <TableCell className="font-medium">
                      v{version.version}{" "}
                      {view.current?.version_id === version.version_id && (
                        <Badge variant="success">current</Badge>
                      )}
                    </TableCell>
                    <TableCell>{version.effective_from}</TableCell>
                    <TableCell className="whitespace-nowrap">{version.published_at}</TableCell>
                    <TableCell>{version.published_by}</TableCell>
                    <TableCell>
                      {version.constraints.filter((entry) => entry.enabled).length} enabled of{" "}
                      {version.constraints.length}
                    </TableCell>
                    <TableCell>
                      <details className="text-xs">
                        <summary className="cursor-pointer text-muted-foreground">Frozen rows</summary>
                        <pre className="mt-1 max-h-56 overflow-auto rounded-md bg-muted p-2">
                          {JSON.stringify(
                            version.constraints.map((entry) => ({
                              key: entry.key,
                              kind: entry.kind,
                              weight: entry.weight,
                              enabled: entry.enabled,
                              parameters: entry.parameters,
                              effective_from: entry.effective_from,
                            })),
                            null,
                            2,
                          )}
                        </pre>
                      </details>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Weight profiles</CardTitle>
          <CardDescription>
            The named soft-objective weight sets the options comparison runs (PRD §9.5). Each
            profile is one solver pass over the same snapshot; saving replaces the set as a new
            version.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          {profilesView && (
            <KeyValues
              items={[
                [
                  "saved version",
                  profilesView.version === null
                    ? "none yet - the built-in default set is in force"
                    : `v${profilesView.version} by ${profilesView.updated_by}`,
                ],
              ]}
            />
          )}
          <Issues issues={profileIssues} title="Weight profiles rejected" />
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Profile id</TableHead>
                <TableHead>Name</TableHead>
                {weightKeys.map((key) => (
                  <TableHead key={key}>{key}</TableHead>
                ))}
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {profileRows.map((row, index) => (
                <TableRow key={`profile-${index}`}>
                  <TableCell>
                    <Input
                      aria-label={`Profile ${index + 1} id`}
                      className="w-40"
                      value={row.id}
                      onChange={(event) => updateProfile(index, { id: event.target.value })}
                    />
                  </TableCell>
                  <TableCell>
                    <Input
                      aria-label={`Profile ${index + 1} name`}
                      className="w-48"
                      value={row.name}
                      onChange={(event) => updateProfile(index, { name: event.target.value })}
                    />
                  </TableCell>
                  {weightKeys.map((key) => (
                    <TableCell key={key}>
                      <Input
                        aria-label={`Profile ${row.id || index + 1} ${key}`}
                        className="w-24"
                        value={row.weights[key] ?? ""}
                        onChange={(event) => updateWeight(index, key, event.target.value)}
                      />
                    </TableCell>
                  ))}
                  <TableCell>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() =>
                        setProfileRows((current) =>
                          current.filter((_, position) => position !== index),
                        )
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
              onClick={() =>
                setProfileRows((current) => [
                  ...current,
                  { id: "", name: "", weights: { ...DEFAULT_WEIGHTS } },
                ])
              }
            >
              Add profile
            </Button>
            <Button onClick={() => void saveProfiles()} disabled={busy || profileRows.length === 0}>
              Save weight profiles
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

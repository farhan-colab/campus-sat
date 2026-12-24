import * as React from "react";

import type { Placement, SectionWrite, ValidationIssue } from "@/api/client";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Label } from "@/components/ui/label";
import { cn } from "@/lib/utils";

/** A labelled control: the label sits above whatever the screen renders. */
export function Field({
  label,
  children,
  className,
}: {
  label: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col gap-1", className)}>
      <Label>{label}</Label>
      {children}
    </div>
  );
}

/** A refusal or error the API returned, verbatim. */
export function ErrorAlert({ error }: { error: string | null }) {
  if (!error) return null;
  return <Alert variant="destructive">{error}</Alert>;
}

/** A list of validation reasons, shown whenever the API (or the form) refuses a write. */
export function Issues({ issues, title }: { issues: ValidationIssue[]; title: string }) {
  if (issues.length === 0) return null;
  return (
    <Alert variant="destructive">
      <p className="mb-1 font-medium">{title}</p>
      <ul className="list-disc space-y-1 pl-4 text-xs">
        {issues.map((issue, index) => (
          <li key={`${issue.path}-${index}`}>
            <span className="font-mono">{issue.path || "(request)"}</span>: {issue.reason}
          </li>
        ))}
      </ul>
    </Alert>
  );
}

/** Comma-separated text -> trimmed, non-empty entries. */
export function splitList(text: string): string[] {
  return text
    .split(",")
    .map((entry) => entry.trim())
    .filter(Boolean);
}

/** A padded JSON payload (an audit row's before/after, a diagnostic). */
export function Json({ value, summary = "Details" }: { value: unknown; summary?: string }) {
  if (value === null || value === undefined) return null;
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-muted-foreground">{summary}</summary>
      <pre className="mt-1 max-h-72 overflow-auto rounded-md bg-muted p-2">
        {JSON.stringify(value, null, 2)}
      </pre>
    </details>
  );
}

/** A short definition list of the fields a card reports. */
export function KeyValues({ items }: { items: [string, React.ReactNode][] }) {
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-sm">
      {items.map(([name, value]) => (
        <React.Fragment key={name}>
          <dt className="text-muted-foreground">{name}</dt>
          <dd className="break-words">{value}</dd>
        </React.Fragment>
      ))}
    </dl>
  );
}

/** One word of state (a status, a stage, an outcome), coloured by meaning. */
export function StatusBadge({ value }: { value: string }) {
  const variant =
    value === "FEASIBLE" ||
    value === "APPLIED" ||
    value === "ALREADY_APPLIED" ||
    value === "APPROVED" ||
    value === "FINAL" ||
    value === "FINAL_EXPORTED" ||
    value === "PROVISIONAL_EXPORTED" ||
    value === "PROJECTED"
      ? "success"
      : value === "PENDING_REMOVAL" ||
          value === "NEEDS_REGISTRAR_DECISION" ||
          value === "QUEUED" ||
          value === "RUNNING" ||
          value === "PROPOSED"
        ? "warning"
        : value === "FAILED" ||
            value === "DIVERGED_SKIPPED" ||
            value === "INFEASIBLE" ||
            value === "CANCELLED" ||
            value === "EXCEPTION_EDIT_REJECTED"
          ? "destructive"
          : "secondary";
  return <Badge variant={variant}>{value}</Badge>;
}

/** `480` -> `08:00`: a slot boundary in minutes after midnight as a clock time. */
export function minutesToClock(minutes: number): string {
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return `${String(hours).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
}

/** `08:00` -> `480`; null when the text is not a clock time. */
export function clockToMinutes(clock: string): number | null {
  const match = /^(\d{1,2}):(\d{2})$/.exec(clock.trim());
  if (!match) return null;
  const minutes = Number(match[1]) * 60 + Number(match[2]);
  return minutes >= 0 && minutes < 24 * 60 ? minutes : null;
}

/** Where and when one kernel placement meets: `MON,WED 08:00-09:00 in R1 (F1)`. */
export function formatPlacement(placement: Placement): string {
  return `${placement.days.join(",")} ${minutesToClock(placement.start_min)}-${minutesToClock(
    placement.end_min,
  )} in ${placement.room_id} (${placement.faculty_id})`;
}

/** Where and when one written section meets: `R1 / F1 / MON 08:00-09:00`. */
export function formatSectionWrite(write: SectionWrite): string {
  return `${write.room_id ?? "-"} / ${write.faculty_id ?? "-"} / ${write.meeting_times.join(", ") || "-"}`;
}

/** `T1|CHEM-101|001` -> `CHEM-101-001`: the kernel's own section id. */
export function sectionIdOf(sectionRef: string): string {
  const [, courseId, section] = sectionRef.split("|");
  return courseId && section ? `${courseId}-${section}` : sectionRef;
}

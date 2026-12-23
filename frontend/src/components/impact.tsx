import type { ImpactReport } from "@/api/client";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { KeyValues, StatusBadge } from "@/components/workflow";

/**
 * One impact report as the solver derived it: what the schedule costs (kernel
 * metrics, overloads, unmet demand, diagnostic, Registrar-override exceptions)
 * and what it changes (clashes, who is affected, drift, room utilisation). Every
 * number here is the API's own; this card only lays them out.
 */
export function ImpactReportCard({
  impact,
  title = "Impact report",
}: {
  impact: ImpactReport;
  title?: string;
}) {
  const unmetStudents = impact.unmet_demand.reduce((total, unmet) => total + unmet.students, 0);
  return (
    <Card>
      <CardHeader>
        <CardTitle>{title}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap gap-1">
          <Badge variant={impact.hard_violations === 0 ? "success" : "destructive"}>
            hard violations {impact.hard_violations}
          </Badge>
          <Badge variant="secondary">soft penalty {impact.soft_penalty}</Badge>
          <Badge variant="secondary">sections {impact.section_count}</Badge>
          <Badge variant="secondary">faculty preference violations {impact.preference_violations}</Badge>
        </div>

        <KeyValues
          items={[
            ["clashes created", impact.clashes_created],
            ["clashes resolved", impact.clashes_resolved],
            ["students affected", impact.students_affected],
            ["faculty affected", impact.faculty_affected],
            ["rooms affected", impact.rooms_affected],
            [
              "Registrar-override exceptions",
              `${impact.exceptions_resolved} resolved, ${impact.exceptions_unresolved} unresolved`,
            ],
            ["unmet demand (projection)", `${unmetStudents} students unseated`],
          ]}
        />

        {impact.overloads.length > 0 && (
          <div className="text-sm">
            <p className="font-medium">Contact-hour overloads</p>
            <ul className="list-disc pl-5">
              {impact.overloads.map((overload) => (
                <li key={overload.faculty_id}>
                  {overload.faculty_id}: +{overload.excess_hours} hours
                </li>
              ))}
            </ul>
          </div>
        )}

        {impact.drift && (
          <div className="text-sm">
            <p className="font-medium">
              Drift against the schedule it replaces ({impact.drift.students_affected} students
              affected)
            </p>
            {Object.keys(impact.drift.sections_moved).length === 0 ? (
              <p className="text-muted-foreground">Nothing moved.</p>
            ) : (
              <ul className="list-disc pl-5">
                {Object.entries(impact.drift.sections_moved).map(([sectionId, kind]) => (
                  <li key={sectionId}>
                    {sectionId}: {kind}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        {impact.unmet_demand.length > 0 && (
          <div className="text-sm">
            <p className="font-medium">Demand the projected sections cannot seat</p>
            <ul className="list-disc pl-5">
              {impact.unmet_demand.map((unmet) => (
                <li key={unmet.course_id}>
                  {unmet.course_id}: {unmet.students} students (
                  {Object.entries(unmet.unmet_by_tier)
                    .map(([tier, count]) => `${tier} ${count}`)
                    .join(", ")}
                  )
                </li>
              ))}
            </ul>
          </div>
        )}

        {impact.unresolved_exceptions.length > 0 && (
          <div className="text-sm">
            <p className="font-medium">Override exceptions left for the Registrar</p>
            <ul className="list-disc pl-5">
              {impact.unresolved_exceptions.map((exception) => (
                <li key={`${exception.student_id}-${exception.sections.join("-")}`}>
                  {exception.student_id}: {exception.sections.join(" + ")}
                </li>
              ))}
            </ul>
          </div>
        )}

        {impact.diagnostic && <DiagnosticBlock diagnostic={impact.diagnostic} />}

        {Object.keys(impact.utilisation_by_building).length > 0 && (
          <div className="text-sm">
            <p className="font-medium">Room utilisation by building</p>
            <ul className="list-disc pl-5">
              {Object.entries(impact.utilisation_by_building).map(([building, share]) => (
                <li key={building}>
                  {building}: {Math.round(share * 1000) / 10}%
                </li>
              ))}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

/** The kernel's own diagnosis of a term it could not schedule. */
export function DiagnosticBlock({
  diagnostic,
}: {
  diagnostic: NonNullable<ImpactReport["diagnostic"]>;
}) {
  return (
    <div className="rounded-md border border-destructive/40 p-2 text-sm">
      <p className="font-medium">
        <StatusBadge value="INFEASIBLE" /> no schedule exists for these inputs
      </p>
      <KeyValues
        items={[
          ["conflicting constraints", diagnostic.conflicting_constraints.join(", ") || "-"],
          ["affected courses", diagnostic.affected_courses.join(", ") || "-"],
          ["minimum relaxations", diagnostic.minimum_relaxations.join("; ") || "-"],
        ]}
      />
    </div>
  );
}

import { useEffect, useState } from "react";

import { ApprovalExport } from "@/screens/ApprovalExport";
import { AuditLedger } from "@/screens/AuditLedger";
import { ExceptionEditor } from "@/screens/ExceptionEditor";
import { InstituteConfig } from "@/screens/InstituteConfig";
import { ProjectionReview } from "@/screens/ProjectionReview";
import { ScheduleOptions } from "@/screens/ScheduleOptions";
import { Setup } from "@/screens/Setup";
import { Snapshots } from "@/screens/Snapshots";
import { SolveJobs } from "@/screens/SolveJobs";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

/**
 * The Phase 1 workflow screens, in the order a term moves through them.
 * Setup publishes the one-time master data; institute configuration publishes
 * the constraint taxonomy and weight profiles every solve reads; snapshots
 * prepare the term; projection, solving, re-optimisation and options produce
 * proposals; the exception editor hand-edits one; approval, export and rollback
 * decide and apply; the audit ledger reads what happened.
 */
const SCREENS: { id: string; label: string; render: (actorId: string) => JSX.Element }[] = [
  { id: "setup", label: "One-time setup", render: (actorId) => <Setup actorId={actorId} /> },
  {
    id: "config",
    label: "Institute configuration",
    render: (actorId) => <InstituteConfig actorId={actorId} />,
  },
  { id: "snapshots", label: "Snapshots", render: (actorId) => <Snapshots actorId={actorId} /> },
  {
    id: "projection",
    label: "Projection review",
    render: (actorId) => <ProjectionReview actorId={actorId} />,
  },
  { id: "solves", label: "Solve management", render: (actorId) => <SolveJobs actorId={actorId} /> },
  {
    id: "options",
    label: "Re-optimisation & options",
    render: (actorId) => <ScheduleOptions actorId={actorId} />,
  },
  {
    id: "exceptions",
    label: "Exception editor",
    render: (actorId) => <ExceptionEditor actorId={actorId} />,
  },
  {
    id: "approval",
    label: "Approval, export & rollback",
    render: (actorId) => <ApprovalExport actorId={actorId} />,
  },
  { id: "audit", label: "Audit ledger", render: (actorId) => <AuditLedger actorId={actorId} /> },
];

/**
 * Application shell. The actor id stands in for the signed-in user until real
 * authentication lands; the pilot runs a single Registrar role. The screen in
 * view is addressable by the URL hash (`#options`), so a screen can be linked.
 */
export default function App() {
  const [actorId, setActorId] = useState("registrar");
  const [screen, setScreen] = useState(() =>
    screenFromHash(typeof window === "undefined" ? "" : window.location.hash),
  );

  // Follow the hash when it changes outside the tab control (a pasted link, the
  // browser's back/forward, or a hand-edited hash), not only when the page loads.
  useEffect(() => {
    if (typeof window === "undefined") return;
    function onHashChange() {
      setScreen(screenFromHash(window.location.hash));
    }
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  function select(next: string) {
    setScreen(next);
    if (typeof window !== "undefined") window.history.replaceState(null, "", `#${next}`);
  }

  return (
    <div className="mx-auto max-w-[110rem] space-y-4 p-4">
      <header className="flex flex-wrap items-end justify-between gap-3 border-b pb-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">campus-sat</h1>
          <p className="text-sm text-muted-foreground">
            Class scheduling for universities, integrated with PeopleSoft.
          </p>
        </div>
        <label className="flex items-end gap-2 text-sm">
          <span className="pb-2 text-muted-foreground">Acting as</span>
          <Input
            aria-label="Actor id"
            className="w-48"
            value={actorId}
            onChange={(event) => setActorId(event.target.value)}
          />
        </label>
      </header>

      <Tabs value={screen} onValueChange={select}>
        <TabsList>
          {SCREENS.map((entry) => (
            <TabsTrigger key={entry.id} value={entry.id}>
              {entry.label}
            </TabsTrigger>
          ))}
        </TabsList>
        {SCREENS.map((entry) => (
          <TabsContent key={entry.id} value={entry.id}>
            {entry.render(actorId)}
          </TabsContent>
        ))}
      </Tabs>
    </div>
  );
}

/** The screen a URL hash names, or the first screen when it names none. */
function screenFromHash(hash: string): string {
  const named = hash.replace(/^#/, "");
  return SCREENS.some((entry) => entry.id === named) ? named : SCREENS[0].id;
}

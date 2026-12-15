import { useState } from "react";

import { Snapshots } from "./screens/Snapshots";

/**
 * Application shell. The actor id stands in for the signed-in user until real
 * authentication lands; the pilot runs a single Registrar role.
 */
export default function App() {
  const [actorId, setActorId] = useState("registrar");

  return (
    <main>
      <header>
        <h1>campus-sat</h1>
        <label>
          Acting as{" "}
          <input
            aria-label="Actor id"
            value={actorId}
            onChange={(event) => setActorId(event.target.value)}
          />
        </label>
      </header>
      <Snapshots actorId={actorId} />
    </main>
  );
}

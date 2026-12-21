/**
 * Stage F6: the orchestrated kit deliveries, as the backend records them.
 * Shown in Live Ops and in a survivor's evidence chain. Read-only: nothing
 * here releases, confirms or cancels anything.
 */

import type { DeliveryProgress } from "../api/types";
import { attemptLine, stageView } from "../lib/delivery";
import { Chip } from "./primitives";
import { fmtTime } from "./ui";

export function DeliveryProgressItem({ delivery: d, showSurvivor = true }: { delivery: DeliveryProgress; showSurvivor?: boolean }) {
  const stage = stageView(d.stage);
  return (
    <div className="stack dprog">
      <div className="rowx">
        {showSurvivor ? <strong className="mono">{d.survivor_code ?? "?"}</strong> : null}
        <Chip tone={stage.tone}>{stage.label}</Chip>
        {d.drone_id ? <span>{d.drone_id}</span> : null}
        <span className="muted small">
          {d.kits_used} kit{d.kits_used === 1 ? "" : "s"} used
        </span>
      </div>
      {d.attempts.length ? (
        <ul className="plainlist small">
          {d.attempts.map((a) => (
            <li key={a.number}>
              {attemptLine(a)}
              {a.ended_at ? <span className="muted"> · {fmtTime(a.ended_at)}</span> : null}
            </li>
          ))}
        </ul>
      ) : null}
      {d.last_decision && d.stage !== "DELIVERED" ? (
        <p className="muted small">
          {fmtTime(d.last_decision.at)} — {d.last_decision.reason}
        </p>
      ) : null}
    </div>
  );
}

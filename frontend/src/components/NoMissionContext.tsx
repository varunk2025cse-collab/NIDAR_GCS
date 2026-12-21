import type { ReactNode } from "react";
import type { Freshness } from "../api/types";
import { monitorRows, unavailableCapabilities } from "../lib/fleetMonitor";
import { useConsole } from "../state/console";
import { useGcs } from "../state/store";
import { Icon, type IconName } from "./common/Icon";
import { Chip, connectionTone, formatAge, type Tone } from "./primitives";
import { Button, Section } from "./ui";

function freshTone(f: Freshness | "—"): Tone {
  return f === "FRESH" ? "ok" : f === "STALE" ? "warn" : f === "—" ? "neutral" : "unknown";
}

/**
 * The no-mission state for mission workspaces (audit UX-09). It explains the
 * absence, then shows what *is* real: every configured aircraft with its link,
 * identity and telemetry freshness, and which capabilities are unavailable and
 * why. Nothing here is a placeholder for mission data.
 */
export function NoMissionContext({
  icon,
  title,
  children,
  action,
}: {
  icon: IconName;
  title: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  const gcs = useGcs();
  const ui = useConsole();
  const rows = monitorRows(gcs.fleet, gcs.safety);
  const capabilities = unavailableCapabilities(gcs.safety, gcs.fleet);

  return (
    <div className="nomission">
      <div className="nomission__head">
        <Icon name={icon} size={22} />
        <div>
          <h2>{title}</h2>
          <p>{children}</p>
        </div>
        {action ? <div className="nomission__act">{action}</div> : null}
      </div>

      <Section
        className="nomission__fleet"
        title="Fleet monitor"
        icon="drone"
        actions={<Button size="sm" variant="ghost" onClick={() => ui.navigate("fleet")}>Fleet details</Button>}
        flush
      >
        <table className="tbl tbl--compact nomission__tbl">
          <caption className="sr-only">Every configured aircraft, as reported by the backend</caption>
          <thead>
            <tr>
              <th scope="col">Aircraft</th>
              <th scope="col">Configuration</th>
              <th scope="col">Link</th>
              <th scope="col">Identity</th>
              <th scope="col">Position</th>
              <th scope="col">Battery</th>
              <th scope="col">GPS</th>
              <th scope="col">Last contact</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.droneId} className={r.configuration === "DISABLED" ? "nomission__off" : ""}>
                <th scope="row">
                  <strong>{r.droneId}</strong> <span className="muted">{r.role}</span>
                </th>
                <td><Chip tone={r.configuration === "ENABLED" ? "info" : r.configuration === "DISABLED" ? "neutral" : "unknown"}>{r.configuration}</Chip></td>
                <td><Chip tone={r.card && r.configuration === "ENABLED" ? connectionTone(r.link) : "neutral"}>{r.link}</Chip></td>
                <td>{r.identity === "—" ? <span className="muted">—</span> : <Chip tone={r.identity === "VERIFIED" ? "ok" : r.identity === "REJECTED" ? "bad" : "warn"}>{r.identity}</Chip>}</td>
                <td><Chip tone={freshTone(r.position)}>{r.position}</Chip></td>
                <td><Chip tone={freshTone(r.battery)}>{r.battery}</Chip></td>
                <td><Chip tone={freshTone(r.gps)}>{r.gps}</Chip></td>
                <td className="mono">{r.configuration === "DISABLED" ? "—" : r.card ? (r.lastContactS === null ? "never" : formatAge(r.lastContactS)) : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Section>

      <Section className="nomission__caps" title="Unavailable now" icon="alert" flush>
        <ul className="caps">
          {capabilities.map((c) => (
            <li key={c.name}>
              <Chip tone={c.state === "UNAVAILABLE" ? "neutral" : "unknown"}>{c.state}</Chip>
              <div>
                <strong>{c.name}</strong>
                <span>{c.why}</span>
              </div>
            </li>
          ))}
        </ul>
      </Section>
    </div>
  );
}

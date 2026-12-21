/**
 * Building blocks shared by several workspaces. Every value shown comes from
 * a backend response or websocket frame and goes through <Value>.
 */

import type { ActiveAlert, DroneCard, MissionEvent } from "../api/types";
import { identityLabel, readiness } from "../lib/aircraft";
import { useLiveAge } from "../state/store";
import { Icon, roleIcon } from "./common/Icon";
import { Chip, Meter, Value, connectionTone, formatAge, severityTone, type Tone } from "./primitives";
import { fmtTime, humanize } from "./ui";

/* -------------------------------------------------------------------------- */
/* aircraft                                                                   */
/* -------------------------------------------------------------------------- */

export function AircraftRow({
  card,
  selected = false,
  onSelect,
  dense = false,
}: {
  card: DroneCard;
  selected?: boolean;
  onSelect?: (droneId: string) => void;
  dense?: boolean;
}) {
  const age = useLiveAge(card.drone_id);
  const Tag = onSelect ? "button" : "div";
  return (
    <Tag
      type={onSelect ? "button" : undefined}
      className={`ac ${selected ? "ac--sel" : ""} ${dense ? "ac--dense" : ""} ac--${card.role}`}
      onClick={onSelect ? () => onSelect(card.drone_id) : undefined}
    >
      <div className="ac__id">
        <Icon name={roleIcon(card.role)} size={15} />
        <strong>{card.drone_id}</strong>
        <small>{card.role}</small>
      </div>
      <div className="ac__link">
        <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
        <IdentityChip card={card} short />
      </div>
      <div className="ac__batt" title="Battery">
        <Meter percent={card.battery_percent} status={card.battery_status} />
        <Value value={card.battery_percent} status={card.battery_status} unit="%" />
      </div>
      {!dense ? (
        <>
          <div className="ac__f" title="GPS fix / satellites">
            <span className="ac__k">GPS</span>
            <Value value={card.gps_fix} status={card.gps_status} />
            <Value value={card.satellites} status={card.gps_status} unit="sat" />
          </div>
          <div className="ac__f" title="Autopilot flight mode">
            <span className="ac__k">Mode</span>
            <Value value={card.flight_mode} status={card.flight_mode_status} />
          </div>
          <div className="ac__f" title="Relative altitude">
            <span className="ac__k">Alt</span>
            <Value value={card.altitude_relative_m} status={card.position_status} unit="m" digits={1} />
          </div>
        </>
      ) : null}
      <div className={`ac__age ${age !== null && age > 5 ? "ac__age--old" : ""}`} title="Time since the last telemetry from this aircraft">
        {formatAge(age)}
      </div>
    </Tag>
  );
}

/** One-word readiness for an aircraft, derived only from reported state. */
export { readiness };

/** Identity verification as the backend reports it, with the reason on hover. */
export function IdentityChip({ card, short = false }: { card: DroneCard; short?: boolean }) {
  const id = identityLabel(card.identity_status, card.identity_reason);
  const text = short
    ? { VERIFIED: "ID OK", NOT_PROBED: "ID NOT PROBED", REJECTED: "WRONG AIRCRAFT", UNVERIFIED: "ID ?" }[card.identity_status] ?? "ID ?"
    : id.label;
  return (
    <Chip tone={id.tone} icon="shield" title={id.why}>
      {text}
    </Chip>
  );
}

/* -------------------------------------------------------------------------- */
/* alerts and events                                                          */
/* -------------------------------------------------------------------------- */

const SEVERITY_RANK: Record<string, number> = { EMERGENCY: 0, CRITICAL: 1, WARNING: 2, INFO: 3 };

export function sortAlerts<T extends { severity: string; raised_at: string }>(alerts: T[]): T[] {
  return [...alerts].sort(
    (a, b) => (SEVERITY_RANK[a.severity] ?? 9) - (SEVERITY_RANK[b.severity] ?? 9) || b.raised_at.localeCompare(a.raised_at),
  );
}

export function AlertItem({ alert, actions }: { alert: ActiveAlert; actions?: React.ReactNode }) {
  const tone = severityTone(alert.severity);
  return (
    <li className={`al al--${tone}`}>
      <span className="al__sev">{alert.severity}</span>
      <div className="al__b">
        <div className="al__m">{alert.message}</div>
        <div className="al__meta">
          {alert.drone_id ? <strong>{alert.drone_id}</strong> : null}
          <span>{humanize(alert.category)}</span>
          <span>{humanize(alert.code)}</span>
          <span>raised {fmtTime(alert.raised_at)}</span>
          {alert.acknowledged_at ? <span>acknowledged {fmtTime(alert.acknowledged_at)}</span> : alert.alert_id ? <span>not acknowledged</span> : <span>acknowledgement unavailable</span>}
          {alert.last_seen_at ? <span>seen {fmtTime(alert.last_seen_at)}</span> : <span>last seen not reported</span>}
        </div>
      </div>
      {actions ? <div className="al__a">{actions}</div> : null}
    </li>
  );
}

const IMPORTANT = /(ALERT|FAILSAFE|MISSION_STATE|SURVIVOR|DELIVERY|ABORT|IDENTITY|DISCONNECTED|CONNECTED|COMMAND_(REJECTED|FAILED|TIMEOUT)|SEARCH_SECTOR|SECTOR_REASSIGNMENT)/;

export function EventFeed({
  events,
  limit = 12,
  importantOnly = false,
  emptyText = "No events recorded yet.",
}: {
  events: MissionEvent[];
  limit?: number;
  importantOnly?: boolean;
  emptyText?: string;
}) {
  const shown = events
    .filter((e) => e.event_type !== "TELEMETRY_UPDATED" && e.event_type !== "FLEET_SNAPSHOT")
    .filter((e) => !importantOnly || IMPORTANT.test(e.event_type) || (e.severity && e.severity !== "INFO"))
    .slice(0, limit);
  if (shown.length === 0) {
    return <p className="muted pad">{emptyText}</p>;
  }
  return (
    <ol className="feed">
      {shown.map((e, i) => (
        <li key={`${e.event_type}-${e.occurred_at}-${i}`} className={`feed__i feed__i--${severityTone(e.severity ?? "INFO")}`}>
          <time>{fmtTime(e.occurred_at)}</time>
          <div>
            <div className="feed__t">
              {humanize(e.event_type)}
              {e.drone_id ? <strong> · {e.drone_id}</strong> : null}
            </div>
            {e.message ? <div className="feed__m">{e.message}</div> : null}
          </div>
        </li>
      ))}
    </ol>
  );
}

/* -------------------------------------------------------------------------- */
/* survivor and delivery states                                               */
/* -------------------------------------------------------------------------- */

export function survivorTone(state: string): Tone {
  switch (state) {
    case "DETECTED":
    case "VALIDATING":
      return "warn";
    case "CONFIRMED":
    case "PENDING_DELIVERY":
    case "ASSIGNED":
    case "DELIVERY_IN_PROGRESS":
      return "bad";
    case "DELIVERED":
      return "ok";
    default:
      return "unknown";
  }
}

export function survivorLabel(state: string): string {
  switch (state) {
    case "DETECTED":
    case "VALIDATING":
      return "UNVERIFIED";
    case "PENDING_DELIVERY":
      return "AWAITING AID";
    case "DELIVERY_IN_PROGRESS":
      return "AID EN ROUTE";
    default:
      return state.replace(/_/g, " ");
  }
}

export function SurvivorChip({ state }: { state: string }) {
  return <Chip tone={survivorTone(state)} title={state}>{survivorLabel(state)}</Chip>;
}

export function deliveryTone(state: string): Tone {
  switch (state) {
    case "DELIVERED":
      return "ok";
    case "FAILED":
      return "bad";
    case "CANCELLED":
      return "unknown";
    case "EN_ROUTE":
    case "AT_TARGET":
    case "DELIVERY_INITIATED":
    case "RETURNING":
      return "info";
    default:
      return "neutral";
  }
}

export function DeliveryChip({ state }: { state: string }) {
  const label = state === "DELIVERY_INITIATED" ? "AWAITING CONFIRMATION" : state.replace(/_/g, " ");
  return <Chip tone={deliveryTone(state)} title={state}>{label}</Chip>;
}

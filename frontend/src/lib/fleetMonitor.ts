import type { DroneCard, Freshness, SafetyState } from "../api/types";

/**
 * Per-aircraft monitoring rows for workspaces that have no mission to show
 * (Live Ops, Survivors). Every configured aircraft gets a row, enabled or not,
 * and every value is the backend's: a disabled aircraft shows NOT ATTEMPTED,
 * never a fabricated link state or reading.
 */
export interface MonitorRow {
  droneId: string;
  role: string;
  configuration: "ENABLED" | "DISABLED" | "UNKNOWN";
  link: string;
  identity: string;
  position: Freshness | "—";
  battery: Freshness | "—";
  gps: Freshness | "—";
  /** Seconds since last contact; null when never heard or not attempted. */
  lastContactS: number | null;
  card: DroneCard | null;
}

export function monitorRows(cards: DroneCard[], safety: SafetyState | null): MonitorRow[] {
  const byId = new Map(cards.map((c) => [c.drone_id, c]));
  const configured = safety?.aircraft ?? cards.map((c) => ({ drone_id: c.drone_id, role: c.role, enabled: true }));
  const ids = new Set(configured.map((a) => a.drone_id));
  // A live card the safety snapshot does not list yet is still shown.
  const extra = cards.filter((c) => !ids.has(c.drone_id)).map((c) => ({ drone_id: c.drone_id, role: c.role, enabled: true }));
  return [...configured, ...extra].map((a) => {
    const card = byId.get(a.drone_id) ?? null;
    const disabled = !a.enabled;
    return {
      droneId: a.drone_id,
      role: a.role,
      configuration: !safety && !card ? "UNKNOWN" : disabled ? "DISABLED" : "ENABLED",
      link: disabled ? "NOT ATTEMPTED" : card ? card.connection_state : "NO REPORT",
      identity: disabled || !card ? "—" : card.identity_status,
      position: card && !disabled ? card.position_status : "—",
      battery: card && !disabled ? card.battery_status : "—",
      gps: card && !disabled ? card.gps_status : "—",
      lastContactS: card && !disabled ? card.last_contact_age_s : null,
      card,
    };
  });
}

export interface Capability {
  name: string;
  state: "UNAVAILABLE" | "UNKNOWN";
  why: string;
}

/** What the operator cannot do right now, and the backend-reported reason. */
export function unavailableCapabilities(safety: SafetyState | null, cards: DroneCard[]): Capability[] {
  const linked = cards.filter((c) => c.connection_state === "CONNECTED").length;
  return [
    safety
      ? { name: "Aircraft execution", state: safety.execution.state === "DISABLED" ? "UNAVAILABLE" : "UNKNOWN", why: safety.execution.reason }
      : { name: "Aircraft execution", state: "UNKNOWN", why: "The backend has not reported the execution gate." },
    { name: "Mission progress, sectors and deliveries", state: "UNAVAILABLE", why: "No mission is selected. They are reported per mission." },
    { name: "Survivor detections", state: "UNAVAILABLE", why: "Detections are recorded against a mission's search sectors." },
    ...(linked === 0
      ? [{ name: "Live aircraft telemetry", state: "UNAVAILABLE" as const, why: "No aircraft has a live link to this station." }]
      : []),
  ];
}

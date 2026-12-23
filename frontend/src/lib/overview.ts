import type { ActiveAlert, DroneCard, Freshness, Mission, MissionEvent, Sector, SectorCoverage, SurvivorSummary, WsFrame } from "../api/types";

export interface SurvivorMetrics {
  found: number;
  confirmed: number;
  pendingConfirmation: number;
  pendingDelivery: number;
  delivered: number;
  duplicates: number;
  rejected: number;
}

export function survivorMetrics(summary: SurvivorSummary | null): SurvivorMetrics | null {
  if (!summary) return null;
  const states = summary.by_state ?? {};
  return {
    found: summary.found,
    confirmed: summary.confirmed,
    pendingConfirmation: (states.DETECTED ?? 0) + (states.VALIDATING ?? 0),
    pendingDelivery: summary.pending_delivery + (states.ASSIGNED ?? 0),
    delivered: summary.delivered,
    duplicates: summary.duplicates,
    rejected: summary.rejected,
  };
}

export function sectorMetrics(sectors: Sector[] | null, coverage: SectorCoverage | null) {
  if (!sectors) return null;
  const measuredSectors = coverage?.by_progress_status.MEASURED ?? 0;
  const hasMeasuredCoverage = Boolean(coverage && coverage.total_area_m2 > 0 && measuredSectors > 0);
  return {
    total: sectors.length,
    assigned: sectors.filter((s) => s.assigned_drone_uuid !== null).length,
    completed: sectors.filter((s) => s.state === "COMPLETED").length,
    inProgress: sectors.filter((s) => s.state === "IN_PROGRESS").length,
    unassigned: sectors.filter((s) => s.state === "UNASSIGNED").length,
    unknown: coverage?.unmeasured_sectors ?? sectors.filter((s) => s.progress_status !== "MEASURED").length,
    hasMeasuredCoverage,
    coveragePercent: hasMeasuredCoverage ? Math.round(coverage!.coverage_fraction * 100) : null,
  };
}

/** Frames that only carry the latest aircraft state. They arrive several times
 * a second per aircraft, so they are not timeline entries: kept there, they
 * would push real mission events out of the capped list within seconds. */
const STREAM_FRAME_TYPES = new Set(["TELEMETRY_UPDATED", "DRONE_STATE_UPDATED", "FLEET_SNAPSHOT"]);

export function isTimelineFrame(type: string): boolean {
  return !STREAM_FRAME_TYPES.has(type);
}

export function normalizeWsEvent(frame: WsFrame): MissionEvent {
  const payload = typeof frame.payload === "object" && frame.payload !== null
    ? frame.payload as Record<string, unknown>
    : {};
  const message = typeof payload.message === "string" ? payload.message : null;
  const severity = typeof payload.severity === "string" ? payload.severity : undefined;
  const id = typeof payload.id === "string" ? payload.id : undefined;
  return {
    id,
    event_type: typeof payload.event_type === "string" ? payload.event_type : frame.type,
    occurred_at: frame.occurred_at,
    drone_id: frame.drone_id ?? null,
    mission_id: frame.mission_id ?? null,
    message,
    severity,
    payload,
  };
}

function eventKey(event: MissionEvent): string {
  return [event.event_type, event.occurred_at, event.mission_id ?? ""].join("|");
}

/** Merge newest-first while removing REST snapshot / WebSocket duplicates. */
export function mergeMissionEvents(events: MissionEvent[], incoming: MissionEvent[], max = 200): MissionEvent[] {
  const seen = new Set<string>();
  const merged: MissionEvent[] = [];
  for (const event of [...incoming, ...events]) {
    const key = eventKey(event);
    if (seen.has(key)) continue;
    seen.add(key);
    merged.push(event);
    if (merged.length >= max) break;
  }
  return merged;
}

export function addAlertAcknowledgements(
  alerts: ActiveAlert[],
  acknowledgementSource: ActiveAlert[] | null,
): ActiveAlert[] {
  if (!acknowledgementSource) return alerts;
  const byId = new Map(acknowledgementSource.filter((a) => a.alert_id).map((a) => [a.alert_id!, a.acknowledged_at ?? null]));
  return alerts.map((alert) => ({
    ...alert,
    acknowledged_at: alert.alert_id ? (byId.get(alert.alert_id) ?? alert.acknowledged_at ?? null) : alert.acknowledged_at ?? null,
  }));
}

export function deliveryOverviewStatus(deliveryDroneCount: number): string {
  if (deliveryDroneCount === 0) return "NO AIRCRAFT";
  return "NOT VERIFIED";
}

export function fleetOverview(cards: DroneCard[]) {
  return {
    connected: cards.filter((card) => card.connection_state === "CONNECTED").length,
    degraded: cards.filter((card) => card.connection_state === "DEGRADED").length,
    disconnected: cards.filter((card) => card.connection_state === "DISCONNECTED" || card.connection_state === "ERROR").length,
    identityUnverified: cards.filter((card) => !card.identity_verified).length,
    staleTelemetry: cards.filter((card) => [card.position_status, card.battery_status, card.gps_status, card.flight_mode_status, card.armed_status].includes("STALE")).length,
    noTelemetry: cards.filter((card) => card.last_contact_age_s === null && [card.position_status, card.battery_status, card.gps_status, card.flight_mode_status, card.armed_status].every((status) => status === "NO_DATA")).length,
  };
}

export function telemetryLabel(statuses: Freshness[], lastContactAge: number | null): "NO DATA" | "STALE TELEMETRY" | "TELEMETRY REPORTED" {
  if (lastContactAge === null && statuses.every((status) => status === "NO_DATA")) return "NO DATA";
  if (statuses.includes("STALE")) return "STALE TELEMETRY";
  return "TELEMETRY REPORTED";
}

const MISSION_STATES = new Set<Mission["state"]>([
  "DRAFT", "READY", "PRECHECK", "ARMING", "TAKEOFF", "SEARCHING", "SURVIVOR_RESPONSE",
  "DELIVERY", "RTL", "COMPLETED", "PAUSED", "ABORTING", "ABORTED", "PARTIAL_ABORT_FAILURE", "FAILED", "EMERGENCY",
]);

export function applyMissionStateEvent(
  mission: Mission | null,
  payload: Record<string, unknown>,
  eventMissionId?: string | null,
): Mission | null {
  if (!mission || (eventMissionId && mission.id !== eventMissionId)) return mission;
  const snapshot = payload.mission;
  if (typeof snapshot === "object" && snapshot !== null) {
    const partial = snapshot as Partial<Mission>;
    if (partial.id === mission.id && partial.state && MISSION_STATES.has(partial.state)) {
      const state = payload.to_state ?? payload.state ?? partial.state;
      if (typeof state === "string" && MISSION_STATES.has(state as Mission["state"])) {
        return { ...mission, ...partial, state: state as Mission["state"] };
      }
    }
  }
  const state = payload.to_state ?? payload.state;
  if (typeof state !== "string" || !MISSION_STATES.has(state as Mission["state"])) return mission;
  return { ...mission, state: state as Mission["state"] };
}

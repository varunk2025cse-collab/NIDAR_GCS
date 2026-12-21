import type { DroneCard, Freshness, MapResponse } from "../api/types";

export type EnvironmentIdentity = "REAL HARDWARE" | "ARDUPILOT SITL" | "SIMULATED / MOCK" | "ENVIRONMENT UNKNOWN";
const EXPECTED_FLEET = ["D1", "D2", "D3"];

/** Only the backend's verified SITL command scope is positive source identity evidence. */
export function environmentIdentity(cards: DroneCard[], configuredTotal: number, backendConnected: boolean): EnvironmentIdentity {
  if (
    backendConnected &&
    configuredTotal === EXPECTED_FLEET.length &&
    cards.length === EXPECTED_FLEET.length &&
    EXPECTED_FLEET.every((id) => cards.some((card) => card.drone_id === id)) &&
    cards.every((card) => card.connection_state === "CONNECTED" && card.identity_verified && card.command_scope === "SITL")
  ) return "ARDUPILOT SITL";
  return "ENVIRONMENT UNKNOWN";
}

export function backendLinkLabel(link: "CONNECTING" | "OPEN" | "RECONNECTING" | "CLOSED") {
  if (link === "OPEN") return "BACKEND CONNECTED";
  if (link === "CLOSED") return "BACKEND DISCONNECTED";
  return link === "CONNECTING" ? "BACKEND CONNECTING" : "BACKEND RECONNECTING";
}

export function aircraftLinkLabel(cards: DroneCard[], configuredTotal: number, backendConnected: boolean): string {
  if (configuredTotal === 0) return "AIRCRAFT LINKS UNKNOWN · NO CONFIGURED COUNT";
  if (cards.length !== configuredTotal) return `AIRCRAFT LINKS UNKNOWN · RECEIVED ${cards.length}/${configuredTotal}`;
  const connected = cards.filter((card) => card.connection_state === "CONNECTED").length;
  if (!backendConnected) return `AIRCRAFT LINK STATE CACHED · ${connected}/${configuredTotal} LAST REPORTED CONNECTED`;
  return `AIRCRAFT LINKS ${connected}/${configuredTotal} CONNECTED`;
}

export function telemetryLabel(statuses: Freshness[], backendConnected = true): "TELEMETRY FRESH" | "TELEMETRY STALE" | "PARTIAL TELEMETRY" | "CACHED TELEMETRY · BACKEND OFFLINE" | "NO TELEMETRY" | "TELEMETRY UNKNOWN" {
  if (statuses.length === 0) return "TELEMETRY UNKNOWN";
  const fresh = statuses.filter((status) => status === "FRESH").length;
  const stale = statuses.filter((status) => status === "STALE").length;
  if (!backendConnected && fresh > 0) return "CACHED TELEMETRY · BACKEND OFFLINE";
  if (fresh === statuses.length) return "TELEMETRY FRESH";
  if (fresh > 0) return "PARTIAL TELEMETRY";
  if (stale > 0) return "TELEMETRY STALE";
  return "NO TELEMETRY";
}

const TELEMETRY_FIELDS: (keyof DroneCard)[] = ["position_status", "battery_status", "gps_status", "flight_mode_status", "armed_status"];

export function fleetTelemetryLabel(cards: DroneCard[], backendConnected: boolean): string {
  if (cards.length === 0) return "TELEMETRY UNKNOWN";
  return telemetryLabel(cards.flatMap((card) => TELEMETRY_FIELDS.map((field) => card[field] as Freshness)), backendConnected);
}

export function hasMissionGeometry(map: MapResponse | null): boolean {
  return Boolean(map && (
    map.search_area || map.launch_point || map.sectors.features.length || map.geofences.features.length ||
    map.delivery_routes.features.length || map.survivors.features.length
  ));
}

export function mapGeometryLabel(map: MapResponse | null, loading: boolean, failed: boolean, missionSelected: boolean): string {
  if (failed) return map ? hasMissionGeometry(map) ? "LAST SUCCESSFUL GEOMETRY · REFRESH FAILED" : "CACHED MAP RESPONSE · REFRESH FAILED" : "GEOMETRY FETCH FAILED";
  if (loading) return map ? "GEOMETRY REFRESHING · LAST SUCCESSFUL RESPONSE SHOWN" : "GEOMETRY LOADING";
  if (!missionSelected) return "NO MISSION SELECTED · NO MISSION GEOMETRY";
  if (!hasMissionGeometry(map)) return "NO MISSION GEOMETRY";
  return "MISSION GEOMETRY AVAILABLE";
}

export function aircraftPositionLabel(cards: DroneCard[], backendConnected = true): string {
  if (cards.length === 0) return "AIRCRAFT POSITIONS UNKNOWN";
  const fresh = cards.filter((card) => card.position_status === "FRESH").length;
  const stale = cards.filter((card) => card.position_status === "STALE").length;
  if (!backendConnected && fresh > 0) return `CACHED AIRCRAFT POSITIONS · BACKEND OFFLINE · ${fresh}/${cards.length} LAST REPORTED FRESH`;
  if (fresh === cards.length) return `AIRCRAFT POSITIONS FRESH · ${fresh}/${cards.length}`;
  if (fresh > 0) return `AIRCRAFT POSITIONS PARTIAL · ${fresh}/${cards.length} FRESH`;
  if (stale > 0) return `AIRCRAFT POSITIONS STALE · ${stale}/${cards.length}`;
  return "AIRCRAFT POSITIONS UNAVAILABLE";
}

export function missionResponseLabel(updatedAt: Date | null, hasData: boolean, failed: boolean, now = Date.now()): string {
  if (failed && hasData && updatedAt) return `CACHED · REFRESH FAILED · LAST SUCCESS ${formatElapsed(updatedAt, now)} AGO`;
  if (failed) return "UNAVAILABLE · REQUEST FAILED";
  if (!hasData) return "LOADING";
  return updatedAt ? `LAST SUCCESS ${formatElapsed(updatedAt, now)} AGO` : "CURRENT RESPONSE TIME UNKNOWN";
}

function formatElapsed(at: Date, now: number): string {
  const seconds = Math.max(0, Math.floor((now - at.getTime()) / 1000));
  if (seconds < 60) return `${seconds}S`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}M`;
  return `${Math.floor(seconds / 3600)}H`;
}

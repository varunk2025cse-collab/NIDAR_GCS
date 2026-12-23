/**
 * Mission planner view helpers.
 *
 * Pure functions over backend answers. Nothing here plans, partitions,
 * allocates or validates: the backend does that. These only sort, count and
 * word what the backend returned, and they never turn a missing value into a
 * number or an unknown check into a pass.
 */
import type { CheckResult, Decision, LatLng, Sector, Waypoint } from "../api/types";

/* -------------------------------------------------------------------------- */
/* validation checks                                                          */
/* -------------------------------------------------------------------------- */

export type CheckWord = "PASS" | "FAIL" | "WARNING" | "UNKNOWN" | "NOT AVAILABLE";
export type CheckGroupId = "geometry" | "fleet" | "safety" | "readiness" | "other";

export const GROUP_TITLE: Record<CheckGroupId, string> = {
  geometry: "Mission geometry",
  fleet: "Fleet",
  safety: "Mission safety",
  readiness: "Mission readiness",
  other: "Other backend checks",
};

/** Which group a backend preflight check is shown under. Display only. */
const GROUP_OF: Record<string, CheckGroupId> = {
  SEARCH_PLAN: "geometry",
  ROUTE_GEOMETRY: "geometry",
  GEOFENCE: "geometry",
  INSIDE_GEOFENCE: "geometry",
  LAUNCH_POINT: "geometry",
  ROLE_COVERAGE: "fleet",
  SCOUT_SECTORS: "fleet",
  IDENTITY: "fleet",
  CONNECTION: "fleet",
  COMMAND_LINK: "fleet",
  TELEMETRY: "fleet",
  GPS: "fleet",
  BATTERY: "fleet",
  HEALTH: "fleet",
  HOME_POSITION: "fleet",
  FLIGHT_CONTROLLER: "fleet",
  PAYLOAD: "fleet",
  AUTOPILOT_SAFETY_CONFIG: "safety",
  DELIVERY_ALTITUDE_SEPARATION: "safety",
  DELIVERY_ENERGY_MODEL: "safety",
  MISSION_DURATION: "safety",
  NO_CONFLICTING_MISSION: "safety",
  MISSION_CONFIGURATION: "safety",
  MISSION_STATE: "readiness",
};

export function checkGroup(check: string): CheckGroupId {
  return GROUP_OF[check] ?? "other";
}

/** The backend's check status in the planner's words. An unrecognised status is UNKNOWN. */
export function checkWord(status: string | null | undefined): CheckWord {
  switch (status) {
    case "PASS":
      return "PASS";
    case "FAIL":
      return "FAIL";
    case "WARN":
    case "WARNING":
      return "WARNING";
    case "NOT_AVAILABLE":
      return "NOT AVAILABLE";
    default:
      return "UNKNOWN";
  }
}

export interface CheckGroup {
  id: CheckGroupId;
  title: string;
  checks: CheckResult[];
  counts: Record<CheckWord, number>;
}

const EMPTY_COUNTS = (): Record<CheckWord, number> => ({ PASS: 0, FAIL: 0, WARNING: 0, UNKNOWN: 0, "NOT AVAILABLE": 0 });

/** Backend checks sorted into the planner's groups, worst first inside each group. */
export function groupChecks(checks: readonly CheckResult[]): CheckGroup[] {
  const order: CheckGroupId[] = ["geometry", "fleet", "safety", "readiness", "other"];
  const rank: Record<CheckWord, number> = { FAIL: 0, UNKNOWN: 1, "NOT AVAILABLE": 2, WARNING: 3, PASS: 4 };
  const groups = order.map((id) => ({ id, title: GROUP_TITLE[id], checks: [] as CheckResult[], counts: EMPTY_COUNTS() }));
  for (const c of checks) {
    const g = groups[order.indexOf(checkGroup(c.check))]!;
    g.checks.push(c);
    g.counts[checkWord(c.status)] += 1;
  }
  for (const g of groups) {
    g.checks.sort((a, b) => rank[checkWord(a.status)] - rank[checkWord(b.status)] || (a.drone ?? "").localeCompare(b.drone ?? ""));
  }
  return groups.filter((g) => g.checks.length > 0);
}

export function countChecks(checks: readonly CheckResult[]): Record<CheckWord, number> {
  const out = EMPTY_COUNTS();
  for (const c of checks) out[checkWord(c.status)] += 1;
  return out;
}

/**
 * "2 fail · 1 unknown · 7 pass": worst first, zero counts left out so the
 * line reads like a summary. "no checks" when the backend returned none.
 */
export function countLine(counts: Record<CheckWord, number>, words: readonly CheckWord[] = ["FAIL", "UNKNOWN", "WARNING", "NOT AVAILABLE", "PASS"]): string {
  const label: Record<CheckWord, string> = { FAIL: "fail", UNKNOWN: "unknown", WARNING: "warn", "NOT AVAILABLE": "not available", PASS: "pass" };
  const parts = words.filter((w) => counts[w] > 0).map((w) => `${counts[w]} ${label[w]}`);
  return parts.length ? parts.join(" · ") : "no checks";
}

/** Checks about one aircraft, as the backend reported them. */
export function checksFor(checks: readonly CheckResult[], droneId: string): CheckResult[] {
  return checks.filter((c) => c.drone === droneId);
}

/* -------------------------------------------------------------------------- */
/* routes                                                                     */
/* -------------------------------------------------------------------------- */

export interface RouteFacts {
  count: number;
  start: LatLng | null;
  end: LatLng | null;
  /** Lowest and highest altitude the waypoints carry; null when none carries one. */
  altitude: { min: number; max: number } | null;
  /** Distinct speeds the waypoints carry (backend values only). */
  speeds: number[];
  actions: string[];
}

/** Facts read straight off the backend's waypoints, in sequence order. */
export function routeFacts(waypoints: readonly Waypoint[] | null | undefined): RouteFacts {
  const w = [...(waypoints ?? [])].sort((a, b) => a.sequence - b.sequence);
  const alts = w.map((p) => p.relative_altitude_m).filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  const speeds = [...new Set(w.map((p) => p.speed_mps).filter((v): v is number => typeof v === "number" && Number.isFinite(v)))];
  const actions = [...new Set(w.map((p) => p.action).filter((v): v is string => typeof v === "string" && v.length > 0))];
  const at = (p: Waypoint | undefined) => (p ? { latitude: p.latitude, longitude: p.longitude } : null);
  return {
    count: w.length,
    start: at(w[0]),
    end: at(w[w.length - 1]),
    altitude: alts.length ? { min: Math.min(...alts), max: Math.max(...alts) } : null,
    speeds,
    actions,
  };
}

export interface PlanTotals {
  sectors: number;
  routed: number;
  allocated: number;
  /** Sum of the backend's route lengths, only when every sector has one. */
  routeLengthM: number | null;
  /** The backend's longest per-sector duration, only when every sector has one. */
  longestDurationS: number | null;
  missingLength: string[];
  missingDuration: string[];
  /** Distinct workload bases the backend reported for the sectors. */
  bases: string[];
}

export function planTotals(sectors: readonly Sector[]): PlanTotals {
  const missingLength = sectors.filter((s) => s.route_length_m == null).map((s) => s.sector_code);
  const missingDuration = sectors.filter((s) => s.estimated_duration_s == null).map((s) => s.sector_code);
  const routeLengthM =
    sectors.length > 0 && missingLength.length === 0 ? sectors.reduce((n, s) => n + (s.route_length_m as number), 0) : null;
  const longestDurationS =
    sectors.length > 0 && missingDuration.length === 0 ? Math.max(...sectors.map((s) => s.estimated_duration_s as number)) : null;
  return {
    sectors: sectors.length,
    routed: sectors.length - missingLength.length,
    allocated: sectors.filter((s) => s.assigned_drone_uuid).length,
    routeLengthM,
    longestDurationS,
    missingLength,
    missingDuration,
    bases: [...new Set(sectors.map((s) => s.workload_basis).filter((b): b is string => Boolean(b)))],
  };
}

export function formatMetres(m: number | null | undefined): string {
  if (m == null || !Number.isFinite(m)) return "not calculated";
  return m >= 1000 ? `${(m / 1000).toFixed(2)} km` : `${Math.round(m)} m`;
}

export function basisWords(basis: string | null | undefined): string {
  switch (basis) {
    case "ESTIMATED_DURATION":
      return "estimated route duration";
    case "ROUTE_LENGTH_ONLY":
      return "route length only";
    case "GEOMETRIC_AREA_ONLY":
      return "sector area only (no routes yet)";
    case null:
    case undefined:
    case "":
      return "not reported";
    default:
      return basis.replace(/_/g, " ").toLowerCase();
  }
}

/* -------------------------------------------------------------------------- */
/* decisions                                                                  */
/* -------------------------------------------------------------------------- */

/** Planning decisions about one sector, newest first. */
export function sectorDecisions(decisions: readonly Decision[], sectorCode: string): Decision[] {
  return decisions.filter((d) => d.sector_code === sectorCode);
}

/** Planning decisions naming one aircraft, newest first. */
export function droneDecisions(decisions: readonly Decision[], droneId: string): Decision[] {
  return decisions.filter((d) => d.drone_id === droneId);
}

/** The newest recorded reason a sector went to its aircraft, if one was recorded. */
export function allocationReason(decisions: readonly Decision[], sectorCode: string): Decision | null {
  return decisions.find((d) => d.sector_code === sectorCode && d.kind === "SECTOR_ASSIGNED") ?? null;
}

/** Allocation-blocked decisions (no sector code needed), newest first. */
export function allocationBlocks(decisions: readonly Decision[]): Decision[] {
  return decisions.filter((d) => d.kind === "ALLOCATION_BLOCKED");
}

/* -------------------------------------------------------------------------- */
/* data source                                                                */
/* -------------------------------------------------------------------------- */

/** The backend's aircraft-source evidence in the planner's words; never upgraded. */
export function sourceWords(aircraftSource: string | null | undefined): string {
  if (!aircraftSource) return "SOURCE UNKNOWN";
  return aircraftSource.replace(/_/g, " ").toUpperCase();
}

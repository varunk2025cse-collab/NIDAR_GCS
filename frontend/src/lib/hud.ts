/**
 * The Flight data (HUD) workspace: what each instrument may show, derived only
 * from what the backend reported for ONE aircraft.
 *
 * Sources (both existing):
 *  - the fleet card pushed over the WebSocket (identity, link, age, SITL scope);
 *  - GET /drones/{id}/telemetry for the selected aircraft (attitude, velocity,
 *    battery with current, GPS, mode, armed, status texts), every field with
 *    the backend's own freshness (FRESH / STALE / NO_DATA, backend limits).
 *
 * Rules:
 *  - Nothing is estimated or filled in. A missing reading is UNAVAILABLE (the
 *    backend has no such field) or NO DATA (the field exists, nothing arrived).
 *  - A reading from a response for another aircraft is never used.
 *  - When the telemetry feed itself stops (request failing or old), every
 *    reading is shown STALE at best: the last answer is never shown as live.
 *  - The source is ARDUPILOT SITL only when the backend says so
 *    (command_scope "SITL", set after the adapter verified SIM_SPEEDUP).
 *    The backend never declares an aircraft real or synthetic, so anything
 *    else is UNKNOWN. REAL VEHICLE is never shown (no backend contract yet).
 */
import type { ActiveAlert, DroneCard, DroneDetail, Freshness, TimedField } from "../api/types";

export type ReadingState = "LIVE" | "STALE" | "NO DATA" | "UNAVAILABLE";

export interface Reading<T = number> {
  value: T | null;
  state: ReadingState;
  /** Seconds since the autopilot sent it, as the backend reported it. */
  age_s: number | null;
}

export type Source = "REAL VEHICLE" | "ARDUPILOT SITL" | "SYNTHETIC / TEST" | "UNKNOWN";
export type LinkState = "CONNECTED" | "DISCONNECTED" | "STALE" | "NO DATA" | "UNAVAILABLE" | "SIMULATION" | "UNKNOWN";

/** How often the selected aircraft's telemetry is requested. */
export const HUD_POLL_MS = 500;
/**
 * The feed (not a reading) is old when the last successful answer is older
 * than this. A transport rule for this screen only: the readings' own
 * freshness is always the backend's.
 */
export const FEED_STALE_MS = 2500;

const UNAVAILABLE: Reading<never> = { value: null, state: "UNAVAILABLE", age_s: null };

function state(status: Freshness | undefined): ReadingState {
  return status === "FRESH" ? "LIVE" : status === "STALE" ? "STALE" : "NO DATA";
}

function finite(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

/** One number out of a timed struct; NO DATA when the struct or the number is absent. */
export function fieldReading(field: TimedField | undefined, key: string | null, feedOld: boolean): Reading {
  if (!field) return UNAVAILABLE;
  const raw = key === null ? field.value : (field.value as Record<string, unknown> | null)?.[key];
  const value = finite(raw);
  let s: ReadingState = value === null ? "NO DATA" : state(field.status);
  if (s === "LIVE" && feedOld) s = "STALE";
  return { value: s === "NO DATA" ? null : value, state: s, age_s: field.age_s };
}

export function anyReading<T>(field: TimedField | undefined, pick: (v: unknown) => T | null, feedOld: boolean): Reading<T> {
  if (!field) return UNAVAILABLE;
  const value = field.value === null ? null : pick(field.value);
  let s: ReadingState = value === null ? "NO DATA" : state(field.status);
  if (s === "LIVE" && feedOld) s = "STALE";
  return { value: s === "NO DATA" ? null : value, state: s, age_s: field.age_s };
}

/**
 * ArduPilot sends a measured airspeed only with an airspeed sensor fitted,
 * enabled and healthy. Without one, VFR_HUD carries the autopilot's estimate,
 * which can simply be the GPS ground speed.
 */
export type AirspeedSource = "SENSOR" | "ESTIMATE" | "UNVERIFIED";

export function airspeedSourceOf(field: TimedField | undefined): AirspeedSource | null {
  const v = field?.value as Record<string, unknown> | null | undefined;
  if (!v || finite(v.airspeed_mps) === null) return null;
  return v.source === "SENSOR" || v.source === "ESTIMATE" ? v.source : "UNVERIFIED";
}

export const AIRSPEED_LABEL: Record<AirspeedSource, { short: string; detail: string }> = {
  SENSOR: { short: "MEASURED", detail: "Measured by the aircraft's airspeed sensor" },
  ESTIMATE: {
    short: "ESTIMATE",
    detail: "No airspeed sensor in use: the autopilot's estimate, which may equal ground speed",
  },
  UNVERIFIED: {
    short: "SOURCE UNVERIFIED",
    detail: "The aircraft has not reported a healthy airspeed sensor: treat as an estimate",
  },
};

export function sourceOf(card: DroneCard | null): Source {
  if (!card) return "UNKNOWN";
  return card.command_scope === "SITL" ? "ARDUPILOT SITL" : "UNKNOWN";
}

export function linkState(card: DroneCard | null, wsOpen: boolean): LinkState {
  if (!card) return "NO DATA";
  if (!wsOpen) return "STALE";
  if (card.connection_state === "CONNECTED") return card.command_scope === "SITL" ? "SIMULATION" : "CONNECTED";
  if (card.connection_state === "DEGRADED") return "STALE";
  if (card.connection_state === "DISCONNECTED" || card.connection_state === "ERROR") return "DISCONNECTED";
  return "UNKNOWN"; // still discovering, connecting or identifying
}

export interface HudMessage {
  at: string | null;
  severity: string;
  text: string;
  /** Prefer these in the list (pre-arm, GPS, EKF, battery, failsafe, link). */
  priority: number;
  kind: string;
  drone_id: string;
}

const KINDS: [RegExp, string, number][] = [
  [/failsafe/i, "FAILSAFE", 0],
  [/^prearm|pre-arm/i, "PRE-ARM", 1],
  [/\bekf|\bekf3|variance|yaw.?reset/i, "EKF", 2],
  [/\bgps|\bfix\b|hdop|sats?\b/i, "GPS", 3],
  [/batt|voltage|\bbattery/i, "BATTERY", 4],
];
const CRITICAL = new Set(["EMERGENCY", "ALERT", "CRITICAL", "ERROR"]);

export function classify(text: string, severity: string): { kind: string; priority: number } {
  for (const [re, kind, p] of KINDS) if (re.test(text)) return { kind, priority: p };
  return CRITICAL.has(severity.toUpperCase()) ? { kind: "AUTOPILOT", priority: 5 } : { kind: "INFO", priority: 9 };
}

/** Status texts the autopilot sent, important ones first, then newest first. */
export function vehicleMessages(detail: DroneDetail | null, droneId: string): HudMessage[] {
  if (!detail || detail.drone_id !== droneId) return [];
  const out = detail.status_texts
    .filter((s) => typeof s.text === "string" && s.text.trim() !== "")
    .map((s) => {
      const severity = (s.severity ?? "UNKNOWN").toUpperCase();
      const c = classify(s.text as string, severity);
      return { at: s.at ?? s.received_at ?? null, severity, text: s.text as string, drone_id: droneId, ...c };
    });
  return out.reverse().sort((a, b) => a.priority - b.priority);
}

export interface HudModel {
  drone_id: string;
  system_id: number | null;
  observed_system_id: number | null;
  role: string;
  source: Source;
  link: LinkState;
  last_contact_age_s: number | null;
  /** LIVE only when fresh answers carry data the aircraft actually sent. An
   * answer that only says "never heard" is NO DATA, never green. */
  feed: "LIVE" | "STALE" | "NO DATA";
  /** The telemetry request itself is being answered (says nothing about the aircraft). */
  api_answering: boolean;
  roll: Reading;
  pitch: Reading;
  heading: Reading;
  altitude_rel: Reading;
  altitude_msl: Reading;
  vertical_speed: Reading;
  ground_speed: Reading;
  /** VFR_HUD airspeed from the backend. UNAVAILABLE when the backend has no
   * such field. Never replaced by ground speed. */
  airspeed: Reading;
  /** Where the airspeed comes from; null when there is no airspeed value. */
  airspeed_source: AirspeedSource | null;
  battery_voltage: Reading;
  battery_current: Reading;
  battery_percent: Reading;
  gps_fix: Reading<string>;
  satellites: Reading;
  hdop_m: Reading;
  flight_mode: Reading<string>;
  armed: Reading<boolean>;
  in_air: Reading<boolean>;
  latitude: Reading;
  longitude: Reading;
  prearm_failures: string[];
  /** GPS_RAW_INT fix type number (0..6), for the fix annunciator. */
  fix_type: Reading;
  /** Backend field vertical_accuracy_m: from GPS_RAW_INT epv, which is VDOP x100. */
  vdop: Reading;
  /** BATTERY_STATUS (MAVLink) of the primary pack; separate from the SYS_STATUS battery above. */
  battery_temp_c: Reading;
  pack: Reading<BatteryPack>;
  /** Number of packs reporting BATTERY_STATUS; null when the backend has no such field. */
  pack_count: number | null;
  landed_state: Reading<string>;
  mission: Reading<{ current: number; total: number }>;
  home: Reading<{ latitude: number; longitude: number }>;
  /** SYS_STATUS / EKF checks as the backend reports them; null entries are unknown. */
  health: Reading<Record<string, boolean | null>>;
  /** Straight-line distance between two reported positions. Computed here, labelled as such. */
  home_distance_m: number | null;
  geofence: string;
}

/**
 * The model for one aircraft. ``detail`` is ignored unless it is for the same
 * aircraft; ``feedAgeMs`` is the time since the last successful telemetry
 * answer (null: none yet).
 */
export function hudModel(card: DroneCard, detail: DroneDetail | null, feedAgeMs: number | null, wsOpen: boolean): HudModel {
  const d = detail && detail.drone_id === card.drone_id ? detail : null;
  const answering = d !== null && feedAgeMs !== null && feedAgeMs <= FEED_STALE_MS;
  // Something from the aircraft has been received: a last-contact time, or any field with a value.
  const heard = card.last_contact_age_s !== null && card.last_contact_age_s !== undefined
    || Object.values(d?.telemetry ?? {}).some((v) => v !== null && typeof v === "object" && "status" in v && (v as { status?: string }).status !== "NO_DATA");
  const feed = d === null || feedAgeMs === null || !heard ? "NO DATA" : feedAgeMs > FEED_STALE_MS ? "STALE" : "LIVE";
  const old = feed !== "LIVE";
  const t = d?.telemetry ?? {};
  const has = d !== null;
  const f = (name: string, key: string | null): Reading => (has ? fieldReading(t[name], key, old) : noData<number>());
  const model: HudModel = {
    drone_id: card.drone_id,
    system_id: d?.identity?.system_id ?? card.observed_system_id ?? null,
    observed_system_id: card.observed_system_id ?? null,
    role: card.role,
    source: sourceOf(card),
    link: linkState(card, wsOpen),
    last_contact_age_s: card.last_contact_age_s,
    api_answering: answering,
    feed,
    roll: f("attitude", "roll_deg"),
    pitch: f("attitude", "pitch_deg"),
    heading: f("heading", null),
    altitude_rel: f("position", "relative_altitude_m"),
    altitude_msl: f("position", "absolute_altitude_m"),
    vertical_speed: f("velocity", "vertical_speed_mps"),
    ground_speed: f("velocity", "ground_speed_mps"),
    airspeed: has ? fieldReading(t.airspeed, "airspeed_mps", old) : noData<number>(),
    airspeed_source: has ? airspeedSourceOf(t.airspeed) : null,
    battery_voltage: f("battery", "voltage_v"),
    battery_current: f("battery", "current_a"),
    battery_percent: f("battery", "remaining_percent"),
    gps_fix: has ? anyReading(t.gps, (v) => str((v as Record<string, unknown>).fix_type_name), old) : noData(),
    satellites: f("gps", "satellites"),
    hdop_m: f("gps", "horizontal_accuracy_m"),
    flight_mode: has ? anyReading(t.flight_mode, str, old) : noData(),
    armed: has ? anyReading(t.armed, bool, old) : noData(),
    in_air: has ? anyReading(t.in_air, bool, old) : noData(),
    latitude: f("position", "latitude"),
    longitude: f("position", "longitude"),
    prearm_failures: card.prearm_failures ?? [],
    fix_type: f("gps", "fix_type"),
    vdop: f("gps", "vertical_accuracy_m"),
    battery_temp_c: f("battery_status", "temperature_c"),
    pack: has ? anyReading(t.battery_status, packOf, old) : noData(),
    pack_count: d && Array.isArray(d.battery_packs) ? d.battery_packs.length : null,
    landed_state: has ? anyReading(t.landed_state, str, old) : noData(),
    mission: has ? anyReading(t.mission_progress, (v) => {
      const r = v as Record<string, unknown>;
      const c = finite(r.current); const n = finite(r.total);
      return c === null || n === null ? null : { current: c, total: n };
    }, old) : noData(),
    home: has ? anyReading(t.home, latLon, old) : noData(),
    health: has ? anyReading(t.health, (v) => (v && typeof v === "object" ? (v as Record<string, boolean | null>) : null), old) : noData(),
    home_distance_m: null,
    geofence: typeof d?.geofence?.status === "string" ? (d.geofence.status as string) : "UNKNOWN",
  };
  const pos = latLon(t.position?.value);
  if (has && pos && model.home.value && model.latitude.value !== null) model.home_distance_m = distanceM(pos, model.home.value);
  return model;
}

export interface BatteryPack {
  battery_id: number | null;
  pack_voltage_v: number | null;
  /** Only when the aircraft reports individual cells; never the pack total. */
  cell_voltages_v: number[] | null;
  consumed_mah: number | null;
  consumed_wh: number | null;
  remaining_percent: number | null;
  temperature_c: number | null;
  time_remaining_s: number | null;
  /** The autopilot's own judgement: OK, LOW, CRITICAL, EMERGENCY, FAILED, UNHEALTHY, CHARGING. */
  charge_state: string | null;
  battery_type: string | null;
  function: string | null;
  faults: string[];
}

function packOf(v: unknown): BatteryPack | null {
  if (!v || typeof v !== "object") return null;
  const r = v as Record<string, unknown>;
  const cells = Array.isArray(r.cell_voltages_v) && r.cell_voltages_v.every((c) => finite(c) !== null) ? (r.cell_voltages_v as number[]) : null;
  return {
    battery_id: finite(r.battery_id),
    pack_voltage_v: finite(r.pack_voltage_v),
    cell_voltages_v: cells && cells.length ? cells : null,
    consumed_mah: finite(r.consumed_mah),
    consumed_wh: finite(r.consumed_wh),
    remaining_percent: finite(r.remaining_percent),
    temperature_c: finite(r.temperature_c),
    time_remaining_s: finite(r.time_remaining_s),
    charge_state: str(r.charge_state),
    battery_type: str(r.battery_type),
    function: str(r.function),
    faults: Array.isArray(r.faults) ? r.faults.filter((x): x is string => typeof x === "string") : [],
  };
}

const CHARGE_BAD = new Set(["CRITICAL", "EMERGENCY", "FAILED", "UNHEALTHY"]);

function latLon(v: unknown): { latitude: number; longitude: number } | null {
  if (!v || typeof v !== "object") return null;
  const r = v as Record<string, unknown>;
  const la = finite(r.latitude); const lo = finite(r.longitude);
  return la === null || lo === null ? null : { latitude: la, longitude: lo };
}

/** Haversine distance in metres. */
export function distanceM(a: { latitude: number; longitude: number }, b: { latitude: number; longitude: number }): number {
  const rad = Math.PI / 180;
  const dLa = (b.latitude - a.latitude) * rad;
  const dLo = (b.longitude - a.longitude) * rad;
  const h = Math.sin(dLa / 2) ** 2 + Math.cos(a.latitude * rad) * Math.cos(b.latitude * rad) * Math.sin(dLo / 2) ** 2;
  return 2 * 6371008.8 * Math.asin(Math.min(1, Math.sqrt(h)));
}

function noData<T>(): Reading<T> {
  return { value: null, state: "NO DATA", age_s: null };
}
function str(v: unknown): string | null {
  return typeof v === "string" && v !== "" ? v : null;
}
function bool(v: unknown): boolean | null {
  return typeof v === "boolean" ? v : null;
}

// -- instrument geometry --------------------------------------------------------
/** Pixels per degree of pitch on the attitude indicator. */
export const PITCH_PX_PER_DEG = 5;

/**
 * The horizon's transform: the sky/ground moves opposite to the aircraft.
 * Roll right (positive) turns the horizon left (counter-clockwise on screen);
 * nose up (positive pitch) moves the horizon down. null: nothing valid to draw.
 */
export function horizonTransform(roll: number | null, pitch: number | null): { rotate: number; translateY: number } | null {
  if (roll === null || pitch === null || !Number.isFinite(roll) || !Number.isFinite(pitch)) return null;
  if (Math.abs(roll) > 180 || Math.abs(pitch) > 90) return null; // out of range: not drawn
  return { rotate: -roll, translateY: pitch * PITCH_PX_PER_DEG };
}

/** The compass card turns so the aircraft's heading sits under the lubber line. */
export function compassRotation(heading: number | null): number | null {
  if (heading === null || !Number.isFinite(heading)) return null;
  return -(((heading % 360) + 360) % 360);
}

export function show(r: Reading, digits = 1, unit = ""): string {
  if (r.state === "UNAVAILABLE") return "UNAVAILABLE";
  if (r.value === null) return "NO DATA";
  return `${r.value.toFixed(digits)}${unit ? ` ${unit}` : ""}`;
}

// -- messages, warnings and annunciators -------------------------------------------

/** Status texts in the order they arrived, newest first, classified. */
export function messageLog(detail: DroneDetail | null, droneId: string): HudMessage[] {
  if (!detail || detail.drone_id !== droneId) return [];
  return detail.status_texts
    .filter((s) => typeof s.text === "string" && s.text.trim() !== "")
    .map((s) => {
      const severity = (s.severity ?? "UNKNOWN").toUpperCase();
      return { at: s.at ?? s.received_at ?? null, severity, text: s.text as string, drone_id: droneId, ...classify(s.text as string, severity) };
    })
    .reverse();
}

export type WarnLevel = "CRITICAL" | "WARNING" | "CAUTION";
export interface HudWarning {
  level: WarnLevel;
  /** Where it comes from: LINK, TELEMETRY, IDENTITY, BACKEND ALERT, VEHICLE, PRE-ARM, HEALTH, GPS, GEOFENCE, HEADING. */
  source: string;
  title: string;
  detail?: string;
  at?: string | null;
}

const LEVEL_ORDER: Record<WarnLevel, number> = { CRITICAL: 0, WARNING: 1, CAUTION: 2 };

/** Backend alerts for this aircraft only. */
export function alertsFor(alerts: ActiveAlert[], droneId: string): ActiveAlert[] {
  return alerts.filter((a) => a.drone_id === droneId);
}

const HEALTH_LABEL: Record<string, string> = {
  // SYS_STATUS present AND healthy bits; the backend's field names say
  // "calibration" but they are not calibration evidence.
  gyrometer_calibration_ok: "Gyro present & healthy",
  accelerometer_calibration_ok: "Accelerometer present & healthy",
  magnetometer_calibration_ok: "Magnetometer present & healthy",
  local_position_ok: "EKF local position",
  global_position_ok: "EKF global position",
  home_position_ok: "Home position set",
  armable: "Autopilot pre-arm checks",
};
export function healthLabel(key: string): string {
  return HEALTH_LABEL[key] ?? key.replace(/_/g, " ");
}
export function healthChecks(m: HudModel): { key: string; label: string; ok: boolean | null }[] {
  const h = m.health.value;
  return Object.keys(HEALTH_LABEL).map((key) => ({ key, label: healthLabel(key), ok: h && typeof h[key] === "boolean" ? (h[key] as boolean) : null }));
}

/**
 * Everything that needs the operator's attention, from what the backend and
 * the aircraft reported. Nothing is inferred from silence except that the
 * silence itself is reported (link, feed).
 */
export function hudWarnings(card: DroneCard, m: HudModel, messages: HudMessage[], alerts: ActiveAlert[], feedFailed: boolean): HudWarning[] {
  const out: HudWarning[] = [];
  const heard = m.last_contact_age_s === null ? "never heard" : `last heard ${m.last_contact_age_s.toFixed(1)} s ago`;
  if (m.link === "DISCONNECTED") out.push({ level: "CRITICAL", source: "LINK", title: "No link to the aircraft", detail: [card.link_problem, card.last_error, heard].filter(Boolean).join(" · ") });
  else if (m.link === "STALE") out.push({ level: "WARNING", source: "LINK", title: card.connection_state === "DEGRADED" ? "Link degraded" : "Live feed to this screen interrupted", detail: heard });
  else if (m.link === "UNKNOWN") out.push({ level: "CAUTION", source: "LINK", title: `Link ${card.connection_state.toLowerCase()}`, detail: heard });
  if (feedFailed) out.push({ level: "WARNING", source: "TELEMETRY", title: "Telemetry request failing", detail: "Readings are frozen at the last answer and shown STALE" });
  else if (m.feed === "STALE") out.push({ level: "WARNING", source: "TELEMETRY", title: "Telemetry answers are old" });
  if (card.identity_status === "REJECTED") out.push({ level: "CRITICAL", source: "IDENTITY", title: "A different airframe answered on this endpoint", detail: card.identity_reason ?? undefined });
  for (const a of alerts) {
    const level: WarnLevel = a.severity === "EMERGENCY" || a.severity === "CRITICAL" ? "CRITICAL" : a.severity === "WARNING" ? "WARNING" : "CAUTION";
    out.push({ level, source: "BACKEND ALERT", title: a.message, detail: a.code + (a.acknowledged_at ? " · acknowledged" : ""), at: a.last_seen_at ?? a.raised_at });
  }
  for (const x of messages.filter((x) => x.kind === "FAILSAFE").slice(0, 3)) out.push({ level: "CRITICAL", source: "VEHICLE", title: x.text, detail: x.severity, at: x.at });
  for (const t of m.prearm_failures) out.push({ level: "CAUTION", source: "PRE-ARM", title: t });
  if (m.health.value) {
    for (const c of healthChecks(m)) if (c.ok === false) out.push({ level: "CAUTION", source: "HEALTH", title: `${c.label}: not OK`, detail: m.health.state === "STALE" ? "reading stale" : undefined });
  }
  const pk = m.pack.value;
  if (pk && pk.charge_state && pk.charge_state !== "OK" && pk.charge_state !== "CHARGING") {
    out.push({ level: CHARGE_BAD.has(pk.charge_state) ? "CRITICAL" : "WARNING", source: "BATTERY", title: `Autopilot reports battery ${pk.charge_state}`, detail: `BATTERY_STATUS pack ${pk.battery_id ?? "?"}${m.pack.state === "STALE" ? " · stale" : ""}` });
  }
  if (pk && pk.faults.length) out.push({ level: "CRITICAL", source: "BATTERY", title: `Battery fault: ${pk.faults.join(", ").replace(/_/g, " ")}`, detail: `BATTERY_STATUS pack ${pk.battery_id ?? "?"}` });
  if (m.fix_type.value !== null && m.fix_type.value < 3) out.push({ level: m.fix_type.value < 2 ? "WARNING" : "CAUTION", source: "GPS", title: `GPS ${m.gps_fix.value ?? "fix " + m.fix_type.value}`, detail: m.satellites.value === null ? undefined : `${m.satellites.value} satellites` });
  if (m.geofence === "BREACHED") out.push({ level: "CRITICAL", source: "GEOFENCE", title: "Geofence breached" });
  else if (m.geofence === "NEAR_BOUNDARY") out.push({ level: "WARNING", source: "GEOFENCE", title: "Near the geofence boundary" });
  if (card.heading_reference === "NO_COMPASS") out.push({ level: "CAUTION", source: "HEADING", title: "No usable compass: heading is a gyro/EKF estimate", detail: card.heading_reference_reason ?? undefined });
  return out.sort((a, b) => LEVEL_ORDER[a.level] - LEVEL_ORDER[b.level]);
}

export type Tone = "ok" | "caution" | "warn" | "bad" | "info" | "unknown";
export interface Annunciator { key: string; label: string; value: string; tone: Tone; title: string }

function staleSuffix(r: Reading<unknown>): string {
  return r.state === "STALE" ? " · STALE" : "";
}

/** One tile per system, Mission Planner style. Grey whenever the fact is unknown. */
export function annunciators(card: DroneCard, m: HudModel, alerts: ActiveAlert[], feedFailed: boolean): Annunciator[] {
  const link: Annunciator = {
    key: "link", label: "LINK", value: m.link,
    tone: m.link === "CONNECTED" || m.link === "SIMULATION" ? "ok" : m.link === "DISCONNECTED" ? "bad" : m.link === "STALE" ? "warn" : "unknown",
    title: `Backend connection state ${card.connection_state}`,
  };
  const feed: Annunciator = {
    key: "telem", label: "TELEMETRY", value: feedFailed ? "FAILING" : m.feed,
    tone: feedFailed ? "bad" : m.feed === "LIVE" ? "ok" : m.feed === "STALE" ? "warn" : "unknown",
    title: "GET /drones/{id}/telemetry, polled every 0.5 s",
  };
  const ft = m.fix_type.value;
  const gps: Annunciator = {
    key: "gps", label: "GPS", value: ft === null ? (m.fix_type.state === "UNAVAILABLE" ? "UNAVAILABLE" : "NO DATA") : `${m.gps_fix.value ?? ft}${staleSuffix(m.fix_type)}`,
    tone: ft === null || m.fix_type.state === "STALE" ? "unknown" : ft >= 3 ? "ok" : ft === 2 ? "caution" : "bad",
    title: "GPS_RAW_INT fix type",
  };
  const hv = m.health.value;
  const ekfOk = hv && typeof hv.global_position_ok === "boolean" ? hv.global_position_ok : null;
  const ekf: Annunciator = {
    key: "ekf", label: "EKF POSITION", value: ekfOk === null ? "NO DATA" : `${ekfOk ? "OK" : "NOT OK"}${staleSuffix(m.health)}`,
    tone: ekfOk === null || m.health.state === "STALE" ? "unknown" : ekfOk ? "ok" : "bad",
    title: "EKF_STATUS_REPORT absolute horizontal position flag",
  };
  const armable = hv && typeof hv.armable === "boolean" ? hv.armable : null;
  const pre = m.prearm_failures.length;
  const prearm: Annunciator = {
    key: "prearm", label: "PRE-ARM", value: pre ? `${pre} FAILING` : armable === null ? "NO DATA" : armable ? "ARMABLE" : "NOT ARMABLE",
    tone: pre ? "caution" : armable === null || m.health.state === "STALE" ? "unknown" : armable ? "ok" : "caution",
    title: "SYS_STATUS pre-arm bit and PreArm messages of the last 90 s",
  };
  const ref = card.heading_reference ?? "UNKNOWN";
  const compass: Annunciator = {
    key: "compass", label: "COMPASS", value: ref === "COMPASS" ? "OK" : ref === "NO_COMPASS" ? "NOT IN USE" : "UNKNOWN",
    tone: ref === "COMPASS" ? "ok" : ref === "NO_COMPASS" ? "caution" : "unknown",
    title: card.heading_reference_reason ?? "Compass present, enabled and healthy (SYS_STATUS)",
  };
  const battAlerts = alerts.filter((a) => /batt/i.test(`${a.code} ${a.category}`));
  const worst = battAlerts.find((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY") ?? battAlerts[0];
  const pk = m.pack.state === "LIVE" ? m.pack.value : null;
  const pkBad = pk && (pk.faults.length > 0 || (pk.charge_state !== null && CHARGE_BAD.has(pk.charge_state)));
  const pkLow = pk && pk.charge_state === "LOW";
  const battery: Annunciator = pkBad || (pkLow && !worst) ? {
    key: "battery", label: "BATTERY", value: pk!.faults.length ? "FAULT" : (pk!.charge_state as string),
    tone: pkBad ? "bad" : "warn", title: "The autopilot's own battery state (BATTERY_STATUS)",
  } : {
    key: "battery", label: "BATTERY",
    value: worst ? worst.severity : m.battery_voltage.value === null && m.battery_percent.value === null ? "NO DATA" : `NO ALERT${staleSuffix(m.battery_voltage)}`,
    tone: worst ? (worst.severity === "WARNING" || worst.severity === "INFO" ? "warn" : "bad") : m.battery_voltage.value === null ? "unknown" : "info",
    title: worst ? worst.message : "Battery thresholds are the backend's; no battery alert is active",
  };
  const fence: Annunciator = {
    key: "fence", label: "GEOFENCE", value: m.geofence,
    tone: m.geofence === "INSIDE" ? "ok" : m.geofence === "NEAR_BOUNDARY" ? "warn" : m.geofence === "BREACHED" ? "bad" : "unknown",
    title: "Backend geofence status",
  };
  const al: Annunciator = {
    key: "alerts", label: "ALERTS", value: alerts.length ? `${alerts.length} ACTIVE` : "NONE",
    tone: alerts.some((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY") ? "bad" : alerts.length ? "warn" : m.link === "STALE" ? "unknown" : "ok",
    title: "Backend alerts raised for this aircraft",
  };
  // Backend alerts are listed (and counted) under Messages; the count is kept
  // here only when one is active, so the tiles stay one glance wide.
  return alerts.length ? [link, feed, gps, ekf, prearm, compass, battery, al] : [link, feed, gps, ekf, prearm, compass, battery, fence];
}

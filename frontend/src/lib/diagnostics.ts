/**
 * Vehicle Setup & Pre-arm Diagnostics: every check of ONE aircraft, each with
 * its state, the evidence behind it, where that evidence comes from and how old
 * it is. Pure functions over existing backend answers:
 *
 *  - the WebSocket fleet card (link, identity, pre-arm texts of the last 90 s,
 *    heading reference, execution gate is separate),
 *  - GET /drones/{id}/telemetry (readings with backend freshness, status texts,
 *    BATTERY_STATUS packs, ArduPilot safety parameters read with
 *    PARAM_REQUEST_READ),
 *  - GET /drones/{id}/health (link diagnostics, active alerts),
 *  - telemetry.sensors (raw SYS_STATUS present/enabled/health bits) and
 *    telemetry.ekf (raw EKF_STATUS_REPORT flags and variances) when the
 *    backend sends them; an older backend without them shows UNAVAILABLE.
 *
 * Rules:
 *  - PASS only for a positively verified, LIVE fact. Stale evidence is STALE,
 *    missing evidence is UNKNOWN, a field the backend does not expose is
 *    UNAVAILABLE. None of these ever counts as PASS.
 *  - Nothing missing becomes zero; nothing is inferred from silence.
 *  - Answers for another aircraft are ignored (no leak between aircraft).
 *  - SYS_STATUS sensor bits are presence/health, never calibration.
 */
import type { ActiveAlert, AutopilotConfig, AutopilotConfigItem, DroneCard, DroneDetail, DroneHealth } from "../api/types";
import { anyReading, classify, hudModel, linkState, messageLog, sourceOf, type HudMessage, type HudModel, type Reading } from "./hud.ts";

/** One SYS_STATUS sensor bit as the backend sends it (telemetry.sensors). */
export interface RawSensorBit { name: string; bit: number; present: boolean; enabled: boolean; healthy: boolean }
/** EKF_STATUS_REPORT as the backend sends it (telemetry.ekf). Variances are ArduPilot test ratios, unitless. */
export interface RawEkf {
  flags: number;
  flag_states: Record<string, boolean>;
  velocity_variance: number | null;
  pos_horiz_variance: number | null;
  pos_vert_variance: number | null;
  compass_variance: number | null;
  terrain_alt_variance: number | null;
  airspeed_variance?: number | null;
}
/** ArduPilot's default EKF failsafe threshold (FS_EKF_THRESH). */
export const EKF_VARIANCE_LIMIT = 0.8;
const SHORT_FLAG: Record<string, string> = { VELOCITY_HORIZ: "horizontal", VELOCITY_VERT: "vertical" };

function bitWords(b: RawSensorBit): string {
  if (!b.present) return "not present";
  if (!b.enabled) return b.healthy ? "present, disabled" : "present, disabled, unhealthy";
  return b.healthy ? "present, enabled & healthy" : "present, enabled, UNHEALTHY";
}

export type CheckState = "PASS" | "FAIL" | "ATTENTION" | "STALE" | "UNKNOWN" | "UNAVAILABLE" | "INFO";

export interface Check {
  id: string;
  label: string;
  state: CheckState;
  /** What was reported, in words and units; never a substituted value. */
  value: string;
  /** The MAVLink message or backend field the evidence comes from. */
  source: string;
  age_s: number | null;
  /** One line: why this state. */
  why: string;
  /** Part of the readiness verdict. */
  required?: boolean;
  /** Raw evidence for the expandable detail. */
  evidence?: [string, string][];
}

export type Readiness = "READY" | "NOT READY" | "CHECK REQUIRED" | "UNKNOWN" | "STALE";

export interface PrearmMessage {
  text: string;
  severity: string;
  at: string | null;
  subsystem: string;
  /** CURRENT: among the PreArm texts the backend holds for the last 90 s. */
  when: "CURRENT" | "HISTORY";
}

export interface Diagnostics {
  model: HudModel;
  source: string;
  link: string;
  readiness: Readiness;
  readinessWhy: string;
  counts: Record<CheckState, number>;
  required: Check[];
  identity: Check[];
  sensors: Check[];
  gps: Check[];
  ekf: Check[];
  compass: Check[];
  battery: Check[];
  failsafe: Check[];
  prearm: PrearmMessage[];
  /** Raw ArduPilot parameter rows, grouped as the backend groups them. */
  config: AutopilotConfig | null;
  alerts: ActiveAlert[];
  feedFailed: boolean;
  /** HEARTBEAT type as the backend reports it, e.g. QUADROTOR; null = not reported. */
  vehicleType: string | null;
  /** Every STATUSTEXT of this aircraft, newest first. */
  logTexts: HudMessage[];
}

// -- small helpers -----------------------------------------------------------------

const yes = (b: boolean) => (b ? "YES" : "NO");

function age(r: Reading<unknown>): number | null {
  return r.state === "NO DATA" || r.state === "UNAVAILABLE" ? null : r.age_s;
}

/** State of a check whose evidence is a reading: PASS/FAIL only when LIVE. */
function judge(r: Reading<unknown>, ok: boolean | null): CheckState {
  if (r.state === "UNAVAILABLE") return "UNAVAILABLE";
  if (r.state === "NO DATA" || ok === null) return "UNKNOWN";
  if (r.state === "STALE") return "STALE";
  return ok ? "PASS" : "FAIL";
}

function word(r: Reading<unknown>, text: string | null): string {
  if (r.state === "UNAVAILABLE") return "not provided by backend";
  if (r.state === "NO DATA" || r.value === null) return "no data";
  return text ?? String(r.value);
}

function healthBit(m: HudModel, key: string): boolean | null {
  const h = m.health.value;
  return h && typeof h[key] === "boolean" ? (h[key] as boolean) : null;
}

function configItem(config: AutopilotConfig | null, ...params: string[]): AutopilotConfigItem | null {
  if (!config) return null;
  for (const p of params) {
    const it = config.items.find((i) => i.param === p);
    if (it) return it;
  }
  return null;
}

/** An ArduPilot parameter row as a check. Read != working: NOT_VALIDATED is INFO, never PASS. */
export function configCheck(config: AutopilotConfig | null, item: AutopilotConfigItem): Check {
  const blocking = config?.blocking.includes(item.param) ?? false;
  const state: CheckState = blocking
    ? "FAIL"
    : item.status === "MISSING" ? "UNKNOWN"
    : item.status === "DISABLED" || item.status === "MISMATCH" ? "ATTENTION"
    : item.status === "MATCHES" ? "PASS"
    : "INFO";
  return {
    id: `param-${item.param}`,
    label: item.param,
    state,
    value: item.value === null ? "not returned" : `${item.value}${item.status === "NOT_VALIDATED" ? " · configured, not validated" : ""}`,
    source: "PARAM_VALUE (read-only parameter read)",
    age_s: null,
    why: `${CONFIG_WORD[item.status]}${blocking ? " · blocks launch" : ""}: ${item.meaning}`,
    evidence: [["Group", item.group], ["Backend status", item.status], ["Required by fleet policy", yes(item.required)], ["Read", config ? config.read_at : "never"]],
  };
}

export const CONFIG_WORD: Record<string, string> = {
  MISSING: "Not returned",
  DISABLED: "Disabled",
  MISMATCH: "Mismatch",
  NOT_VALIDATED: "Configured, not validated",
  MATCHES: "Matches fleet",
  INFO: "Information",
};

// -- PreArm messages ------------------------------------------------------------------

/** ArduPilot PreArm prefixes; anything else is OTHER rather than a guess. */
const SUBSYSTEMS: [RegExp, string][] = [
  [/compass|mag\b|magnet/i, "COMPASS"],
  [/\bgps|fix\b|hdop|sats/i, "GPS"],
  [/\bekf|ahrs|position estimate|yaw/i, "EKF / AHRS"],
  [/batt|voltage low|capacity/i, "BATTERY"],
  [/\bins\b|gyro|accel/i, "IMU"],
  [/baro|altitude disparity/i, "BAROMETER"],
  [/\brc\b|throttle|radio/i, "RC"],
  [/fence/i, "GEOFENCE"],
  [/board voltage|servo voltage|vcc/i, "POWER"],
  [/logging|sd card|log/i, "LOGGING"],
  [/param|check firmware|internal errors?/i, "SYSTEM"],
  [/motors?|esc|safety switch/i, "MOTORS"],
  [/mode|flight mode/i, "MODE"],
];

export function prearmSubsystem(text: string): string {
  const t = text.replace(/^PreArm:\s*/i, "");
  for (const [re, s] of SUBSYSTEMS) if (re.test(t)) return s;
  return "OTHER";
}

const PREARM = /^\s*PreArm:/i;

export function prearmMessages(card: DroneCard, detail: DroneDetail | null): PrearmMessage[] {
  const current = new Set((card.prearm_failures ?? []).map((t) => t.trim()));
  const out: PrearmMessage[] = [];
  const seenCurrent = new Set<string>();
  const texts = detail && detail.drone_id === card.drone_id ? detail.status_texts : [];
  for (const s of [...texts].reverse()) {
    const text = (s.text ?? "").trim();
    if (!PREARM.test(text)) continue;
    const isCurrent = current.has(text) && !seenCurrent.has(text);
    if (isCurrent) seenCurrent.add(text);
    out.push({ text, severity: (s.severity ?? "UNKNOWN").toUpperCase(), at: s.at ?? s.received_at ?? null, subsystem: prearmSubsystem(text), when: isCurrent ? "CURRENT" : "HISTORY" });
  }
  // Held by the backend for the last 90 s but no longer in the text buffer.
  for (const text of current) {
    if (!seenCurrent.has(text)) out.unshift({ text, severity: "UNKNOWN", at: null, subsystem: prearmSubsystem(text), when: "CURRENT" });
  }
  return out;
}

// -- the model ---------------------------------------------------------------------------

export function diagnostics(
  card: DroneCard,
  detailIn: DroneDetail | null,
  healthIn: DroneHealth | null,
  alertsIn: ActiveAlert[],
  feedAgeMs: number | null,
  wsOpen: boolean,
  feedFailed: boolean,
): Diagnostics {
  const detail = detailIn && detailIn.drone_id === card.drone_id ? detailIn : null;
  const health = healthIn && healthIn.drone_id === card.drone_id ? healthIn : null;
  const alerts = alertsIn.filter((a) => a.drone_id === card.drone_id);
  const m = hudModel(card, detail, feedAgeMs, wsOpen);
  const config = detail?.autopilot_config ?? null;
  const link = linkState(card, wsOpen);
  const ref = card.heading_reference ?? "UNKNOWN";
  const prearm = prearmMessages(card, detail);
  const currentPrearm = prearm.filter((p) => p.when === "CURRENT");
  const rawOld = m.feed !== "LIVE";
  const rawReading = <T,>(name: string, pick: (v: unknown) => T | null): Reading<T> =>
    detail ? anyReading(detail.telemetry?.[name], pick, rawOld) : { value: null, state: "NO DATA", age_s: null };
  const sensorBits = rawReading("sensors", (v) => {
    const list = (v as { sensors?: unknown } | null)?.sensors;
    return Array.isArray(list) ? (list as RawSensorBit[]) : null;
  });
  const ekfRaw = rawReading("ekf", (v) => (v && typeof (v as RawEkf).flags === "number" && typeof (v as RawEkf).flag_states === "object" ? (v as RawEkf) : null));
  const bitOf = (name: string): RawSensorBit | null => sensorBits.value?.find((b) => b.name === name) ?? null;
  const flag = (name: string): boolean | null => {
    const f = ekfRaw.value?.flag_states?.[name];
    return typeof f === "boolean" ? f : null;
  };

  // identity & link -------------------------------------------------------------
  const linkCheck: Check = {
    id: "link", label: "Aircraft link", required: true,
    state: link === "CONNECTED" || link === "SIMULATION" ? "PASS" : link === "DISCONNECTED" ? "FAIL" : link === "STALE" ? "STALE" : "UNKNOWN",
    value: `${card.connection_state}${card.link_problem ? ` · ${card.link_problem}` : ""}`,
    source: "Fleet card (backend connection state)", age_s: card.last_contact_age_s,
    why: link === "STALE" && !wsOpen ? "Live feed to this screen is down; the card is the last one received." : card.last_error ?? "Backend connection state.",
    evidence: [["Endpoint", card.endpoint ?? "not reported"], ["Reconnect attempts", String(card.reconnect_attempts ?? "not reported")], ["Last heard", card.last_contact_age_s === null ? "never" : `${card.last_contact_age_s.toFixed(1)} s ago`]],
  };
  const feedCheck: Check = {
    id: "feed", label: "Telemetry from the aircraft", required: true,
    state: feedFailed ? "FAIL" : m.feed === "LIVE" ? "PASS" : m.feed === "STALE" ? "STALE" : "UNKNOWN",
    value: feedFailed ? "request failing" : m.feed === "NO DATA" && m.api_answering ? "NO AIRCRAFT DATA" : m.feed,
    source: "GET /drones/{id}/telemetry", age_s: null,
    why: feedFailed ? "The last request failed; readings are frozen."
      : m.feed === "LIVE" ? "Answers arriving with data from the aircraft."
      : m.api_answering ? "The backend answers, but nothing has been received from this aircraft."
      : "No recent answer.",
  };
  const linkLive = link === "CONNECTED" || link === "SIMULATION";
  const idState: CheckState = card.identity_status === "REJECTED" ? "FAIL" : !linkLive ? "UNKNOWN" : card.identity_status === "VERIFIED" ? "PASS" : card.identity_status === "NOT_PROBED" ? "ATTENTION" : "UNKNOWN";
  const identityCheck: Check = {
    id: "identity", label: "Airframe identity", required: true, state: idState,
    value: card.identity_status, source: "Backend identity probe (AUTOPILOT_VERSION / heartbeat)", age_s: null,
    why: !linkLive && card.identity_status !== "REJECTED" ? "A verified identity holds only for a live link." : card.identity_reason ?? (idState === "PASS" ? "Identity verified on this link." : idState === "ATTENTION" ? "Not probed on this link (bench opt-in)." : "Not verified."),
  };
  const configured = card.configured_system_id ?? detail?.system_id ?? null;
  const heard = card.observed_system_id ?? null;
  const sysidCheck: Check = {
    id: "sysid", label: "System ID", required: false,
    state: configured === null || heard === null ? "UNKNOWN" : configured === heard ? "PASS" : "FAIL",
    value: `configured ${configured ?? "?"} · heard ${heard ?? "not heard"}`,
    source: "Fleet configuration · HEARTBEAT", age_s: null,
    why: configured !== null && heard !== null && configured !== heard ? "The aircraft answering is not the configured one." : "Matching ids are not proof of unique hardware; hardware UID is.",
  };
  const linkDiag = health?.link ?? null;
  const streams = linkDiag ? `${linkDiag.active_streams ?? "?"} of ${linkDiag.expected_streams ?? "?"}` : "not loaded";
  const rejected = linkDiag && linkDiag.rejected_samples && typeof linkDiag.rejected_samples === "object" ? Object.entries(linkDiag.rejected_samples as Record<string, number>) : [];
  const streamsCheck: Check = {
    id: "streams", label: "Telemetry streams", state: linkDiag ? "INFO" : "UNKNOWN", value: streams,
    source: "GET /drones/{id}/health · link", age_s: null,
    why: rejected.length ? `Samples refused as implausible: ${rejected.map(([k, n]) => `${k} ${n}`).join(", ")}` : "Stream readers running on the backend link.",
    evidence: [["Uptime", linkDiag?.uptime_s != null ? `${linkDiag.uptime_s} s` : "not reported"], ["Supervisor running", linkDiag ? yes(Boolean(linkDiag.supervisor_running)) : "not reported"]],
  };
  const identity: Check[] = [linkCheck, feedCheck, identityCheck, sysidCheck, streamsCheck];

  // sensors ---------------------------------------------------------------------
  const RAW_NAME: Record<string, string> = { gyrometer_calibration_ok: "SENSOR_3D_GYRO", accelerometer_calibration_ok: "SENSOR_3D_ACCEL", magnetometer_calibration_ok: "SENSOR_3D_MAG" };
  const bitCheck = (id: string, label: string, key: string, required: boolean): Check => {
    const ok = healthBit(m, key);
    const rawBit = bitOf(RAW_NAME[key] ?? "");
    return {
      id, label, required,
      state: judge(m.health, ok),
      value: ok === null ? word(m.health, null) : rawBit && sensorBits.state === "LIVE" ? bitWords(rawBit) : ok ? "present & healthy" : "absent or unhealthy",
      source: "SYS_STATUS sensor bits (present AND healthy)", age_s: age(m.health),
      why: ok === false
        ? rawBit && sensorBits.state === "LIVE"
          ? `The autopilot reports it ${bitWords(rawBit)}.`
          : "The autopilot reports this sensor absent or unhealthy. Which of the two is not known without the raw bits."
        : "Presence and health only. Not calibration evidence.",
      evidence: [
        ["Backend field", `health.${key}`],
        ["Raw SYS_STATUS bits", rawBit ? `${bitWords(rawBit)}${sensorBits.state === "STALE" ? " (stale)" : ""}` : sensorBits.state === "UNAVAILABLE" ? "not sent by this backend" : "no data"],
        ["Calibration", "no calibration evidence from backend"],
      ],
    };
  };
  const unavailable = (id: string, label: string, source: string, why: string): Check => ({ id, label, state: "UNAVAILABLE", value: "not provided by backend", source, age_s: null, why });
  const compassBits: Check = {
    id: "compass-bits", label: "Magnetometer (enabled)", required: true,
    state: ref === "COMPASS" ? (m.health.state === "STALE" ? "STALE" : "PASS") : ref === "NO_COMPASS" ? "FAIL" : "UNKNOWN",
    value: ref === "COMPASS" ? "present, enabled & healthy" : ref === "NO_COMPASS" ? "absent, disabled or unhealthy" : "not reported",
    source: "SYS_STATUS 3D_MAG bits (present AND enabled AND healthy)", age_s: age(m.health),
    why: card.heading_reference_reason ?? "Heading reference as the backend derives it.",
  };
  const asp = m.airspeed_source;
  const sensors: Check[] = [
    bitCheck("gyro", "Gyroscope", "gyrometer_calibration_ok", true),
    bitCheck("accel", "Accelerometer", "accelerometer_calibration_ok", true),
    bitCheck("mag", "Magnetometer", "magnetometer_calibration_ok", false),
    compassBits,
    (() => {
      if (sensorBits.state === "UNAVAILABLE") return unavailable("baro", "Barometer", "SYS_STATUS (not sent by this backend)", "This backend does not pass on the raw sensor bits.");
      const b = bitOf("SENSOR_ABSOLUTE_PRESSURE");
      const ok = b === null ? null : b.present && b.enabled && b.healthy;
      return {
        id: "baro", label: "Barometer",
        state: judge(sensorBits, ok),
        value: b ? bitWords(b) : word(sensorBits, null),
        source: "SYS_STATUS ABSOLUTE_PRESSURE bits (present, enabled, healthy)", age_s: age(sensorBits),
        why: ok === false ? "The autopilot reports the barometer absent, disabled or unhealthy." : "Presence and health only. Not calibration evidence.",
        evidence: b ? [["Present", yes(b.present)], ["Enabled", yes(b.enabled)], ["Healthy", yes(b.healthy)]] : undefined,
      } satisfies Check;
    })(),
    {
      id: "gps-rx", label: "GPS receiver", state: m.fix_type.state === "LIVE" ? "INFO" : judge(m.fix_type, null),
      value: m.gps_fix.value ? `reporting · ${m.gps_fix.value}` : word(m.gps_fix, null), source: "GPS_RAW_INT", age_s: age(m.gps_fix),
      why: "A GPS_RAW_INT message proves the receiver reports; fix quality is under GPS & EKF.",
    },
    {
      id: "airspeed-sensor", label: "Airspeed sensor",
      state: asp === "SENSOR" ? judge(m.airspeed, true) : asp === "ESTIMATE" ? "INFO" : "UNKNOWN",
      value: asp === "SENSOR" ? "present, enabled & healthy" : asp === "ESTIMATE" ? "not in use (estimate)" : asp === "UNVERIFIED" ? "unhealthy or not yet reported" : "no data",
      source: "SYS_STATUS differential-pressure bits + VFR_HUD", age_s: age(m.airspeed), why: "Optional on a multicopter.",
    },
    {
      id: "batt-monitor", label: "Battery monitor", required: true,
      state: judge(m.battery_voltage, m.battery_voltage.value !== null ? true : null),
      value: m.battery_voltage.value !== null ? "reporting voltage" : word(m.battery_voltage, null),
      source: "SYS_STATUS battery bits + voltage", age_s: age(m.battery_voltage),
      why: m.battery_voltage.value === null ? "SYS_STATUS without a usable battery: monitor absent or not reported." : "Voltage reported by the autopilot.",
    },
  ];

  // GPS & EKF -------------------------------------------------------------------------
  const ft = m.fix_type.value;
  const gps: Check[] = [
    {
      id: "fix", label: "Fix type", required: true,
      state: judge(m.fix_type, ft === null ? null : ft >= 3) === "FAIL" && ft === 2 ? "ATTENTION" : judge(m.fix_type, ft === null ? null : ft >= 3),
      value: m.gps_fix.value ? `${m.gps_fix.value} (${ft})` : word(m.fix_type, null), source: "GPS_RAW_INT fix_type", age_s: age(m.fix_type),
      why: "3D fix or better is required for position flight.",
    },
    { id: "sats", label: "Satellites", state: m.satellites.value === null ? judge(m.satellites, null) : m.satellites.state === "STALE" ? "STALE" : "INFO", value: word(m.satellites, m.satellites.value?.toFixed(0) ?? null), source: "GPS_RAW_INT satellites_visible", age_s: age(m.satellites), why: "Count only; no threshold is applied here." },
    { id: "hdop", label: "HDOP", state: m.hdop_m.value === null ? judge(m.hdop_m, null) : m.hdop_m.state === "STALE" ? "STALE" : "INFO", value: word(m.hdop_m, m.hdop_m.value?.toFixed(2) ?? null), source: "GPS_RAW_INT eph / 100", age_s: age(m.hdop_m), why: "Dilution of precision: unitless, not metres." },
    { id: "vdop", label: "VDOP", state: m.vdop.value === null ? judge(m.vdop, null) : m.vdop.state === "STALE" ? "STALE" : "INFO", value: word(m.vdop, m.vdop.value?.toFixed(2) ?? null), source: "GPS_RAW_INT epv / 100", age_s: age(m.vdop), why: "Unitless." },
    unavailable("hacc", "Horizontal accuracy (m)", "GPS_RAW_INT h_acc (not decoded)", "The backend does not decode h_acc; HDOP is not converted to metres."),
    { id: "position", label: "Position available", state: judge(m.latitude, m.latitude.value !== null ? true : null), value: m.latitude.value !== null && m.longitude.value !== null ? `${m.latitude.value.toFixed(6)}, ${m.longitude.value.toFixed(6)}` : word(m.latitude, null), source: "GLOBAL_POSITION_INT", age_s: age(m.latitude), why: "A fused position is being reported." },
  ];
  const ekfBit = (id: string, label: string, key: string, flag: string): Check => {
    const ok = healthBit(m, key);
    return { id, label, required: true, state: judge(m.health, ok), value: ok === null ? word(m.health, null) : ok ? "flag set" : "flag clear", source: `EKF_STATUS_REPORT ${flag}`, age_s: age(m.health), why: ok === false ? "The EKF does not report this estimate as good." : "Flag only; variances are not exposed." };
  };
  const homeOk = healthBit(m, "home_position_ok");
  /** Flags and variances straight from EKF_STATUS_REPORT; the flags are never turned into variances. */
  function ekfRawChecks(): Check[] {
    const src = "EKF_STATUS_REPORT";
    if (ekfRaw.state === "UNAVAILABLE") {
      return [
        unavailable("ekf-att", "Attitude", `${src} (not sent by this backend)`, "This backend passes on only the two position flags."),
        unavailable("ekf-vel", "Velocity (horizontal / vertical)", `${src} (not sent by this backend)`, "Not passed on by this backend."),
        unavailable("ekf-vpos", "Vertical position", `${src} (not sent by this backend)`, "Not passed on by this backend."),
        unavailable("ekf-var", "Variances", `${src} (not sent by this backend)`, "Not passed on by this backend."),
      ];
    }
    const fl = (id: string, label: string, names: string[], why: string): Check => {
      const vals = names.map(flag);
      const ok = vals.some((v) => v === null) ? null : vals.every(Boolean);
      return {
        id, label, state: judge(ekfRaw, ok), source: `${src} ${names.join(" + ")}`, age_s: age(ekfRaw),
        value: ok === null ? word(ekfRaw, null) : names.length === 1 ? (ok ? "flag set" : "flag clear") : names.map((n, i) => `${SHORT_FLAG[n] ?? n.toLowerCase().replace(/_/g, " ")} ${vals[i] ? "set" : "clear"}`).join(" · "),
        why: ok === false ? "The EKF does not report this estimate as good." : why,
      };
    };
    const bad = (id: string, label: string, name: string, why: string): Check => {
      const v = flag(name);
      const st = judge(ekfRaw, v === null ? null : !v);
      return { id, label, state: st === "FAIL" ? "ATTENTION" : st, source: `${src} ${name}`, age_s: age(ekfRaw), value: v === null ? word(ekfRaw, null) : v ? "yes" : "no", why };
    };
    const e = ekfRaw.value;
    const vars: [string, number | null | undefined][] = e
      ? [["velocity", e.velocity_variance], ["horizontal position", e.pos_horiz_variance], ["vertical position", e.pos_vert_variance], ["compass", e.compass_variance], ["terrain", e.terrain_alt_variance]]
      : [];
    const shown = vars.filter((x): x is [string, number] => typeof x[1] === "number");
    const high = shown.filter(([, v]) => v >= EKF_VARIANCE_LIMIT);
    return [
      fl("ekf-att", "Attitude", ["ATTITUDE"], "The EKF reports its attitude estimate as good."),
      fl("ekf-vel", "Velocity (horizontal / vertical)", ["VELOCITY_HORIZ", "VELOCITY_VERT"], "The EKF reports both velocity estimates as good."),
      fl("ekf-vpos", "Vertical position", ["POS_VERT_ABS"], "The EKF reports its height estimate as good."),
      bad("ekf-init", "EKF uninitialised", "UNINITIALIZED", "Set while the EKF has not started."),
      bad("ekf-glitch", "GPS glitching", "GPS_GLITCHING", "Set when the EKF is rejecting GPS data."),
      bad("ekf-const", "Constant-position mode", "CONST_POS_MODE", "Set when the EKF has no position source and holds a fixed position (normal on the ground before a GPS fix)."),
      {
        id: "ekf-var", label: "Variances (test ratios)",
        state: ekfRaw.state === "NO DATA" || !e ? "UNKNOWN" : ekfRaw.state === "STALE" ? "STALE" : high.length ? "ATTENTION" : "INFO",
        value: shown.length ? shown.map(([k, v]) => `${k} ${v.toFixed(2)}`).join(" · ") : word(ekfRaw, "none reported"),
        source: `${src} variances (as reported)`, age_s: age(ekfRaw),
        why: high.length
          ? `At or above ${EKF_VARIANCE_LIMIT} (ArduPilot's default EKF failsafe threshold): ${high.map(([k]) => k).join(", ")}.`
          : "ArduPilot's own test ratios, unitless (not metres). Lower is better; shown as reported.",
        evidence: e ? [["Raw flags", `0x${e.flags.toString(16).padStart(4, "0")}`]] : undefined,
      },
    ];
  }
  const ekf: Check[] = [
    ekfBit("ekf-rel", "Horizontal position (relative)", "local_position_ok", "POS_HORIZ_REL"),
    ekfBit("ekf-abs", "Horizontal position (absolute)", "global_position_ok", "POS_HORIZ_ABS"),
    ...ekfRawChecks(),
    { id: "home", label: "Home position", required: true, state: judge(m.health, homeOk), value: homeOk === null ? word(m.health, null) : homeOk ? (m.home.value ? `set · ${m.home.value.latitude.toFixed(6)}, ${m.home.value.longitude.toFixed(6)}` : "set") : "not set", source: "HOME_POSITION", age_s: age(m.health), why: "Return and geofence need a home." },
  ];

  // compass ---------------------------------------------------------------------------------
  const compassParams = ["COMPASS_USE", "COMPASS_ENABLE", "COMPASS_DEV_ID", "COMPASS_OFS_X", "COMPASS_OFS_Y", "COMPASS_OFS_Z"]
    .map((p) => configItem(config, p)).filter((x): x is AutopilotConfigItem => x !== null).map((it) => configCheck(config, it));
  const compassPrearm = prearm.filter((p) => p.subsystem === "COMPASS");
  const compass: Check[] = [
    { ...compassBits, id: "compass-sys" },
    {
      id: "heading-src", label: "Heading source", state: ref === "COMPASS" ? "INFO" : ref === "NO_COMPASS" ? "ATTENTION" : "UNKNOWN",
      value: ref === "COMPASS" ? "magnetic (compass in use)" : ref === "NO_COMPASS" ? "gyro / EKF estimate" : "unverified",
      source: "Fleet card heading_reference", age_s: age(m.heading), why: m.heading.value !== null ? `Heading ${m.heading.value.toFixed(0)}° from GLOBAL_POSITION_INT hdg.` : "No heading received.",
    },
    { id: "compass-cal", label: "Calibration", state: "UNKNOWN", value: "no calibration evidence", source: "MAG_CAL_REPORT (not decoded)", age_s: null, why: "A healthy sensor or non-zero offsets do not prove calibration is complete." },
    ...compassParams,
    {
      id: "compass-prearm", label: "PreArm compass messages", state: compassPrearm.some((p) => p.when === "CURRENT") ? "FAIL" : compassPrearm.length ? "INFO" : "INFO",
      value: compassPrearm.length ? `${compassPrearm.filter((p) => p.when === "CURRENT").length} current · ${compassPrearm.length} received` : "none received",
      source: "STATUSTEXT", age_s: null, why: compassPrearm[0]?.text ?? "No compass PreArm text received. Not a pass.",
    },
  ];

  // battery ---------------------------------------------------------------------------------
  const pk = m.pack.value;
  const battAlerts = alerts.filter((a) => /batt/i.test(`${a.code} ${a.category}`));
  const charge = pk?.charge_state ?? null;
  const battery: Check[] = [
    sensors.find((c) => c.id === "batt-monitor") as Check,
    { id: "volt", label: "Voltage", state: m.battery_voltage.value === null ? judge(m.battery_voltage, null) : m.battery_voltage.state === "STALE" ? "STALE" : "INFO", value: word(m.battery_voltage, m.battery_voltage.value !== null ? `${m.battery_voltage.value.toFixed(2)} V` : null), source: "SYS_STATUS voltage_battery", age_s: age(m.battery_voltage), why: "Thresholds are the autopilot's (BATT_LOW_VOLT / BATT_CRT_VOLT)." },
    { id: "curr", label: "Current", state: m.battery_current.value === null ? judge(m.battery_current, null) : m.battery_current.state === "STALE" ? "STALE" : "INFO", value: word(m.battery_current, m.battery_current.value !== null ? `${m.battery_current.value.toFixed(1)} A` : null), source: "SYS_STATUS current_battery", age_s: age(m.battery_current), why: "-1 from the autopilot is shown as no data." },
    { id: "pct", label: "Remaining", state: m.battery_percent.value === null ? (m.battery_voltage.value !== null ? "ATTENTION" : judge(m.battery_percent, null)) : m.battery_percent.state === "STALE" ? "STALE" : "INFO", value: m.battery_percent.value !== null ? `${m.battery_percent.value.toFixed(0)} %` : m.battery_voltage.value !== null ? "not reported by autopilot" : word(m.battery_percent, null), source: "SYS_STATUS battery_remaining", age_s: age(m.battery_percent), why: "Not reported usually means no capacity is configured (BATT_CAPACITY)." },
    {
      id: "pack", label: "BATTERY_STATUS pack", state: m.pack.state === "UNAVAILABLE" ? "UNAVAILABLE" : pk === null ? "UNKNOWN" : m.pack.state === "STALE" ? "STALE" : "INFO",
      value: pk ? `pack ${pk.battery_id ?? "?"} · ${pk.pack_voltage_v !== null ? `${pk.pack_voltage_v.toFixed(2)} V` : "voltage not reported"}${m.pack_count && m.pack_count > 1 ? ` · ${m.pack_count} packs` : ""}` : word(m.pack, null),
      source: "BATTERY_STATUS", age_s: age(m.pack), why: pk ? "Per-pack detail; the safety checks use SYS_STATUS." : "No BATTERY_STATUS received.",
      evidence: pk ? [
        ["Cells", pk.cell_voltages_v ? pk.cell_voltages_v.map((c) => c.toFixed(3)).join(" / ") + " V" : "not reported (pack total only)"],
        ["Consumed", pk.consumed_mah !== null ? `${pk.consumed_mah.toFixed(0)} mAh` : "not reported"],
        ["Energy", pk.consumed_wh !== null ? `${pk.consumed_wh.toFixed(1)} Wh` : "not reported"],
        ["Temperature", pk.temperature_c !== null ? `${pk.temperature_c.toFixed(1)} °C` : "not reported"],
        ["Time remaining", pk.time_remaining_s !== null ? `${pk.time_remaining_s.toFixed(0)} s (autopilot)` : "not reported"],
        ["Type / function", `${pk.battery_type ?? "not reported"} / ${pk.function ?? "not reported"}`],
        ["Faults", pk.faults.length ? pk.faults.join(", ") : "none flagged"],
      ] : undefined,
    },
    {
      id: "charge", label: "Autopilot battery state", required: true,
      state: charge === null ? (pk ? "UNKNOWN" : m.pack.state === "UNAVAILABLE" ? "UNAVAILABLE" : "UNKNOWN") : m.pack.state === "STALE" ? "STALE" : charge === "OK" ? "PASS" : charge === "LOW" ? "ATTENTION" : charge === "CHARGING" ? "ATTENTION" : "FAIL",
      value: charge ?? "not reported", source: "BATTERY_STATUS charge_state", age_s: age(m.pack),
      why: pk?.faults.length ? `Faults: ${pk.faults.join(", ")}` : "The autopilot's own judgement against its thresholds.",
    },
    {
      id: "batt-alerts", label: "Backend battery alerts", state: battAlerts.some((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY") ? "FAIL" : battAlerts.length ? "ATTENTION" : health ? "PASS" : "UNKNOWN",
      value: battAlerts.length ? battAlerts.map((a) => a.code).join(", ") : health ? "none active" : "not loaded",
      source: "Safety engine (active alerts)", age_s: null, why: battAlerts[0]?.message ?? "No battery alert raised.",
    },
    ...(config ? config.items.filter((i) => i.group === "Battery").map((it) => configCheck(config, it)) : []),
  ];

  // failsafes & geofence ---------------------------------------------------------------------
  const failsafeTexts = (detail?.status_texts ?? []).filter((s) => classify(s.text ?? "", (s.severity ?? "").toUpperCase()).kind === "FAILSAFE");
  const geofence = typeof detail?.geofence?.status === "string" ? (detail.geofence.status as string) : "UNKNOWN";
  const margin = typeof detail?.geofence?.margin_m === "number" ? (detail.geofence.margin_m as number) : null;
  const failsafe: Check[] = [
    {
      id: "fence-now", label: "Geofence (operational)", state: geofence === "INSIDE" ? "INFO" : geofence === "NEAR_BOUNDARY" ? "ATTENTION" : geofence === "BREACHED" ? "FAIL" : "UNKNOWN",
      value: `${geofence}${margin !== null ? ` · ${margin.toFixed(1)} m margin` : ""}`, source: "Backend geofence service (mission fence vs position)", age_s: null,
      why: geofence === "UNKNOWN" ? "No mission fence or no position." : "GCS-side check, separate from the autopilot fence.",
    },
    {
      id: "fs-events", label: "Failsafe messages (operational)", state: failsafeTexts.length ? "ATTENTION" : detail ? "INFO" : "UNKNOWN",
      value: failsafeTexts.length ? `${failsafeTexts.length} received` : detail ? "none received" : "no data",
      source: "STATUSTEXT", age_s: null, why: failsafeTexts.length ? (failsafeTexts[failsafeTexts.length - 1]?.text ?? "") : "No failsafe text received; not proof that none is active.",
    },
    ...(config ? config.items.filter((i) => ["GCS link loss", "RC link loss", "Geofence", "Return (RTL)", "EKF / navigation"].includes(i.group) || /^BATT_FS_/.test(i.param)).map((it) => configCheck(config, it)) : []),
    unavailable("gps-fs", "GPS failsafe", "no separate parameter read", "ArduCopter handles GPS loss through the EKF failsafe (FS_EKF_*); no separate GPS failsafe setting is read."),
  ];
  if (!config) failsafe.push({ id: "config-none", label: "Autopilot failsafe parameters", state: "UNKNOWN", value: "not read", source: "PARAM_VALUE", age_s: null, why: "Parameters have not been read on this link. Re-read from the Fleet page (sends PARAM_REQUEST_READ)." });

  // required checks -------------------------------------------------------------------------
  const armable = healthBit(m, "armable");
  const prearmBit: Check = {
    id: "prearm-bit", label: "Autopilot pre-arm checks", required: true, state: judge(m.health, armable),
    value: armable === null ? word(m.health, null) : armable ? "passing (SYS_STATUS bit)" : "failing (SYS_STATUS bit)",
    source: "SYS_STATUS PREARM_CHECK bit", age_s: age(m.health), why: "The autopilot's own summary of its arming checks.",
  };
  const prearmNow: Check = {
    id: "prearm-texts", label: "PreArm messages (last 90 s)", required: true,
    state: currentPrearm.length ? "FAIL" : (link === "CONNECTED" || link === "SIMULATION") && m.feed !== "NO DATA" ? (m.feed === "LIVE" ? "PASS" : "STALE") : "UNKNOWN",
    value: currentPrearm.length ? `${currentPrearm.length} reported` : "none in the last 90 s",
    source: "STATUSTEXT (backend keeps 90 s)", age_s: null,
    why: currentPrearm.length ? (currentPrearm[0]?.text ?? "") : "Only meaningful with a live link; together with the pre-arm bit, not alone.",
  };
  const configCheckAll: Check = {
    id: "config", label: "Safety parameters", required: true,
    state: !config ? "UNKNOWN" : config.blocking.length ? "FAIL" : "PASS",
    value: !config ? "not read" : config.blocking.length ? `${config.blocking.length} blocking: ${config.blocking.join(", ")}` : "read · nothing blocking (not validated)",
    source: "PARAM_VALUE (read-only)", age_s: null, why: config ? `Read ${config.read_at}. Configured is not demonstrated.` : "Not read on this link.",
  };
  const pick = (list: Check[], id: string): Check => list.find((c) => c.id === id) as Check;
  const required: Check[] = [
    linkCheck, feedCheck, identityCheck, prearmBit, prearmNow,
    pick(sensors, "gyro"), pick(sensors, "accel"), compassBits, pick(gps, "fix"), pick(ekf, "ekf-abs"), pick(ekf, "home"),
    pick(sensors, "batt-monitor"), pick(battery, "batt-alerts"), configCheckAll,
  ].map((c) => ({ ...c, required: true }));

  const counts = { PASS: 0, FAIL: 0, ATTENTION: 0, STALE: 0, UNKNOWN: 0, UNAVAILABLE: 0, INFO: 0 } as Record<CheckState, number>;
  for (const c of required) counts[c.state] += 1;
  const { readiness, why } = verdict(required);
  return {
    model: m, source: sourceOf(card), link, readiness, readinessWhy: why, counts, required,
    identity, sensors, gps, ekf, compass, battery, failsafe, prearm, config, alerts, feedFailed,
    vehicleType: detail?.identity?.vehicle_type ? detail.identity.vehicle_type.replace(/^MAV_TYPE_/, "") : null,
    logTexts: messageLog(detail, card.drone_id),
  };
}

/**
 * READY only when every required check is PASS. Otherwise the most serious
 * kind of gap decides the word; INFO never counts towards READY.
 */
export function verdict(required: Check[]): { readiness: Readiness; why: string } {
  const by = (s: CheckState) => required.filter((c) => c.state === s);
  const names = (cs: Check[]) => cs.map((c) => c.label).join(", ");
  if (by("FAIL").length) return { readiness: "NOT READY", why: `Failed: ${names(by("FAIL"))}` };
  if (by("STALE").length) return { readiness: "STALE", why: `Evidence too old: ${names(by("STALE"))}` };
  if (by("ATTENTION").length) return { readiness: "CHECK REQUIRED", why: `Needs attention: ${names(by("ATTENTION"))}` };
  const missing = required.filter((c) => c.state !== "PASS");
  if (missing.length) return { readiness: "UNKNOWN", why: `Not verified: ${names(missing)}` };
  return { readiness: "READY", why: "Every required check is verified with live evidence." };
}

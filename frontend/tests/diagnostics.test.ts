import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { AutopilotConfig, DroneCard, DroneDetail, DroneHealth, TimedField } from "../src/api/types.ts";
import { diagnostics, prearmMessages, prearmSubsystem, verdict, type Check } from "../src/lib/diagnostics.ts";

const card = (o: Partial<DroneCard> = {}): DroneCard =>
  ({ drone_id: "D1", role: "SCOUT", connection_state: "CONNECTED", identity_status: "VERIFIED", identity_verified: true,
     observed_system_id: 1, configured_system_id: 1, last_contact_age_s: 0.3, latitude: 11, longitude: 77,
     prearm_failures: [], command_scope: null, heading_reference: "COMPASS", ...o }) as DroneCard;
const tf = (value: unknown, status: "FRESH" | "STALE" | "NO_DATA" = "FRESH", age = 0.3): TimedField =>
  ({ value: status === "NO_DATA" ? null : value, timestamp: "2026-12-22T12:00:00Z", age_s: age, status }) as TimedField;
const allOk = { gyrometer_calibration_ok: true, accelerometer_calibration_ok: true, magnetometer_calibration_ok: true,
  local_position_ok: true, global_position_ok: true, home_position_ok: true, armable: true };
const config: AutopilotConfig = { read_at: "2026-12-22T12:00:00Z", blocking: [], counts: {}, note: "",
  items: [{ group: "GCS link loss", param: "FS_GCS_ENABLE", value: 2, read: true, required: true, status: "NOT_VALIDATED", meaning: "Continue mission" }] };
const detail = (o: { id?: string; t?: Record<string, TimedField>; texts?: DroneDetail["status_texts"]; config?: AutopilotConfig | null } = {}): DroneDetail =>
  ({ drone_id: o.id ?? "D1", identity: { system_id: 1, vehicle_type: "MAV_TYPE_QUADROTOR" }, geofence: { status: "UNKNOWN" },
     status_texts: o.texts ?? [], autopilot_config: o.config === undefined ? config : o.config,
     telemetry: {
       health: tf(allOk), gps: tf({ fix_type: 3, fix_type_name: "3D_FIX", satellites: 12, horizontal_accuracy_m: 0.9, vertical_accuracy_m: 1.4 }),
       battery: tf({ voltage_v: 15.6, current_a: 3.1, remaining_percent: null }),
       position: tf({ latitude: 11, longitude: 77, relative_altitude_m: 0 }), home: tf({ latitude: 11, longitude: 77 }),
       ...(o.t ?? {}),
     } }) as unknown as DroneDetail;
const health = (id = "D1") => ({ drone_id: id, link: { active_streams: 15, expected_streams: 15 }, active_alerts: [] }) as unknown as DroneHealth;
const run = (c = card(), d: DroneDetail | null = detail(), h: DroneHealth | null = health(), feedMs: number | null = 100) =>
  diagnostics(c, d, h, [], feedMs, true, false);
const byId = (list: Check[], id: string) => list.find((c) => c.id === id) as Check;

test("READY only when every required check is a live PASS", () => {
  const d = run();
  assert.equal(d.readiness, "READY", d.readinessWhy);
  assert.ok(d.required.every((c) => c.state === "PASS"));
  // Parameters never read: not a pass, so not READY.
  assert.equal(run(card(), detail({ config: null })).readiness, "UNKNOWN");
});

test("unknown checks never become PASS; missing health is UNKNOWN", () => {
  const d = run(card(), detail({ t: { health: tf(null, "NO_DATA") } }));
  for (const id of ["prearm-bit", "gyro", "accel", "ekf-abs", "home"]) {
    assert.equal(byId(d.required, id).state, "UNKNOWN", id);
  }
  assert.notEqual(d.readiness, "READY");
  const none = run(card(), null, null, null);
  // link, identity and compass come from the fleet card (backend-computed, fresh-gated); nothing else may pass.
  assert.deepEqual(none.required.filter((c) => c.state === "PASS").map((c) => c.id).sort(), ["compass-bits", "identity", "link"]);
  assert.equal(byId(none.required, "prearm-texts").state, "UNKNOWN");
  assert.equal(verdict([{ id: "x", label: "x", state: "INFO", value: "", source: "", age_s: null, why: "" }]).readiness, "UNKNOWN", "INFO is not PASS");
});

test("stale evidence stays STALE, never PASS", () => {
  const d = run(card(), detail({ t: { health: tf(allOk, "STALE", 14) } }));
  assert.equal(byId(d.required, "gyro").state, "STALE");
  assert.equal(d.readiness, "STALE");
  assert.equal(run(card(), detail(), health(), 99_000).readiness, "STALE", "old answers turn every reading stale");
});

test("missing values are never zero", () => {
  const d = run(card(), detail({ t: { battery: tf({ voltage_v: 15.6, current_a: null, remaining_percent: null }), gps: tf(null, "NO_DATA") } }));
  assert.equal(byId(d.battery, "pct").value, "not reported by autopilot");
  assert.equal(byId(d.battery, "curr").value, "no data");
  assert.equal(byId(d.gps, "sats").value, "no data");
  for (const c of [...d.battery, ...d.gps]) assert.doesNotMatch(c.value, /^0(\.0+)?( |$)/, c.id);
});

test("SYS_STATUS bits are never called calibration; calibration is UNKNOWN", () => {
  const d = run();
  assert.doesNotMatch(byId(d.sensors, "gyro").value, /calibrat/i);
  assert.equal(byId(d.compass, "compass-cal").state, "UNKNOWN");
  assert.equal(byId(d.sensors, "baro").state, "UNAVAILABLE");
  assert.equal(byId(d.ekf, "ekf-att").state, "UNAVAILABLE");
  assert.equal(byId(d.gps, "hacc").state, "UNAVAILABLE", "HDOP is never turned into metres");
});

test("configured is not validated: NOT_VALIDATED parameters are INFO, blocking ones FAIL", () => {
  const d = run();
  assert.equal(byId(d.failsafe, "param-FS_GCS_ENABLE").state, "INFO");
  const blocked = run(card(), detail({ config: { ...config, blocking: ["FS_GCS_ENABLE"] } }));
  assert.equal(byId(blocked.failsafe, "param-FS_GCS_ENABLE").state, "FAIL");
  assert.equal(blocked.readiness, "NOT READY");
});

test("PreArm messages: exact text, current vs history, subsystem", () => {
  const texts = [
    { text: "PreArm: Compass not healthy", severity: "CRITICAL", at: "2026-12-22T11:00:00Z" },
    { text: "PreArm: GPS 1: Bad fix", severity: "CRITICAL", at: "2026-12-22T12:00:00Z" },
    { text: "EKF3 IMU0 is using GPS", severity: "INFO", at: "2026-12-22T12:00:01Z" },
  ];
  const c = card({ prearm_failures: ["PreArm: GPS 1: Bad fix"] });
  const msgs = prearmMessages(c, detail({ texts }));
  assert.equal(msgs.length, 2, "only PreArm texts");
  const gps = msgs.find((m) => m.text === "PreArm: GPS 1: Bad fix");
  assert.equal(gps?.when, "CURRENT");
  assert.equal(gps?.subsystem, "GPS");
  assert.equal(msgs.find((m) => m.subsystem === "COMPASS")?.when, "HISTORY");
  const d = run(c, detail({ texts }));
  assert.equal(byId(d.required, "prearm-texts").state, "FAIL");
  assert.equal(d.readiness, "NOT READY");
  assert.equal(prearmSubsystem("PreArm: Something unheard of"), "OTHER");
});

test("an empty PreArm list is not a pass without a live link", () => {
  const d = run(card({ connection_state: "DISCONNECTED" }), detail());
  assert.notEqual(byId(d.required, "prearm-texts").state, "PASS");
});

test("one aircraft's diagnostics never leak into another's", () => {
  const texts = [{ text: "PreArm: Compass not healthy", severity: "CRITICAL", at: "2026-12-22T11:00:00Z" }];
  const d = run(card({ drone_id: "D2" }), detail({ id: "D1", texts }), health("D1"));
  assert.equal(d.prearm.length, 0);
  assert.equal(d.config, null);
  assert.equal(byId(d.required, "gyro").state, "UNKNOWN");
  assert.equal(byId(d.identity, "streams").state, "UNKNOWN", "health for D1 ignored on D2");
});

test("the workspace sends nothing to the aircraft", () => {
  const src = readFileSync(new URL("../src/workspaces/VehicleSetup.tsx", import.meta.url), "utf8")
    + readFileSync(new URL("../src/lib/diagnostics.ts", import.meta.url), "utf8");
  assert.doesNotMatch(src, /refreshAutopilotConfig|api\.(arm|disarm|takeoff|land|rtl|hold|goto|command)\b|method:\s*"POST"/);
});

test("a verified identity is not a pass once the link is gone", () => {
  const d = run(card({ connection_state: "DISCONNECTED", identity_status: "VERIFIED" }));
  assert.equal(byId(d.required, "identity").state, "UNKNOWN");
  assert.equal(byId(d.required, "link").state, "FAIL");
});

const bits = (o: Record<string, [boolean, boolean, boolean]>) => ({
  present_mask: 0, enabled_mask: 0, health_mask: 0,
  sensors: Object.entries(o).map(([name, [present, enabled, healthy]], i) => ({ name, bit: 1 << i, present, enabled, healthy })),
});
const ekfRaw = (flags: Record<string, boolean>, v: Partial<Record<string, number | null>> = {}) => ({
  flags: 0x1f, flag_states: { ATTITUDE: true, VELOCITY_HORIZ: true, VELOCITY_VERT: true, POS_HORIZ_REL: true, POS_HORIZ_ABS: true,
    POS_VERT_ABS: true, CONST_POS_MODE: false, UNINITIALIZED: false, GPS_GLITCHING: false, ...flags },
  velocity_variance: 0.1, pos_horiz_variance: 0.2, pos_vert_variance: 0.1, compass_variance: 0.3, terrain_alt_variance: 0, ...v,
});

test("raw SYS_STATUS bits give the barometer its real state", () => {
  const ok = run(card(), detail({ t: { sensors: tf(bits({ SENSOR_ABSOLUTE_PRESSURE: [true, true, true], SENSOR_3D_GYRO: [true, true, true] })) } }));
  assert.equal(byId(ok.sensors, "baro").state, "PASS");
  assert.equal(byId(ok.sensors, "baro").value, "present, enabled & healthy");
  const gyroEv = Object.fromEntries(byId(ok.sensors, "gyro").evidence ?? []);
  assert.equal(gyroEv["Raw SYS_STATUS bits"], "present, enabled & healthy");
  const off = run(card(), detail({ t: { sensors: tf(bits({ SENSOR_ABSOLUTE_PRESSURE: [true, false, true] })) } }));
  assert.equal(byId(off.sensors, "baro").state, "FAIL");
  assert.equal(byId(off.sensors, "baro").value, "present, disabled");
  const absent = run(card(), detail({ t: { sensors: tf(bits({ SENSOR_3D_GYRO: [true, true, true] })) } }));
  assert.equal(byId(absent.sensors, "baro").state, "UNKNOWN", "a bit not listed is not a pass");
  const stale = run(card(), detail({ t: { sensors: tf(bits({ SENSOR_ABSOLUTE_PRESSURE: [true, true, true] }), "STALE", 9) } }));
  assert.equal(byId(stale.sensors, "baro").state, "STALE");
  const noData = run(card(), detail({ t: { sensors: tf(null, "NO_DATA") } }));
  assert.equal(byId(noData.sensors, "baro").state, "UNKNOWN");
});

test("raw EKF flags are judged only when live; variances are never a pass", () => {
  const good = run(card(), detail({ t: { ekf: tf(ekfRaw({})) } }));
  for (const id of ["ekf-att", "ekf-vel", "ekf-vpos", "ekf-init", "ekf-glitch"]) assert.equal(byId(good.ekf, id).state, "PASS", id);
  assert.equal(byId(good.ekf, "ekf-var").state, "INFO", "variances are information, never PASS");
  assert.match(byId(good.ekf, "ekf-var").value, /compass 0\.30/);
  const badAtt = run(card(), detail({ t: { ekf: tf(ekfRaw({ ATTITUDE: false, GPS_GLITCHING: true }, { compass_variance: 0.95 })) } }));
  assert.equal(byId(badAtt.ekf, "ekf-att").state, "FAIL");
  assert.equal(byId(badAtt.ekf, "ekf-glitch").state, "ATTENTION");
  assert.equal(byId(badAtt.ekf, "ekf-var").state, "ATTENTION");
  const missingVar = run(card(), detail({ t: { ekf: tf(ekfRaw({}, { velocity_variance: null })) } }));
  assert.doesNotMatch(byId(missingVar.ekf, "ekf-var").value, /velocity/, "a missing variance is not shown as 0");
  const stale = run(card(), detail({ t: { ekf: tf(ekfRaw({}), "STALE", 12) } }));
  assert.equal(byId(stale.ekf, "ekf-att").state, "STALE");
  // A backend without the raw fields: still UNAVAILABLE, never assumed.
  assert.equal(byId(run().ekf, "ekf-att").state, "UNAVAILABLE");
  assert.equal(byId(run().sensors, "baro").state, "UNAVAILABLE");
});

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { DroneCard, DroneDetail, TimedField } from "../src/api/types.ts";
import {
  AIRSPEED_LABEL, FEED_STALE_MS, airspeedSourceOf, annunciators, classify, hudWarnings, compassRotation, horizonTransform, hudModel, linkState, show, sourceOf, vehicleMessages,
} from "../src/lib/hud.ts";

const card = (o: Partial<DroneCard> = {}): DroneCard =>
  ({ drone_id: "D1", role: "SCOUT", connection_state: "CONNECTED", observed_system_id: 1, last_contact_age_s: 0.3,
     latitude: 11.0, longitude: 77.0, prearm_failures: [], command_scope: null, ...o }) as DroneCard;

const tf = (value: unknown, status: "FRESH" | "STALE" | "NO_DATA" = "FRESH", age = 0.2): TimedField =>
  ({ value: status === "NO_DATA" ? null : value, timestamp: "2026-12-22T12:00:00Z", age_s: age, status }) as TimedField;

/** Shaped like GET /drones/{id}/telemetry (app/drone/state.py snapshot). */
const detail = (o: Partial<DroneDetail> & { t?: Record<string, TimedField> } = {}): DroneDetail =>
  ({
    drone_id: "D1", identity: { system_id: 1 }, status_texts: [],
    telemetry: {
      attitude: tf({ roll_deg: 12.5, pitch_deg: -4.0, yaw_deg: 91 }),
      heading: tf(91.2),
      position: tf({ latitude: 11.0001, longitude: 77.0002, relative_altitude_m: 30.4, absolute_altitude_m: 430.1 }),
      velocity: tf({ ground_speed_mps: 5.2, vertical_speed_mps: 1.4 }),
      battery: tf({ remaining_percent: null, voltage_v: 15.8, current_a: 12.3 }),
      gps: tf({ fix_type_name: "3D_FIX", satellites: 14, horizontal_accuracy_m: 0.9 }),
      flight_mode: tf("AUTO"), armed: tf(true), in_air: tf(true),
      ...(o.t ?? {}),
    },
    ...o,
  }) as DroneDetail;

test("1: renders what the telemetry endpoint actually sent", () => {
  const m = hudModel(card(), detail(), 100, true);
  assert.equal(m.roll.value, 12.5);
  assert.equal(m.pitch.value, -4);
  assert.equal(m.heading.value, 91.2);
  assert.equal(m.altitude_rel.value, 30.4);
  assert.equal(m.vertical_speed.value, 1.4);
  assert.equal(m.ground_speed.value, 5.2);
  assert.equal(m.battery_voltage.value, 15.8);
  assert.equal(m.battery_current.value, 12.3);
  assert.equal(m.gps_fix.value, "3D_FIX");
  assert.equal(m.satellites.value, 14);
  assert.equal(m.flight_mode.value, "AUTO");
  assert.equal(m.armed.value, true);
  assert.equal(m.system_id, 1);
  assert.equal(m.feed, "LIVE");
});

test("2: the horizon moves opposite to the aircraft", () => {
  assert.deepEqual(horizonTransform(0, 0), { rotate: -0, translateY: 0 });
  assert.equal(horizonTransform(20, 0)?.rotate, -20, "roll right turns the horizon counter-clockwise");
  assert.equal(horizonTransform(-15, 0)?.rotate, 15);
  assert.ok((horizonTransform(0, 10)?.translateY ?? 0) > 0, "nose up moves the horizon down (SVG y grows down)");
  assert.ok((horizonTransform(0, -10)?.translateY ?? 0) < 0);
  assert.equal(horizonTransform(null, 0), null);
  assert.equal(horizonTransform(0, Number.NaN), null);
  assert.equal(horizonTransform(0, 120), null, "out of range is not drawn");
});

test("3: the compass card turns so the heading is under the lubber line", () => {
  assert.equal(compassRotation(0), -0);
  assert.equal(compassRotation(90), -90);
  assert.equal(compassRotation(450), -90);
  assert.equal(compassRotation(-90), -270);
  assert.equal(compassRotation(null), null);
});

test("4: missing telemetry is UNAVAILABLE or NO DATA, never zero", () => {
  const m = hudModel(card(), detail(), 100, true);
  assert.equal(m.airspeed.state, "UNAVAILABLE", "a backend without the airspeed field");
  assert.equal(show(m.airspeed), "UNAVAILABLE");
  assert.equal(m.airspeed.value, null, "ground speed is never substituted");
  assert.equal(m.airspeed_source, null);
  assert.equal(m.battery_percent.state, "NO DATA", "remaining percent not reported");
  assert.equal(show(m.battery_percent), "NO DATA");
  const none = hudModel(card(), detail({ t: { attitude: tf(null, "NO_DATA") } }), 100, true);
  assert.equal(none.roll.value, null);
  assert.equal(none.roll.state, "NO DATA");
  const nothing = hudModel(card(), null, null, true);
  assert.equal(nothing.roll.state, "NO DATA");
  assert.equal(nothing.feed, "NO DATA");
});

test("5: stale telemetry is STALE, and an old feed is never shown live", () => {
  const m = hudModel(card(), detail({ t: { attitude: tf({ roll_deg: 3, pitch_deg: 1 }, "STALE", 5) } }), 100, true);
  assert.equal(m.roll.state, "STALE");
  const old = hudModel(card(), detail(), FEED_STALE_MS + 1, true);
  assert.equal(old.feed, "STALE");
  assert.equal(old.roll.state, "STALE", "fresh by the backend, but the answer itself is old");
  const failed = hudModel(card(), detail(), Number.POSITIVE_INFINITY, true);
  assert.equal(failed.ground_speed.state, "STALE");
});

test("6 + 7: SITL is shown as SITL; nothing is ever shown as a real vehicle", () => {
  assert.equal(sourceOf(card({ command_scope: "SITL" })), "ARDUPILOT SITL");
  assert.equal(sourceOf(card({ command_scope: null })), "UNKNOWN");
  assert.equal(sourceOf(card({ drone_id: "SYN-S1" })), "UNKNOWN", "a synthetic name is not evidence either way");
  assert.equal(sourceOf(card({ identity_verified: true, identity_status: "VERIFIED" })), "UNKNOWN");
  for (const c of [card(), card({ command_scope: "SITL" }), card({ drone_id: "SYN-D1" })]) {
    assert.notEqual(sourceOf(c), "REAL VEHICLE");
  }
  assert.equal(linkState(card({ command_scope: "SITL" }), true), "SIMULATION");
});

test("8: another aircraft's answer is never used", () => {
  const m = hudModel(card({ drone_id: "D2" }), detail(), 100, true); // detail is D1's
  assert.equal(m.roll.value, null);
  assert.equal(m.feed, "NO DATA");
  assert.deepEqual(vehicleMessages(detail({ status_texts: [{ text: "PreArm: GPS", severity: "CRITICAL", at: "x" }] }), "D2"), []);
});

test("9: a disconnect shows on the link and on every reading", () => {
  const lost = card({ connection_state: "DISCONNECTED", last_contact_age_s: 14 });
  assert.equal(linkState(lost, true), "DISCONNECTED");
  assert.equal(linkState(card({ connection_state: "DEGRADED" }), true), "STALE");
  assert.equal(linkState(card(), false), "STALE", "no WebSocket: nothing is current");
  const t = { attitude: tf({ roll_deg: 1, pitch_deg: 1 }, "STALE", 9), heading: tf(10, "NO_DATA", 20) };
  const m = hudModel(lost, detail({ t }), 100, true);
  assert.equal(m.link, "DISCONNECTED");
  assert.equal(m.roll.state, "STALE");
  assert.equal(m.heading.state, "NO DATA");
});

test("vehicle messages: real texts only, important first", () => {
  const msgs = vehicleMessages(detail({ status_texts: [
    { text: "Throttle armed", severity: "INFO", at: "1" },
    { text: "PreArm: GPS not healthy", severity: "CRITICAL", at: "2" },
    { text: "Battery 1 low voltage", severity: "WARNING", at: "3" },
    { text: "", severity: "INFO", at: "4" },
  ] }), "D1");
  assert.deepEqual(msgs.map((x) => x.kind), ["PRE-ARM", "BATTERY", "INFO"]);
  assert.equal(msgs[0]?.at, "2");
  assert.equal(classify("EKF3 IMU0 is using GPS", "INFO").kind, "EKF");
  assert.equal(classify("GCS Failsafe", "CRITICAL").kind, "FAILSAFE");
  assert.deepEqual(vehicleMessages(detail(), "D1"), [], "no message is made up");
});

test("10: the Flight data screen offers no command and calls only read endpoints", () => {
  const src = readFileSync(new URL("../src/workspaces/FlightHud.tsx", import.meta.url), "utf8")
    + readFileSync(new URL("../src/components/HudInstruments.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(src, /ExecutionButton|api\.(arm|disarm|takeoff|land|rtl|hold|command|send)\b|method:\s*"POST"/i);
  assert.match(src, /api\.droneTelemetry/);
});

test("11: airspeed from VFR_HUD keeps its source and never falls back to ground speed", () => {
  const as = (value: unknown, status: "FRESH" | "STALE" | "NO_DATA" = "FRESH") => detail({ t: { airspeed: tf(value, status) } });
  const est = hudModel(card(), as({ airspeed_mps: 5.2, source: "ESTIMATE" }), 100, true);
  assert.equal(est.airspeed.value, 5.2);
  assert.equal(est.airspeed.state, "LIVE");
  assert.equal(est.airspeed_source, "ESTIMATE");
  assert.match(AIRSPEED_LABEL.ESTIMATE.detail, /may equal ground speed/);
  const meas = hudModel(card(), as({ airspeed_mps: 14.1, source: "SENSOR" }), 100, true);
  assert.equal(meas.airspeed_source, "SENSOR");
  assert.equal(AIRSPEED_LABEL.SENSOR.short, "MEASURED");
  const odd = hudModel(card(), as({ airspeed_mps: 3, source: "WHATEVER" }), 100, true);
  assert.equal(odd.airspeed_source, "UNVERIFIED", "an unknown source is never shown as measured");
  const none = hudModel(card(), as(null, "NO_DATA"), 100, true);
  assert.equal(none.airspeed.state, "NO DATA");
  assert.equal(none.airspeed.value, null, "ground speed (5.2) is not used");
  assert.equal(none.airspeed_source, null);
  const stale = hudModel(card(), as({ airspeed_mps: 5, source: "SENSOR" }, "STALE"), 100, true);
  assert.equal(stale.airspeed.state, "STALE");
  assert.equal(hudModel(card(), as({ airspeed_mps: 5, source: "SENSOR" }), FEED_STALE_MS + 1, true).airspeed.state, "STALE");
  assert.equal(airspeedSourceOf(tf({ airspeed_mps: Number.NaN, source: "SENSOR" })), null);
});

test("12: status tiles are never green on missing or stale facts; a lost link is critical", () => {
  const none = hudModel(card({ heading_reference: "UNKNOWN" }), detail({ t: { gps: tf(null, "NO_DATA"), health: tf(null, "NO_DATA"), battery: tf(null, "NO_DATA") } }), 100, true);
  const tiles = Object.fromEntries(annunciators(card({ heading_reference: "UNKNOWN" }), none, [], false).map((a) => [a.key, a]));
  for (const k of ["gps", "ekf", "prearm", "compass", "battery"]) assert.equal(tiles[k].tone, "unknown", k);
  const health = { global_position_ok: true, armable: true };
  const stale = hudModel(card(), detail({ t: { health: tf(health, "STALE"), gps: tf({ fix_type: 3, fix_type_name: "3D_FIX" }, "STALE") } }), 100, true);
  const st = Object.fromEntries(annunciators(card(), stale, [], false).map((a) => [a.key, a]));
  assert.equal(st.ekf.tone, "unknown", "a stale OK is not shown green");
  assert.equal(st.gps.tone, "unknown");
  const lost = card({ connection_state: "DISCONNECTED", last_contact_age_s: 30 });
  const w = hudWarnings(lost, hudModel(lost, detail(), 100, true), [], [], false);
  assert.equal(w[0].level, "CRITICAL");
  assert.equal(w[0].source, "LINK");
});

test("13: BATTERY_STATUS detail: the autopilot's own battery state is surfaced, missing stays missing", () => {
  const pack = { battery_id: 0, pack_voltage_v: 14.1, cell_voltages_v: null, consumed_mah: 2210, consumed_wh: 33.4,
    remaining_percent: null, temperature_c: null, time_remaining_s: null, charge_state: "CRITICAL", battery_type: "LIPO",
    function: "ALL", faults: [] };
  const m = hudModel(card(), detail({ t: { battery_status: tf(pack) } }), 100, true);
  assert.equal(m.pack.value?.cell_voltages_v, null, "no cells when only the pack total is reported");
  assert.equal(m.battery_temp_c.state, "NO DATA");
  const w = hudWarnings(card(), m, [], [], false);
  assert.ok(w.some((x) => x.source === "BATTERY" && x.level === "CRITICAL"));
  const tile = annunciators(card(), m, [], false).find((a) => a.key === "battery");
  assert.equal(tile?.tone, "bad");
  const old = hudModel(card(), detail(), 100, true);
  assert.equal(old.pack.state, "UNAVAILABLE", "older backend without battery_status");
  assert.equal(old.pack_count, null);
});

test("an answer from an aircraft that was never heard is NO DATA, never LIVE", () => {
  const silent = { ...detail(), telemetry: { attitude: tf(null, "NO_DATA"), position: tf(null, "NO_DATA") } } as DroneDetail;
  const m = hudModel(card({ last_contact_age_s: null }), silent, 100, true);
  assert.equal(m.feed, "NO DATA");
  assert.equal(m.api_answering, true);
  const tile = annunciators(card({ last_contact_age_s: null }), m, [], false).find((a) => a.key === "telem");
  assert.notEqual(tile?.tone, "ok");
  // The same fresh answer with real readings is LIVE.
  assert.equal(hudModel(card(), detail(), 100, true).feed, "LIVE");
});

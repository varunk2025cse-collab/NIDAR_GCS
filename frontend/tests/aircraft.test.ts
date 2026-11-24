/**
 * What the console offers for an aircraft, as a function of the card the
 * backend sends. Cards here are hand-written test inputs, not telemetry.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import type { DroneCard } from "../src/api/types.ts";
import { commandUnavailable, identityLabel, readiness } from "../src/lib/aircraft.ts";

function card(overrides: Partial<DroneCard> = {}): DroneCard {
  return {
    drone_id: "D1",
    role: "SCOUT",
    connection_state: "CONNECTED",
    online: true,
    identity_verified: true,
    identity_status: "VERIFIED",
    identity_reason: null,
    battery_percent: 87,
    battery_status: "FRESH",
    battery_voltage_v: 16.4,
    latitude: 12.97,
    longitude: 77.59,
    altitude_relative_m: 0.1,
    position_status: "FRESH",
    ground_speed_mps: 0,
    vertical_speed_mps: 0,
    speed_status: "FRESH",
    heading_deg: 90,
    heading_status: "FRESH",
    flight_mode: "HOLD",
    flight_mode_status: "FRESH",
    armed: false,
    armed_status: "FRESH",
    in_air: false,
    in_air_status: "FRESH",
    landed_state: "ON_GROUND",
    landed_state_status: "FRESH",
    busy_with_command: null,
    gps_fix: "FIX_3D",
    satellites: 14,
    gps_status: "FRESH",
    geofence_status: "UNKNOWN",
    mission_id: null,
    sector_code: null,
    delivery_task_id: null,
    last_contact_age_s: 0.2,
    ...overrides,
  };
}

const operator = { canOperate: true, roleReason: "", environment: "bench" };

test("a disarmed aircraft on the ground offers arm, not disarm/land/rtl", () => {
  const c = card();
  assert.equal(commandUnavailable(c, "arm", operator), null);
  assert.match(commandUnavailable(c, "disarm", operator)!, /Already disarmed/);
  assert.match(commandUnavailable(c, "land", operator)!, /on the ground/);
  assert.equal(commandUnavailable(c, "hold", operator), null);
});

test("bench environment never offers take-off or fly-to", () => {
  assert.match(commandUnavailable(card(), "takeoff", operator)!, /Bench environment/);
  assert.match(commandUnavailable(card(), "goto", operator)!, /Bench environment/);
  assert.equal(commandUnavailable(card(), "takeoff", { ...operator, environment: "field" }), null);
});

test("no link offers nothing; a degraded link offers recovery only", () => {
  const down = card({ connection_state: "DISCONNECTED" });
  for (const cmd of ["arm", "hold", "rtl", "land"] as const) {
    assert.match(commandUnavailable(down, cmd, operator)!, /No link/);
  }
  const degraded = card({ connection_state: "DEGRADED", in_air: true, armed: true });
  assert.equal(commandUnavailable(degraded, "hold", operator), null);
  assert.equal(commandUnavailable(degraded, "rtl", operator), null);
  assert.match(commandUnavailable(degraded, "disarm", operator)!, /DEGRADED/);
});

test("a rejected or unverified identity blocks every command", () => {
  const wrong = card({ identity_status: "REJECTED", identity_verified: false, identity_reason: "expected 3, observed 1" });
  assert.match(commandUnavailable(wrong, "hold", operator)!, /Identity rejected.*observed 1/);
  const unverified = card({ identity_status: "UNVERIFIED", identity_verified: false });
  assert.match(commandUnavailable(unverified, "arm", operator)!, /not been verified/);
});

test("unknown armed state is not treated as disarmed", () => {
  const c = card({ armed: null, armed_status: "NO_DATA" });
  assert.match(commandUnavailable(c, "arm", operator)!, /not being reported/);
  assert.match(commandUnavailable(c, "disarm", operator)!, /not being reported/);
});

test("disarm is not offered while reported airborne", () => {
  const c = card({ armed: true, in_air: true });
  assert.match(commandUnavailable(c, "disarm", operator)!, /airborne/);
});

test("one command at a time, and viewers get their role reason", () => {
  assert.match(commandUnavailable(card({ busy_with_command: "RTL" }), "hold", operator)!, /executing RTL/);
  const viewer = { canOperate: false, roleReason: "Your role (VIEWER) is read-only.", environment: "bench" };
  assert.equal(commandUnavailable(card(), "hold", viewer), viewer.roleReason);
});

test("identity labels and readiness", () => {
  assert.equal(identityLabel("NOT_PROBED").tone, "warn");
  assert.equal(identityLabel("REJECTED").label, "IDENTITY REJECTED");
  assert.equal(readiness(card({ identity_status: "REJECTED" })).label, "WRONG AIRCRAFT");
  assert.equal(readiness(card({ connection_state: "DISCOVERING" })).label, "NO LINK");
  assert.equal(readiness(card({ battery_status: "NO_DATA" })).label, "NO DATA");
  assert.equal(readiness(card()).label, "REPORTING");
});

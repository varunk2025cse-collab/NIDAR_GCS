import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { DroneCard, MapResponse } from "../src/api/types.ts";
import {
  aircraftLinkLabel,
  aircraftPositionLabel,
  backendLinkLabel,
  environmentIdentity,
  fleetTelemetryLabel,
  mapGeometryLabel,
  missionResponseLabel,
  telemetryLabel,
} from "../src/lib/operatorStatus.ts";

function card(overrides: Partial<DroneCard> = {}): DroneCard {
  return {
    drone_id: "D1",
    role: "SCOUT",
    connection_state: "CONNECTED",
    online: true,
    identity_verified: true,
    identity_status: "VERIFIED",
    identity_reason: null,
    battery_percent: null,
    battery_status: "NO_DATA",
    battery_voltage_v: null,
    latitude: null,
    longitude: null,
    altitude_relative_m: null,
    position_status: "NO_DATA",
    ground_speed_mps: null,
    vertical_speed_mps: null,
    speed_status: "NO_DATA",
    heading_deg: null,
    heading_status: "NO_DATA",
    flight_mode: null,
    flight_mode_status: "NO_DATA",
    armed: null,
    armed_status: "NO_DATA",
    in_air: null,
    in_air_status: "NO_DATA",
    landed_state: null,
    landed_state_status: "NO_DATA",
    busy_with_command: null,
    gps_fix: null,
    satellites: null,
    gps_status: "NO_DATA",
    geofence_status: "UNKNOWN",
    mission_id: null,
    sector_code: null,
    delivery_task_id: null,
    last_contact_age_s: null,
    command_scope: null,
    ...overrides,
  } as DroneCard;
}

function mapResponse(geometry = false): MapResponse {
  return {
    mission_id: "m1",
    generated_at: "2026-01-01T00:00:00Z",
    launch_point: null,
    search_area: null,
    geofences: { type: "FeatureCollection", features: [] },
    sectors: { type: "FeatureCollection", features: geometry ? [{ type: "Feature", properties: {}, geometry: { type: "Point", coordinates: [0, 0] } }] : [] },
    survivors: { type: "FeatureCollection", features: [] },
    delivery_routes: { type: "FeatureCollection", features: [] },
    drones: { type: "FeatureCollection", features: [] },
    trails: { type: "FeatureCollection", features: [] },
  };
}

test("environment identity only accepts a complete, connected, verified SITL fleet", () => {
  const sitl = ["D1", "D2", "D3"].map((drone_id) => card({ drone_id, command_scope: "SITL" }));
  assert.equal(environmentIdentity(sitl, 3, true), "ARDUPILOT SITL");
  assert.equal(environmentIdentity(sitl, 3, false), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity([], 0, false), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity([card()], 1, true), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity(sitl.map((c, i) => i === 0 ? { ...c, identity_verified: false } : c), 3, true), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity(sitl.map((c, i) => i === 0 ? { ...c, connection_state: "DISCONNECTED" as const } : c), 3, true), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity([card({ drone_id: "D1", command_scope: "SITL" }), card({ drone_id: "D2", command_scope: "SITL" }), card({ drone_id: "D4", command_scope: "SITL" })], 3, true), "ENVIRONMENT UNKNOWN");
  assert.equal(environmentIdentity(sitl.map((c) => ({ ...c, command_scope: "MOCK" })), 3, true), "ENVIRONMENT UNKNOWN");
});

test("backend connectivity is independent from disconnected aircraft", () => {
  assert.equal(backendLinkLabel("OPEN"), "BACKEND CONNECTED");
  assert.equal(aircraftLinkLabel([card({ connection_state: "DISCONNECTED" })], 1, true), "AIRCRAFT LINKS 0/1 CONNECTED");
  assert.equal(aircraftLinkLabel([], 3, true), "AIRCRAFT LINKS UNKNOWN · RECEIVED 0/3");
});

test("cached aircraft data is not presented as live when the backend link is down", () => {
  assert.equal(backendLinkLabel("CLOSED"), "BACKEND DISCONNECTED");
  assert.equal(aircraftLinkLabel([card()], 1, false), "AIRCRAFT LINK STATE CACHED · 1/1 LAST REPORTED CONNECTED");
  assert.equal(fleetTelemetryLabel([card({ position_status: "FRESH" })], false), "CACHED TELEMETRY · BACKEND OFFLINE");
  assert.equal(aircraftPositionLabel([card({ position_status: "FRESH" })], false), "CACHED AIRCRAFT POSITIONS · BACKEND OFFLINE · 1/1 LAST REPORTED FRESH");
});

test("fresh, stale, partial, and absent telemetry have distinct labels", () => {
  assert.equal(telemetryLabel(["FRESH", "FRESH"]), "TELEMETRY FRESH");
  assert.equal(telemetryLabel(["STALE", "STALE"]), "TELEMETRY STALE");
  assert.equal(telemetryLabel(["FRESH", "NO_DATA"]), "PARTIAL TELEMETRY");
  assert.equal(telemetryLabel(["NO_DATA", "NO_DATA"]), "NO TELEMETRY");
});

test("map geometry empty, loading, failure, and missing aircraft positions stay distinct", () => {
  assert.equal(mapGeometryLabel(null, true, false, true), "GEOMETRY LOADING");
  assert.equal(mapGeometryLabel(null, false, true, true), "GEOMETRY FETCH FAILED");
  assert.equal(mapGeometryLabel(mapResponse(), true, false, true), "GEOMETRY REFRESHING · LAST SUCCESSFUL RESPONSE SHOWN");
  assert.equal(mapGeometryLabel(mapResponse(), false, true, true), "CACHED MAP RESPONSE · REFRESH FAILED");
  assert.equal(mapGeometryLabel(mapResponse(), false, false, true), "NO MISSION GEOMETRY");
  assert.equal(mapGeometryLabel(mapResponse(true), false, false, true), "MISSION GEOMETRY AVAILABLE");
  assert.equal(aircraftPositionLabel([card({ position_status: "NO_DATA" })]), "AIRCRAFT POSITIONS UNAVAILABLE");
  assert.equal(aircraftPositionLabel([card({ position_status: "STALE" })]), "AIRCRAFT POSITIONS STALE · 1/1");
});

test("mission refresh failure describes retained data as cached", () => {
  assert.equal(missionResponseLabel(new Date("2026-01-01T00:00:00Z"), true, true, Date.parse("2026-01-01T00:02:00Z")), "CACHED · REFRESH FAILED · LAST SUCCESS 2M AGO");
  assert.equal(missionResponseLabel(null, false, true), "UNAVAILABLE · REQUEST FAILED");
});

test("environment status is a persistent shell sibling of the workspace view (source contract)", () => {
  // The status bar moved into <SafetyStrip />; its labels live in lib/safetyStrip.ts.
  const source = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  const statusAt = source.indexOf("<SafetyStrip />");
  const workspaceAt = source.indexOf("<main className={`ws");
  assert.ok(statusAt >= 0 && workspaceAt > statusAt);
  const labels = readFileSync(new URL("../src/lib/safetyStrip.ts", import.meta.url), "utf8");
  assert.match(labels, /label: "ENVIRONMENT"/);
});

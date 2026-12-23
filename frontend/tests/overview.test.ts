import assert from "node:assert/strict";
import { test } from "node:test";
import type { ActiveAlert, DroneCard, Mission, Sector, SectorCoverage, SurvivorSummary, WsFrame } from "../src/api/types.ts";
import {
  addAlertAcknowledgements,
  applyMissionStateEvent,
  deliveryOverviewStatus,
  fleetOverview,
  isTimelineFrame,
  mergeMissionEvents,
  normalizeWsEvent,
  sectorMetrics,
  survivorMetrics,
  telemetryLabel,
} from "../src/lib/overview.ts";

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
    ...overrides,
  };
}

test("fleet metrics separate connected, degraded, disconnected, and unverified records", () => {
  const result = fleetOverview([
    card({ drone_id: "D1", connection_state: "CONNECTED" }),
    card({ drone_id: "D2", connection_state: "DEGRADED", identity_verified: false }),
    card({ drone_id: "D3", connection_state: "DISCONNECTED" }),
  ]);
  assert.deepEqual(result, { connected: 1, degraded: 1, disconnected: 1, identityUnverified: 1, staleTelemetry: 0, noTelemetry: 3 });
  assert.deepEqual(fleetOverview([]), { connected: 0, degraded: 0, disconnected: 0, identityUnverified: 0, staleTelemetry: 0, noTelemetry: 0 });
});

test("telemetry label preserves stale and no-data states", () => {
  assert.equal(telemetryLabel(["NO_DATA", "NO_DATA"], null), "NO DATA");
  assert.equal(telemetryLabel(["FRESH", "STALE"], 1), "STALE TELEMETRY");
  assert.equal(telemetryLabel(["FRESH", "NO_DATA"], 12), "TELEMETRY REPORTED");
});

test("mission state events use backend to_state and preserve the full dashboard record", () => {
  const mission = {
    id: "m1", name: "Flood search", description: "East bank", state: "READY", created_at: "created",
    started_at: null, ended_at: null, state_changed_at: null, search_altitude_m: 35,
    delivery_altitude_m: 20, max_duration_s: 1800, abort_reason: null, failure_reason: null,
  } as Mission;
  const updated = applyMissionStateEvent(mission, { from_state: "READY", to_state: "SEARCHING" }, "m1");
  assert.equal(updated?.state, "SEARCHING");
  assert.equal(updated?.description, "East bank");
  assert.equal(updated?.search_altitude_m, 35);
  assert.equal(applyMissionStateEvent(mission, { to_state: "FAILED" }, "other")?.state, "READY");
});

test("survivor metrics use the aggregate endpoint's state counts", () => {
  const summary: SurvivorSummary = {
    found: 11,
    delivered: 2,
    pending_delivery: 3,
    confirmed: 4,
    duplicates: 5,
    rejected: 6,
    by_state: { DETECTED: 1, VALIDATING: 2, ASSIGNED: 1 },
  };
  assert.deepEqual(survivorMetrics(summary), {
    found: 11,
    confirmed: 4,
    pendingConfirmation: 3,
    pendingDelivery: 4,
    delivered: 2,
    duplicates: 5,
    rejected: 6,
  });
  assert.equal(survivorMetrics(null), null);
});

test("coverage remains UNKNOWN until there is measured progress and known area", () => {
  const sectors = [
    { state: "UNASSIGNED", assigned_drone_uuid: null, progress_status: "NOT_STARTED" },
    { state: "IN_PROGRESS", assigned_drone_uuid: "drone-uuid", progress_status: "MEASURED" },
  ] as Sector[];
  const base: SectorCoverage = {
    sector_count: 2,
    by_state: { UNASSIGNED: 1, IN_PROGRESS: 1 },
    by_progress_status: { NOT_STARTED: 1, MEASURED: 1 },
    total_area_m2: 1000,
    covered_area_m2: 250,
    unmeasured_area_m2: 500,
    coverage_fraction: 0.25,
    completed: 0,
    unmeasured_sectors: 1,
  };
  assert.equal(sectorMetrics(sectors, { ...base, by_progress_status: { NOT_STARTED: 2 }, coverage_fraction: 0 })?.coveragePercent, null);
  assert.equal(sectorMetrics(sectors, { ...base, total_area_m2: 0 })?.coveragePercent, null);
  assert.deepEqual(sectorMetrics(sectors, base), {
    total: 2,
    assigned: 1,
    completed: 0,
    inProgress: 1,
    unassigned: 1,
    unknown: 1,
    hasMeasuredCoverage: true,
    coveragePercent: 25,
  });
  assert.equal(sectorMetrics(null, base), null);
});

test("acknowledgement enriches active alerts but never removes them", () => {
  const active = [{ alert_id: "a1", code: "BATTERY_LOW", severity: "WARNING", message: "Low", raised_at: "t", last_seen_at: "t", category: "BATTERY", drone_id: "D1", mission_id: null, evidence: {} }] as ActiveAlert[];
  const enriched = addAlertAcknowledgements(active, [{ ...active[0]!, acknowledged_at: "2026-12-01T00:00:00Z" }]);
  assert.equal(enriched.length, 1);
  assert.equal(enriched[0]?.acknowledged_at, "2026-12-01T00:00:00Z");
  assert.equal(addAlertAcknowledgements(active, null)[0]?.acknowledged_at, undefined);
});

test("websocket events promote message, severity and event subtype while preserving raw payload", () => {
  const frame: WsFrame = {
    type: "MISSION_EVENT",
    sequence: 2,
    occurred_at: "2026-12-01T00:00:00Z",
    drone_id: "D1",
    mission_id: "m1",
    payload: { event_type: "AUTOPILOT_STATUS_TEXT", severity: "WARNING", message: "PreArm: GPS missing", detail: "raw" },
  };
  const event = normalizeWsEvent(frame);
  assert.equal(event.event_type, "AUTOPILOT_STATUS_TEXT");
  assert.equal(event.severity, "WARNING");
  assert.equal(event.message, "PreArm: GPS missing");
  assert.equal(event.payload?.detail, "raw");
});

test("event merge removes REST/WebSocket duplicates and remains bounded", () => {
  const first = normalizeWsEvent({ type: "SEARCH_SECTOR_UPDATED", sequence: 1, occurred_at: "2026-12-01T00:00:00Z", mission_id: "m1", payload: { message: "Sector assigned" } });
  const sameSnapshot = { ...first, id: "persisted-id", drone_uuid: null, data: first.payload };
  const merged = mergeMissionEvents([sameSnapshot], [first]);
  assert.equal(merged.length, 1);
  const many = Array.from({ length: 7 }, (_, i) => ({ ...first, occurred_at: `t${i}`, event_type: `E${i}` }));
  assert.equal(mergeMissionEvents([], many, 3).length, 3);
});

test("delivery presentation never infers flight readiness from energy calibration", () => {
  assert.equal(deliveryOverviewStatus(0), "NO AIRCRAFT");
  assert.equal(deliveryOverviewStatus(1), "NOT VERIFIED");
});

test("the aircraft-state stream stays out of the timeline; real events stay in", () => {
  for (const type of ["TELEMETRY_UPDATED", "DRONE_STATE_UPDATED", "FLEET_SNAPSHOT"]) {
    assert.equal(isTimelineFrame(type), false, type);
  }
  for (const type of ["DRONE_CONNECTED", "DRONE_DISCONNECTED", "ALERT_CREATED", "MISSION_STATE_CHANGED", "SURVIVOR_CONFIRMED"]) {
    assert.equal(isTimelineFrame(type), true, type);
  }
});

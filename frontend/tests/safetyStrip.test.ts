import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { DroneCard, SafetyState } from "../src/api/types.ts";
import { fleetTelemetryLabel } from "../src/lib/operatorStatus.ts";
import { fleetCount, safetyItems, type SafetyInput } from "../src/lib/safetyStrip.ts";

const items_ = (input: Omit<SafetyInput, "telemetry">) =>
  safetyItems({ ...input, telemetry: fleetTelemetryLabel(input.cards, input.link === "OPEN") });

function card(overrides: Partial<DroneCard> = {}): DroneCard {
  return {
    drone_id: "D1", role: "SCOUT", connection_state: "DISCOVERING", online: false,
    identity_verified: false, identity_status: "UNVERIFIED", identity_reason: null,
    battery_percent: null, position_status: "NO_DATA", battery_status: "NO_DATA",
    gps_status: "NO_DATA", flight_mode_status: "NO_DATA", armed_status: "NO_DATA",
    ...overrides,
  } as DroneCard;
}

function bench(overrides: Partial<SafetyState> = {}): SafetyState {
  return {
    environment: "bench",
    drone_connections_enabled: false,
    aircraft_source: "NO AIRCRAFT LINKED",
    execution: {
      state: "DISABLED",
      reason_code: "EXECUTION_AUTHORIZATION_UNAVAILABLE",
      reason: "No execution authorization can be issued in this build.",
    },
    fleet: { configured: 3, enabled: 1, linked: 0, identity_verified: 0 },
    aircraft: [
      { drone_id: "D1", role: "SCOUT", enabled: true, connection_state: "DISCOVERING", identity_verified: false },
      { drone_id: "D2", role: "SCOUT", enabled: false, connection_state: null, identity_verified: false },
      { drone_id: "D3", role: "DELIVERY", enabled: false, connection_state: null, identity_verified: false },
    ],
    generated_at: "2026-12-19T15:00:00Z",
    ...overrides,
  };
}

const byKey = (items: ReturnType<typeof safetyItems>) => Object.fromEntries(items.map((i) => [i.key, i]));

test("bench station with D1 unlinked reads exactly what the backend reported", () => {
  const items = byKey(items_({ safety: bench(), cards: [card()], link: "OPEN" }));
  assert.equal(items.execution.value, "DISABLED");
  assert.equal(items.environment.value, "BENCH · SOURCE NO AIRCRAFT LINKED");
  assert.equal(items.aircraft.value, "0 LINKED / 1 ENABLED / 3 CONFIGURED");
  assert.equal(items.aircraft.tone, "fault");
  assert.match(items.aircraft.detail, /D2, D3 disabled/);
  assert.equal(items.backend.value, "CONNECTED");
});

test("labels are not repeated inside values (UX-13)", () => {
  for (const item of items_({ safety: bench(), cards: [card()], link: "OPEN" })) {
    assert.ok(!item.value.startsWith(item.label), `${item.label} repeated in "${item.value}"`);
  }
});

test("without a backend answer everything is UNKNOWN, never assumed safe", () => {
  const items = byKey(items_({ safety: null, cards: [], link: "CONNECTING" }));
  assert.equal(items.execution.value, "UNKNOWN");
  assert.equal(items.execution.tone, "unknown");
  assert.equal(items.environment.value, "UNKNOWN");
  assert.match(items.aircraft.value, /CONFIGURED UNKNOWN/);
});

test("execution shown while the backend link is down is marked as last reported", () => {
  const items = byKey(items_({ safety: bench(), cards: [card()], link: "RECONNECTING" }));
  assert.equal(items.execution.value, "DISABLED · LAST REPORTED");
  assert.equal(items.backend.tone, "warn");
});

test("an available execution gate is never rendered as a calm state", () => {
  const items = byKey(items_({
    safety: bench({ execution: { state: "AVAILABLE", reason_code: null, reason: "x" } }),
    cards: [card()], link: "OPEN",
  }));
  assert.equal(items.execution.value, "AVAILABLE");
  assert.equal(items.execution.tone, "warn");
});

test("linked count comes from live cards, configured counts from the backend", () => {
  const linked = card({ connection_state: "CONNECTED", position_status: "FRESH", battery_status: "FRESH",
    gps_status: "FRESH", flight_mode_status: "FRESH", armed_status: "FRESH" });
  const items = byKey(items_({ safety: bench(), cards: [linked], link: "OPEN" }));
  assert.equal(items.aircraft.value, "1 LINKED / 1 ENABLED / 3 CONFIGURED");
  assert.equal(items.aircraft.tone, "ok");
  assert.equal(items.data.value, "FRESH");
});

test("top-bar count shows configured aircraft (UX-04)", () => {
  assert.equal(fleetCount(bench(), [card()]).text, "0/1 · 3 cfg");
  assert.equal(fleetCount(null, [card()]).text, "0/?");
});

test("the safety strip is a persistent shell sibling of every workspace (source contract)", () => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  const stripAt = app.indexOf("<SafetyStrip />");
  const workspaceAt = app.indexOf("<main className={`ws");
  assert.ok(stripAt >= 0 && workspaceAt > stripAt);
  const strip = readFileSync(new URL("../src/components/SafetyStrip.tsx", import.meta.url), "utf8");
  assert.match(strip, /className="envbar safety"/);
});

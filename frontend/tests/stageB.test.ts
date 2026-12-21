import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { Camera, DroneCard, SafetyState } from "../src/api/types.ts";
import { monitorRows, unavailableCapabilities } from "../src/lib/fleetMonitor.ts";
import { cameraPresence } from "../src/lib/videoState.ts";

const d1 = {
  drone_id: "D1", role: "SCOUT", connection_state: "DISCOVERING", identity_status: "UNVERIFIED",
  position_status: "NO_DATA", battery_status: "NO_DATA", gps_status: "NO_DATA", last_contact_age_s: null,
} as unknown as DroneCard;

const safety = {
  environment: "bench",
  execution: { state: "DISABLED", reason_code: "EXECUTION_AUTHORIZATION_UNAVAILABLE", reason: "No execution authorization." },
  aircraft: [
    { drone_id: "D1", role: "SCOUT", enabled: true, connection_state: "DISCOVERING", identity_verified: false },
    { drone_id: "D2", role: "SCOUT", enabled: false, connection_state: null, identity_verified: false },
    { drone_id: "D3", role: "DELIVERY", enabled: false, connection_state: null, identity_verified: false },
  ],
} as unknown as SafetyState;

test("fleet monitor lists every configured aircraft, disabled ones without invented readings", () => {
  const rows = monitorRows([d1], safety);
  assert.deepEqual(rows.map((r) => r.droneId), ["D1", "D2", "D3"]);
  assert.equal(rows[0].link, "DISCOVERING");
  assert.equal(rows[0].position, "NO_DATA");
  assert.equal(rows[1].configuration, "DISABLED");
  assert.equal(rows[1].link, "NOT ATTEMPTED");
  assert.equal(rows[1].battery, "—");
});

test("without a safety snapshot, configuration is unknown for aircraft with no card", () => {
  const rows = monitorRows([d1], null);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].configuration, "ENABLED");
});

test("unavailable capabilities carry the backend's execution reason", () => {
  const caps = unavailableCapabilities(safety, [d1]);
  assert.equal(caps[0].name, "Aircraft execution");
  assert.equal(caps[0].why, "No execution authorization.");
  assert.ok(caps.some((c) => c.name === "Live aircraft telemetry"));
  assert.equal(unavailableCapabilities(null, [])[0].state, "UNKNOWN");
});

const cam = (over: Partial<Camera>) =>
  ({ enabled: true, drone_id: "D1", stream_status: {}, gateway: null, ...over }) as unknown as Camera;

test("camera presence separates configured slots from detected and connected cameras (UX-15)", () => {
  assert.equal(cameraPresence(cam({ stream_status: { reachable: false } }), true).presence, "NOT_DETECTED");
  assert.equal(cameraPresence(cam({ stream_status: { reachable: true } }), true).presence, "DETECTED");
  assert.equal(cameraPresence(cam({ gateway: { online: true } as Camera["gateway"] }), true).presence, "CONNECTED");
  assert.equal(cameraPresence(cam({}), true).presence, "UNKNOWN");
  assert.equal(cameraPresence(cam({ stream_status: { reachable: false } }), false).presence, "AIRCRAFT_DISABLED");
  assert.equal(cameraPresence(cam({ enabled: false }), true).presence, "DISABLED");
});

test("Live Ops and Survivors use the no-mission context, not a bare empty state (source contract)", () => {
  for (const file of ["LiveOps", "Survivors"]) {
    const src = readFileSync(new URL(`../src/workspaces/${file}.tsx`, import.meta.url), "utf8");
    assert.match(src, /<NoMissionContext/, file);
  }
});

test("Tactical status row is outside the map and imagery never auto-switches online (source contract)", () => {
  const ws = readFileSync(new URL("../src/workspaces/MapWorkspace.tsx", import.meta.url), "utf8");
  assert.ok(ws.indexOf("mapws__status") < ws.indexOf("<TacticalMap"));
  const map = readFileSync(new URL("../src/map/TacticalMap.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(map, /setBasemap\("satellite"\);\n\s*\}, \[basemap, tileError/);
  assert.match(map, /Online imagery<\/strong>/);
});

test("no operational font size below the 11px floor in the stylesheets", () => {
  for (const sheet of ["styles/gcs.css", "styles/cockpit.css", "index.css"]) {
    const css = readFileSync(new URL(`../src/${sheet}`, import.meta.url), "utf8");
    for (const m of css.matchAll(/font-size:\s*([0-9.]+)px/g)) {
      assert.ok(Number(m[1]) >= 11, `${sheet}: font-size ${m[1]}px`);
    }
    const tokens = [...css.matchAll(/--type-[a-z]+:\s*([0-9.]+)px/g)].map((m) => Number(m[1]));
    for (const t of tokens) assert.ok(t >= 11, `${sheet}: type token ${t}px`);
  }
});

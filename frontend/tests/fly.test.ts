import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { ActiveAlert, Decision, DeliveryProgress, DroneCard, Mission, SafetyState, SectorCoverage } from "../src/api/types.ts";
import { aircraftTask, headline, latestDecisions, plainReason, searchedPercent, survivorStep, type FlyInput } from "../src/lib/fly.ts";

const card = (o: Partial<DroneCard> = {}): DroneCard =>
  ({
    drone_id: "D1", role: "SCOUT", connection_state: "CONNECTED", identity_verified: true, identity_status: "VERIFIED",
    in_air: true, in_air_status: "FRESH", armed: true, armed_status: "FRESH", flight_mode: "AUTO", flight_mode_status: "FRESH",
    sector_code: "S1", ...o,
  }) as DroneCard;
const kit = (o: Partial<DeliveryProgress> = {}): DeliveryProgress =>
  ({ survivor_code: "S001", stage: "EN_ROUTE", drone_id: "D3", blocked_reason: null, last_decision: null, ...o }) as DeliveryProgress;
const alert = (severity: string, message: string): ActiveAlert => ({ severity, message, drone_id: "D1" }) as ActiveAlert;
const input = (o: Partial<FlyInput> & { state?: string } = {}): FlyInput => ({
  mission: { state: o.state ?? "SEARCHING" } as Mission, fleet: [card()], safety: {} as SafetyState, linkOpen: true,
  alerts: [], deliveries: [], ...o,
});

test("calm only when nothing at all is wrong or unknown", () => {
  assert.equal(headline(input()).tone, "ok");
  const wrong: Partial<FlyInput>[] = [
    { linkOpen: false },
    { safety: null },
    { fleet: [] },
    { deliveries: null },
    { fleet: [card({ connection_state: "LOST" as never })] },
    { fleet: [card({ identity_verified: false })] },
    { alerts: [alert("WARNING", "Battery low")] },
    { deliveries: [kit({ stage: "RELEASE_UNKNOWN" })] },
  ];
  for (const w of wrong) assert.notEqual(headline(input(w)).tone, "ok", JSON.stringify(w));
});

test("the most serious problem is the sentence, the others are counted", () => {
  const h = headline(input({
    fleet: [card({ connection_state: "LOST" as never })],
    alerts: [alert("WARNING", "Battery low"), alert("CRITICAL", "Outside the fence")],
  }));
  assert.equal(h.title, "Outside the fence.");
  assert.equal(h.tone, "bad");
  assert.equal(h.more, 2);
});

test("a lost ground station link is said before anything shown from memory", () => {
  const h = headline(input({ linkOpen: false, state: "PARTIAL_ABORT_FAILURE", alerts: [alert("EMERGENCY", "x")] }));
  assert.match(h.title, /No connection to the ground station/);
});

test("an abort that did not reach everybody outranks alerts and is never calm", () => {
  assert.match(headline(input({ state: "PARTIAL_ABORT_FAILURE", alerts: [alert("CRITICAL", "x")] })).title, /did not reach every aircraft/);
  for (const state of ["ABORTING", "ABORTED", "RTL", "PAUSED", "FAILED", "EMERGENCY"]) {
    assert.notEqual(headline(input({ state })).tone, "ok", state);
  }
});

test("a mission that has not started does not claim to be running", () => {
  const h = headline(input({ state: "DRAFT", fleet: [card({ connection_state: "LOST" as never })] }));
  assert.equal(h.title, "This mission has not started.");
  assert.equal(h.more, 1);
});

test("a delivery is reported as what it is, never as delivered early", () => {
  const h = headline(input({ deliveries: [kit({ stage: "HOLDING" })] }));
  assert.equal(h.title, "D3 is taking a kit to S001.");
  assert.doesNotMatch(h.title + h.next, /delivered/i);
  assert.match(headline(input({ deliveries: [kit({ stage: "WAITING", drone_id: null })] })).title, /mission is running/);
});

test("an aircraft without contact, identity or fresh data is unknown", () => {
  for (const o of [{ connection_state: "LOST" }, { connection_state: "DEGRADED" }, { identity_verified: false }, { in_air: null }, { in_air_status: "STALE" }]) {
    assert.equal(aircraftTask(card(o as never), [], true).tone, "unknown", JSON.stringify(o));
  }
});

test("landed but still armed is a warning to keep away; unknown motors are not 'off'", () => {
  const armed = aircraftTask(card({ in_air: false }), [], true);
  assert.equal(armed.tone, "warn");
  assert.match(armed.text, /armed: keep away/);
  assert.match(aircraftTask(card({ in_air: false, armed: false }), [], true).text, /motors off/);
  assert.equal(aircraftTask(card({ in_air: false, armed: false, armed_status: "STALE" as never }), [], true).tone, "unknown");
});

test("without the ground station every aircraft is 'last known', never ok", () => {
  for (const c of [card(), card({ in_air: false, armed: false })]) {
    const task = aircraftTask(c, [], false);
    assert.equal(task.tone, "unknown");
    assert.match(task.text, /^Last known: /);
  }
});

test("survivor steps: rejected and duplicate records are not pursued", () => {
  assert.deepEqual(["DETECTED", "PENDING_DELIVERY", "DELIVERED", "REJECTED", "DUPLICATE", "NEW_STATE"].map(survivorStep), [0, 1, 4, null, null, null]);
});

test("unmeasured area is never counted as searched", () => {
  const c = (o: Partial<SectorCoverage>) => ({ sector_count: 2, unmeasured_sectors: 1, total_area_m2: 200, covered_area_m2: 100, coverage_fraction: 1, ...o }) as SectorCoverage;
  assert.equal(searchedPercent(c({})), 50);
  assert.equal(searchedPercent(c({ unmeasured_sectors: 2 })), null);
  assert.equal(searchedPercent(c({ covered_area_m2: 199.9 })), 99);
  assert.equal(searchedPercent(null), null);
});

test("codes are put in words, names and numbers are left alone", () => {
  assert.equal(plainReason("No eligible aircraft: BATTERY_UNKNOWN x2; D3 is 5 m from S001, GPS ok"), "No eligible aircraft: battery unknown (2); D3 is 5 m from S001, GPS ok");
});

test("newest decisions first", () => {
  const d = (at: string) => ({ occurred_at: at }) as Decision;
  assert.deepEqual(latestDecisions([d("1"), d("3"), d("2")], 2).map((x) => x.occurred_at), ["3", "2"]);
});

test("Recall and Abort stay locked: the page sends no command at all", () => {
  const page = readFileSync(new URL("../src/workspaces/Fly.tsx", import.meta.url), "utf8");
  assert.match(page, /<ExecutionButton[^>]*>Recall</);
  assert.match(page, /<ExecutionButton[^>]*>Abort</);
  assert.doesNotMatch(page, /abortMission|rtlAll|droneCommand|useAction/);
});

test("the old pages keep their number keys; Fly has its own", () => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  const keys = [...app.matchAll(/\{ id: "(\w+)", label: .* key: "(\d)" \}/g)].map((m) => `${m[1]}${m[2]}`);
  assert.deepEqual(keys, ["fly0", "overview1", "map2", "planning3", "ops4", "fleet5", "cameras6", "survivors7", "history8", "system9"]);
});

import assert from "node:assert/strict";
import test from "node:test";
import type { BudgetItem, LaunchAreaView, MissionBudget } from "../src/api/types.ts";
import {
  areaSentence, areaTone, clock, deadlineTone, itemText, missingText, payloadTone, safetyEvents, workloadText,
} from "../src/lib/budget.ts";

const item = (o: Partial<BudgetItem> = {}): BudgetItem =>
  ({ key: "search", label: "Search", basis: "CALCULATED", seconds: 125, detail: "", required: true, ...o });

test("unknown is never shown as a time or as ok", () => {
  assert.equal(itemText(item({ basis: "UNKNOWN", seconds: null })), "Unknown");
  assert.equal(itemText(item({ basis: "UNKNOWN", seconds: 50 })), "Unknown", "a figure on an UNKNOWN basis is not shown");
  assert.equal(itemText(item()), "2:05");
  assert.equal(clock(null), "Unknown");
  assert.equal(clock(Number.NaN), "Unknown");
  assert.equal(deadlineTone("UNKNOWN"), "unknown");
  assert.equal(deadlineTone("ON_TRACK"), "ok");
  assert.equal(deadlineTone("AT_RISK"), "warn");
  assert.equal(deadlineTone("DEADLINE_EXCEEDED"), "bad");
});

test("without an estimate the screen says which parts are missing", () => {
  const b = { estimate_supported: false, missing: ["Detection and confirmation", "Safety reserve"] } as MissionBudget;
  assert.equal(missingText(b), "No estimate: detection and confirmation, safety reserve not known");
  assert.equal(missingText({ ...b, estimate_supported: true }), "");
});

test("payload and workload wording", () => {
  assert.equal(payloadTone("OVER CAPACITY"), "bad");
  assert.equal(payloadTone("CAPACITY UNVERIFIED"), "warn");
  assert.equal(payloadTone("CONFIGURED (not flight-validated)"), "neutral", "configured is not shown as ok");
  assert.equal(workloadText({ search: 1, delivery: 0, relook: 1 }), "1 search, 1 re-look");
  assert.equal(workloadText({ search: 0, delivery: 0, relook: 0 }), "No work");
});

const view = (o: Partial<LaunchAreaView> = {}): LaunchAreaView => ({
  state: "AVAILABLE", holder: null, queue: [], blockers: [], landing: [],
  geometry: { horizontal_m: 10, vertical_m: 5, status: "UNVALIDATED" }, clearance_rule: "", landing_sequencing: "",
  history: [], ...o,
});

test("the launch area sentence names who has it or what is in the way", () => {
  assert.equal(areaSentence(view()), "No aircraft is in the way");
  assert.equal(areaSentence(view({ state: "CLEARANCE_PENDING", holder: { drone_id: "D1", phase: "CLEARANCE_PENDING", purpose: "START", age_s: 4, reason: null } })),
    "D1 has it (start, until it is seen clear)");
  assert.equal(areaSentence(view({ state: "BLOCKED", blockers: [{ drone_id: "D2", state: "BLOCKED", reason: "out of contact" }] })),
    "D2: out of contact");
  assert.equal(areaTone("AVAILABLE"), "ok");
  assert.equal(areaTone("UNKNOWN"), "unknown");
  assert.equal(areaTone("BLOCKED"), "bad");
});

test("safety events: newest first, only launch-area transitions", () => {
  const e = (transition: string, at: string) => ({ at, transition, drone_id: "D1", message: transition, mission_id: null });
  const out = safetyEvents([e("RESERVATION_GRANTED", "1"), e("SOMETHING_ELSE", "2"), e("RELEASED", "3")]);
  assert.deepEqual(out.map((x) => x.transition), ["RELEASED", "RESERVATION_GRANTED"]);
});

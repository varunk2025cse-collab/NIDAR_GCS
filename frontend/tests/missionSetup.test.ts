import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { BoundaryImportResult, MissionSetup } from "../src/api/types.ts";
import { decisionTone, formatHectares, importFacts, interventionLabel, modeView, startGate } from "../src/lib/missionSetup.ts";

const NOW = Date.parse("2026-12-19T10:00:00Z");

function setup(over: Partial<MissionSetup> = {}): MissionSetup {
  return {
    mission_id: "m1",
    state: "READY",
    mode: "SETUP",
    permitted_actions: ["IMPORT_BOUNDARY", "AUTO_PLAN", "EDIT_PLAN", "PREFLIGHT", "START"],
    operator_inputs: { interventions: 0, safety_actions: 0, by_category: {}, source: "timeline" },
    boundary: { present: true, imported_file: null },
    plan: { sector_count: 2, routed_sector_count: 2, assigned_sector_count: 2 },
    preflight: { ran_at: "2026-12-19T09:59:30Z", ready: true, blocking_count: 0 },
    execution_authorization: "UNAVAILABLE",
    ...over,
  } as MissionSetup;
}

const source = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");

test("start gate never opens while execution authorisation is UNAVAILABLE", () => {
  const gate = startGate(setup(), NOW);
  assert.equal(gate.available, false);
  assert.deepEqual(gate.reasons, ["Execution authorisation is UNAVAILABLE in this build: no aircraft action can be issued."]);
});

test("start gate fails closed on an unexpected authorisation value", () => {
  const gate = startGate(setup({ execution_authorization: "SOMETHING" as never }), NOW);
  assert.equal(gate.available, false);
});

test("start gate is UNKNOWN when setup has not loaded", () => {
  const gate = startGate(null, NOW);
  assert.equal(gate.available, false);
  assert.match(gate.reasons[0]!, /UNKNOWN/);
});

test("missing preflight is reported as UNKNOWN readiness", () => {
  const gate = startGate(setup({ preflight: null }), NOW);
  assert.ok(gate.reasons.some((r) => /Readiness is UNKNOWN/.test(r)));
});

test("a failing preflight blocks start with its count", () => {
  const gate = startGate(setup({ preflight: { ran_at: "2026-12-19T09:59:30Z", ready: false, blocking_count: 3 } }), NOW);
  assert.ok(gate.reasons.some((r) => /3 blocking FAIL or UNKNOWN/.test(r)));
});

test("a stale passing preflight blocks start", () => {
  const gate = startGate(setup({ preflight: { ran_at: "2026-12-19T09:50:00Z", ready: true, blocking_count: 0 } }), NOW);
  assert.ok(gate.reasons.some((r) => /out of date/.test(r)));
});

test("incomplete plan and missing boundary are listed", () => {
  const gate = startGate(setup({ boundary: { present: false, imported_file: null }, plan: { sector_count: 2, routed_sector_count: 1, assigned_sector_count: 0 } }), NOW);
  assert.ok(gate.reasons.some((r) => /No search boundary/.test(r)));
  assert.ok(gate.reasons.some((r) => /1 of 2 sectors have no search route/.test(r)));
  assert.ok(gate.reasons.some((r) => /2 of 2 sectors have no scout/.test(r)));
});

test("start is refused outside SETUP mode", () => {
  const gate = startGate(setup({ mode: "EXECUTION", state: "SEARCHING" }), NOW);
  assert.ok(gate.reasons.some((r) => /EXECUTION mode/.test(r)));
});

test("mode view shows UNKNOWN when the backend did not report a mode", () => {
  assert.equal(modeView(undefined).label, "MODE UNKNOWN");
  assert.equal(modeView("EXECUTION").label, "EXECUTION");
  assert.match(modeView("EXECUTION").detail, /ABORT and RECALL/);
});

test("intervention label comes from recorded inputs, UNKNOWN when not loaded", () => {
  assert.equal(interventionLabel(null), "UNKNOWN");
  assert.equal(interventionLabel(setup({ operator_inputs: { interventions: 1, safety_actions: 0, by_category: {}, source: "" } })), "1 intervention");
  assert.equal(interventionLabel(setup({ operator_inputs: { interventions: 3, safety_actions: 0, by_category: {}, source: "" } })), "3 interventions");
});

test("area formatting and import facts", () => {
  assert.equal(formatHectares(null), "—");
  assert.equal(formatHectares(98_765), "9.88 ha (98,765 m²)");
  const r = {
    valid: true, applied: false, filename: "area.kml", size_bytes: 1200, sha256: "a".repeat(64), format: "KML",
    boundary: [{ latitude: 1, longitude: 2 }, { latitude: 1, longitude: 3 }, { latitude: 2, longitude: 3 }],
    launch_point: null, area_m2: 50_000, crs: { input: "WGS 84 (EPSG:4326)" }, planning_crs: "WGS 84 / UTM zone 43N",
    errors: [], warnings: [], imported_at: null,
  } satisfies BoundaryImportResult;
  const facts = Object.fromEntries(importFacts(r));
  assert.equal(facts["Vertices"], "3");
  assert.equal(facts["Launch point"], "not in file");
  assert.equal(facts["Planning projection"], "WGS 84 / UTM zone 43N");
});

test("start control has no click handler and uses the execution-disabled button", () => {
  const text = source("../src/components/MissionSetup.tsx");
  const start = text.slice(text.indexOf("<ExecutionButton"), text.indexOf("</ExecutionButton>"));
  assert.match(start, /Hold to START MISSION/);
  assert.doesNotMatch(start, /onClick/);
  assert.doesNotMatch(text, /api\.startMission/);
});

test("file import validates before it applies", () => {
  const text = source("../src/components/MissionSetup.tsx");
  assert.match(text, /apply: false/);
  assert.match(text, /apply: true/);
  assert.ok(text.indexOf("apply: false") < text.indexOf("apply: true"));
});

test("Live Ops hides routine controls in EXECUTION and keeps ABORT and RECALL", () => {
  const text = source("../src/workspaces/LiveOps.tsx");
  assert.match(text, /const executing = setupQ\.data\?\.mode === "EXECUTION"/);
  assert.match(text, /\{!executing \? \([\s\S]*?Pause[\s\S]*?Resume[\s\S]*?\) : null\}/);
  assert.match(text, /Recall · RTL all/);
  assert.match(text, />\s*Abort\s*</);
  assert.match(text, /EXECUTION_MODE_REASON/);
  assert.match(text, /DecisionLogPanel/);
});

test("decision log separates future capabilities and non-live data", () => {
  const text = source("../src/components/MissionSetup.tsx");
  assert.match(text, /Not yet produced by this build/);
  assert.match(text, /x\.provenance !== "LIVE"/);
});

test("decision outcomes: only APPLIED is good, FAILED is an error", () => {
  assert.equal(decisionTone("APPLIED"), "ok");
  assert.equal(decisionTone("FAILED"), "bad");
  assert.equal(decisionTone("BLOCKED"), "warn");
  assert.equal(decisionTone("REJECTED"), "warn");
  assert.equal(decisionTone("SOMETHING_NEW"), "warn");
});

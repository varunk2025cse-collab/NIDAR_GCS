import assert from "node:assert/strict";
import test from "node:test";
import type { CheckResult, Decision, Sector, Waypoint } from "../src/api/types.ts";
import {
  allocationReason, basisWords, checkWord, countChecks, countLine, formatMetres, groupChecks, planTotals, routeFacts, sourceWords,
} from "../src/lib/planner.ts";
import { searchPathFeatures } from "../src/lib/searchPaths.ts";

const check = (c: string, status: string, drone: string | null = null): CheckResult =>
  ({ check: c, status: status as CheckResult["status"], drone, reason: null });

const sector = (code: string, o: Partial<Sector> = {}): Sector => ({
  id: `id-${code}`, mission_id: "m", sector_code: code, state: "UNASSIGNED", progress: null, progress_status: "NOT_STARTED",
  progress_observed_at: null, priority: 0, area_m2: 1000, route_length_m: null, estimated_duration_s: null, workload_basis: null,
  assigned_drone_uuid: null, search_altitude_m: 30, start_time: null, completion_time: null, blocked_reason: null, ...o,
} as Sector);

const wp = (sequence: number, lon: number, lat: number, alt: number | null = 30, speed: number | null = null): Waypoint => ({
  id: `w${sequence}`, sequence, latitude: lat, longitude: lon, relative_altitude_m: alt as number, speed_mps: speed, acceptance_radius_m: null, action: "WAYPOINT",
});

test("an unknown or unrecognised check status is never shown as a pass", () => {
  assert.equal(checkWord("UNKNOWN"), "UNKNOWN");
  assert.equal(checkWord("SOMETHING_NEW"), "UNKNOWN");
  assert.equal(checkWord(undefined), "UNKNOWN");
  assert.equal(checkWord("WARN"), "WARNING");
  assert.equal(checkWord("PASS"), "PASS");
});

test("checks are grouped, unknown names kept under 'other', and worst first", () => {
  const groups = groupChecks([
    check("SEARCH_PLAN", "PASS"), check("ROUTE_GEOMETRY", "FAIL"), check("GPS", "UNKNOWN", "D1"),
    check("MISSION_STATE", "PASS"), check("BRAND_NEW_CHECK", "WARN"),
  ]);
  assert.deepEqual(groups.map((g) => g.id), ["geometry", "fleet", "readiness", "other"]);
  assert.equal(groups[0]!.checks[0]!.check, "ROUTE_GEOMETRY");
  assert.equal(groups[0]!.counts.FAIL, 1);
  assert.equal(groups[3]!.checks[0]!.check, "BRAND_NEW_CHECK");
  assert.deepEqual(countChecks([check("A", "PASS"), check("B", "UNKNOWN")]), { PASS: 1, FAIL: 0, WARNING: 0, UNKNOWN: 1, "NOT AVAILABLE": 0 });
});

test("totals are not invented: a missing route length or duration leaves the total unknown", () => {
  const partial = planTotals([sector("S1", { route_length_m: 500 }), sector("S2")]);
  assert.equal(partial.routeLengthM, null);
  assert.deepEqual(partial.missingLength, ["S2"]);
  assert.equal(partial.longestDurationS, null);
  const full = planTotals([
    sector("S1", { route_length_m: 500, estimated_duration_s: 100, assigned_drone_uuid: "u1", workload_basis: "ESTIMATED_DURATION" }),
    sector("S2", { route_length_m: 700, estimated_duration_s: 140 }),
  ]);
  assert.equal(full.routeLengthM, 1200);
  assert.equal(full.longestDurationS, 140);
  assert.equal(full.allocated, 1);
  assert.deepEqual(full.bases, ["ESTIMATED_DURATION"]);
  assert.equal(planTotals([]).routeLengthM, null);
  assert.equal(formatMetres(null), "not calculated");
  assert.equal(formatMetres(1500), "1.50 km");
});

test("route facts come from the waypoints only; no altitude is made up", () => {
  const f = routeFacts([wp(2, 77.2, 11.2, 32, 5), wp(0, 77.0, 11.0, 30, 5), wp(1, 77.1, 11.1, 30, 5)]);
  assert.equal(f.count, 3);
  assert.deepEqual(f.start, { latitude: 11.0, longitude: 77.0 });
  assert.deepEqual(f.end, { latitude: 11.2, longitude: 77.2 });
  assert.deepEqual(f.altitude, { min: 30, max: 32 });
  assert.deepEqual(f.speeds, [5]);
  const none = routeFacts([]);
  assert.equal(none.start, null);
  assert.equal(none.altitude, null);
  assert.equal(routeFacts([wp(0, 1, 1, null)]).altitude, null);
});

test("allocation reasons are the recorded backend decisions; none recorded means none shown", () => {
  const d = (kind: string, code: string | null, reason: string): Decision => ({
    event_id: reason, mission_id: "m", occurred_at: "2026-12-22T10:00:00Z", provenance: "LIVE", kind, outcome: "APPLIED", reason,
    drone_id: "D1", sector_code: code, survivor_id: null, delivery_task_id: null, evidence: {}, confidence: null, uncertainty_m: null,
  });
  const log = [d("SECTOR_ASSIGNED", "S2", "newest"), d("ROUTE_GENERATED", "S1", "route"), d("SECTOR_ASSIGNED", "S1", "balances")];
  assert.equal(allocationReason(log, "S1")?.reason, "balances");
  assert.equal(allocationReason(log, "S9"), null);
  assert.equal(basisWords(null), "not reported");
  assert.equal(basisWords("ROUTE_LENGTH_ONLY"), "route length only");
});

test("the data source is the backend's word, never upgraded", () => {
  assert.equal(sourceWords(null), "SOURCE UNKNOWN");
  assert.equal(sourceWords("ARDUPILOT SITL"), "ARDUPILOT SITL");
  assert.equal(sourceWords("NO_AIRCRAFT_LINKED"), "NO AIRCRAFT LINKED");
});

test("keyed routes mark their start and finish and ask for direction arrows", () => {
  const fc = searchPathFeatures([[wp(1, 70.1, 10), wp(0, 70.0, 10), wp(2, 70.2, 10)]], ["sector-a"]);
  const line = fc.features.find((f) => f.geometry.type === "LineString")!;
  assert.equal(line.properties!["key"], "sector-a");
  assert.equal(line.properties!["arrows"], true);
  const ends = fc.features.filter((f) => f.properties!["end"]).map((f) => [f.properties!["end"], f.properties!["sequence"]]);
  assert.deepEqual(ends, [["start", 0], ["finish", 2]]);
  // unkeyed: unchanged shape
  const plain = searchPathFeatures([[wp(0, 70, 10), wp(1, 70.1, 10)]]);
  assert.equal(plain.features.some((f) => "end" in (f.properties ?? {}) || "arrows" in (f.properties ?? {})), false);
});

test("countLine leaves out zero counts, worst first", () => {
  assert.equal(countLine({ PASS: 7, FAIL: 2, WARNING: 0, UNKNOWN: 1, "NOT AVAILABLE": 0 }), "2 fail · 1 unknown · 7 pass");
  assert.equal(countLine({ PASS: 0, FAIL: 0, WARNING: 0, UNKNOWN: 0, "NOT AVAILABLE": 0 }), "no checks");
});

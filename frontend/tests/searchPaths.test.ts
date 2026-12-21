import assert from "node:assert/strict";
import test from "node:test";
import type { Waypoint } from "../src/api/types.ts";
import { searchPathFeatures } from "../src/lib/searchPaths.ts";

const wp = (sequence: number, longitude: number, latitude: number): Waypoint => ({
  id: `w${sequence}-${longitude}`, sequence, latitude, longitude,
  relative_altitude_m: 30, speed_mps: 5, acceptance_radius_m: 5, action: "WAYPOINT",
});

test("each sector's route is its own line: sectors are never joined", () => {
  const s1 = [wp(1, 70.001, 10), wp(0, 70.0, 10)];
  const s2 = [wp(0, 70.0, 10.001), wp(1, 70.001, 10.001)];
  const fc = searchPathFeatures([s1, s2]);
  const lines = fc.features.filter((f) => f.geometry.type === "LineString");
  assert.equal(lines.length, 2);
  // ordered by sequence within the sector
  assert.deepEqual((lines[0].geometry as GeoJSON.LineString).coordinates, [[70.0, 10], [70.001, 10]]);
  assert.equal(fc.features.filter((f) => f.geometry.type === "Point").length, 4);
});

test("a single-point path draws a point but no line; no paths draw nothing", () => {
  assert.equal(searchPathFeatures([[wp(0, 70, 10)]]).features.length, 1);
  assert.equal(searchPathFeatures([]).features.length, 0);
});

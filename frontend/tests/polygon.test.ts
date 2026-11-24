/**
 * Drawing-time boundary validation must agree with the backend's.
 *
 * The cases live in tests/fixtures/polygons.json at the repository root and
 * are also run against app/core/geo.py `polygon_problem`, so a boundary the
 * console accepts while drawing is one the backend will accept on save.
 *
 * Run: npm test   (Node's built-in runner; Node >= 22.18 strips the types)
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { areaM2, pointsOf, polygonProblem, ringFeature } from "../src/lib/polygon.ts";

interface Case {
  name: string;
  points: [number, number][];
  valid: boolean;
  problem?: string;
}

const fixture = JSON.parse(
  readFileSync(new URL("../../tests/fixtures/polygons.json", import.meta.url), "utf8"),
) as { cases: Case[] };

const toLatLng = (points: [number, number][]) => points.map(([latitude, longitude]) => ({ latitude, longitude }));

for (const c of fixture.cases) {
  test(`shared case: ${c.name}`, () => {
    const problem = polygonProblem(toLatLng(c.points));
    if (c.valid) {
      assert.equal(problem, null);
    } else {
      assert.notEqual(problem, null);
      if (c.problem) assert.match(problem!.toLowerCase(), new RegExp(c.problem));
    }
  });
}

test("fewer than three points is incomplete, not invalid geometry", () => {
  assert.match(polygonProblem(toLatLng([[12.97, 77.59], [12.97, 77.6]]))!, /at least three/i);
});

test("area of a ~1 km square is about 1 km²", () => {
  const square = toLatLng([[11.23, 77.12], [11.23, 77.1292], [11.239, 77.1292], [11.239, 77.12]]);
  const area = areaM2(square);
  assert.ok(area > 0.97e6 && area < 1.03e6, `area ${area}`);
});

test("GeoJSON round trip uses [longitude, latitude] and drops the closing point", () => {
  const ring = toLatLng([[12.97, 77.59], [12.97, 77.5955], [12.9655, 77.5955]]);
  const feature = ringFeature(ring)!;
  assert.equal(feature.geometry.type, "Polygon");
  const coords = (feature.geometry as GeoJSON.Polygon).coordinates[0]!;
  assert.deepEqual(coords[0], [77.59, 12.97]);
  assert.deepEqual(coords[coords.length - 1], coords[0]);
  assert.deepEqual(pointsOf(feature), ring);
});

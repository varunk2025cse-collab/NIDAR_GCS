/**
 * Boundary editor geometry: shapes, measurements, import and undo.
 * Coordinates here are hand-written test inputs, not mission data.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import {
  CIRCLE_SEGMENTS,
  circle,
  distanceM,
  edgeLengths,
  historyReducer,
  parseBoundary,
  perimeterM,
  rectangle,
  rectangleSize,
  toGeoJson,
  type History,
} from "../src/lib/boundary.ts";
import { areaM2, polygonProblem } from "../src/lib/polygon.ts";

const near = (a: number, b: number, tol: number) => assert.ok(Math.abs(a - b) <= tol, `${a} not within ${tol} of ${b}`);

test("distance matches a known baseline", () => {
  // One degree of latitude is about 111.2 km on this sphere.
  near(distanceM({ latitude: 12, longitude: 77 }, { latitude: 13, longitude: 77 }), 111_195, 50);
});

test("rectangle is valid, four-sided and measured", () => {
  const a = { latitude: 12.97, longitude: 77.59 };
  const b = { latitude: 12.975, longitude: 77.596 };
  const r = rectangle(a, b);
  assert.equal(r.length, 4);
  assert.equal(polygonProblem(r), null);
  const { widthM, heightM } = rectangleSize(a, b);
  near(areaM2(r), widthM * heightM, widthM * heightM * 0.01);
  near(perimeterM(r), 2 * (widthM + heightM), 1);
  assert.equal(edgeLengths(r).length, 4);
});

test("circle has the right radius, vertex count and area", () => {
  const c = { latitude: 12.97, longitude: 77.59 };
  const ring = circle(c, 300);
  assert.equal(ring.length, CIRCLE_SEGMENTS);
  for (const p of ring) near(distanceM(c, p), 300, 0.5);
  assert.equal(polygonProblem(ring), null);
  near(areaM2(ring), Math.PI * 300 ** 2, Math.PI * 300 ** 2 * 0.01);
});

test("plain coordinates import as latitude, longitude and drop a closing point", () => {
  const r = parseBoundary("12.97, 77.59\n12.97 77.60\n12.98,77.60\n12.97, 77.59");
  assert.ok("points" in r);
  assert.equal(r.points.length, 3);
  assert.deepEqual(r.points[0], { latitude: 12.97, longitude: 77.59 });
});

test("swapped plain coordinates are reported, not silently swapped", () => {
  const r = parseBoundary("77.59, 12.97\n77.60, 12.97\n77.60, 12.98");
  assert.ok("points" in r);
  // 77.59 is a valid latitude, so this cannot be detected and is taken as typed...
  const bad = parseBoundary("120.0, 12.97\n120.1, 12.97\n120.1, 12.98");
  // ...but a value outside the latitude range is refused with the reason.
  assert.ok("error" in bad && /latitude 120 is outside/.test(bad.error));
});

test("GeoJSON and KML import in longitude, latitude order", () => {
  const ring = [[77.59, 12.97], [77.6, 12.97], [77.6, 12.98], [77.59, 12.97]];
  const g = parseBoundary(JSON.stringify({ type: "Feature", geometry: { type: "Polygon", coordinates: [ring] } }));
  assert.ok("points" in g && g.source === "GeoJSON");
  assert.deepEqual(g.points[0], { latitude: 12.97, longitude: 77.59 });
  const k = parseBoundary("<Polygon><coordinates>77.59,12.97,0 77.6,12.97,0 77.6,12.98,0 77.59,12.97,0</coordinates></Polygon>");
  assert.ok("points" in k && k.source === "KML" && k.points.length === 3);
  // Round trip through the export.
  const back = parseBoundary(toGeoJson(g.points));
  assert.ok("points" in back);
  assert.deepEqual(back.points, g.points);
});

test("import refuses too few points and broken JSON", () => {
  assert.ok("error" in parseBoundary("12.97, 77.59\n12.98, 77.59"));
  assert.ok("error" in parseBoundary("{ not json"));
  assert.ok("error" in parseBoundary(""));
});

test("history undoes and redoes, and a new edit clears redo", () => {
  let h: History<number[]> = { past: [], present: [], future: [] };
  h = historyReducer(h, { kind: "set", value: [1] });
  h = historyReducer(h, { kind: "set", value: [1, 2] });
  h = historyReducer(h, { kind: "undo" });
  assert.deepEqual(h.present, [1]);
  h = historyReducer(h, { kind: "redo" });
  assert.deepEqual(h.present, [1, 2]);
  h = historyReducer(h, { kind: "undo" });
  h = historyReducer(h, { kind: "set", value: [9] });
  assert.equal(h.future.length, 0);
  // Setting the same value is not a step.
  assert.equal(historyReducer(h, { kind: "set", value: [9] }), h);
});

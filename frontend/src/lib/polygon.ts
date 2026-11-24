/**
 * Client-side polygon checks for drawing.
 *
 * These mirror the backend's rule (app/core/geo.py `polygon_problem`) so the
 * operator sees a crossing edge while drawing rather than after submitting.
 * The backend still validates; this is guidance, not the authority.
 */

import type { LatLng } from "../api/types";

const EARTH_RADIUS_M = 6_371_008.8;

function toLocal(points: LatLng[]): [number, number][] {
  const o = points[0];
  if (!o) return [];
  const cosLat = Math.cos((o.latitude * Math.PI) / 180);
  return points.map((p) => [
    ((p.longitude - o.longitude) * Math.PI * EARTH_RADIUS_M * cosLat) / 180,
    ((p.latitude - o.latitude) * Math.PI * EARTH_RADIUS_M) / 180,
  ]);
}

export function areaM2(points: LatLng[]): number {
  const pts = toLocal(points);
  if (pts.length < 3) return 0;
  let total = 0;
  for (let i = 0; i < pts.length; i += 1) {
    const [x1, y1] = pts[i]!;
    const [x2, y2] = pts[(i + 1) % pts.length]!;
    total += x1 * y2 - x2 * y1;
  }
  return Math.abs(total) / 2;
}

function orient(p: [number, number], q: [number, number], r: [number, number]): number {
  return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
}

function onSegment(p: [number, number], q: [number, number], r: [number, number]): boolean {
  return (
    Math.min(p[0], r[0]) <= q[0] && q[0] <= Math.max(p[0], r[0]) &&
    Math.min(p[1], r[1]) <= q[1] && q[1] <= Math.max(p[1], r[1])
  );
}

function crosses(a: [number, number], b: [number, number], c: [number, number], d: [number, number]): boolean {
  const o1 = orient(a, b, c);
  const o2 = orient(a, b, d);
  const o3 = orient(c, d, a);
  const o4 = orient(c, d, b);
  if (o1 && o2 && o3 && o4 && o1 > 0 !== o2 > 0 && o3 > 0 !== o4 > 0) return true;
  return (
    (o1 === 0 && onSegment(a, c, b)) ||
    (o2 === 0 && onSegment(a, d, b)) ||
    (o3 === 0 && onSegment(c, a, d)) ||
    (o4 === 0 && onSegment(c, b, d))
  );
}

/** Why the ring is unusable as a boundary, or null if it is fine. */
export function polygonProblem(input: LatLng[]): string | null {
  // An explicitly closed ring repeats its first point; that is not an edge.
  const first = input[0];
  const last = input[input.length - 1];
  const points =
    input.length > 1 && first && last && first.latitude === last.latitude && first.longitude === last.longitude
      ? input.slice(0, -1)
      : input;
  if (points.length < 3) return "Add at least three points.";
  const distinct = new Set(points.map((p) => `${p.latitude},${p.longitude}`));
  if (distinct.size < 3) return "At least three distinct points are needed.";
  const pts = toLocal(points);
  const n = pts.length;
  for (let i = 0; i < n; i += 1) {
    for (let j = i + 1; j < n; j += 1) {
      if (j === (i + 1) % n || (j + 1) % n === i) continue;
      if (crosses(pts[i]!, pts[(i + 1) % n]!, pts[j]!, pts[(j + 1) % n]!)) {
        return `Edges ${i + 1} and ${j + 1} cross. A boundary must not intersect itself.`;
      }
    }
  }
  if (areaM2(points) <= 0) return "The points are collinear; the polygon has no area.";
  return null;
}

export function ringFeature(points: LatLng[]): GeoJSON.Feature | null {
  if (points.length < 2) return null;
  const coords = points.map((p) => [p.longitude, p.latitude]);
  if (points.length >= 3) {
    return {
      type: "Feature",
      properties: {},
      geometry: { type: "Polygon", coordinates: [[...coords, coords[0]!]] },
    };
  }
  return { type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: coords } };
}

/** Polygon ring from a GeoJSON feature, without the closing point. */
export function pointsOf(feature: GeoJSON.Feature | null | undefined): LatLng[] {
  if (!feature || feature.geometry?.type !== "Polygon") return [];
  const ring = feature.geometry.coordinates[0] ?? [];
  const out = ring.map(([lon, lat]) => ({ latitude: lat!, longitude: lon! }));
  const first = out[0];
  const last = out[out.length - 1];
  if (first && last && out.length > 1 && first.latitude === last.latitude && first.longitude === last.longitude) {
    out.pop();
  }
  return out;
}

export function formatArea(m2: number): string {
  if (m2 >= 1_000_000) return `${(m2 / 1_000_000).toFixed(2)} km²`;
  if (m2 >= 10_000) return `${(m2 / 10_000).toFixed(2)} ha`;
  return `${Math.round(m2)} m²`;
}

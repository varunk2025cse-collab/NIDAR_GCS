/**
 * Geometry for the boundary editor: shapes, measurements, import and undo.
 *
 * Pure functions only, so they are unit-tested without a map. Distances use a
 * spherical Earth (the same radius as lib/polygon.ts); at search-area scale
 * the error is well under a metre per kilometre.
 */

import type { LatLng } from "../api/types";

const R = 6_371_008.8;
const rad = (d: number) => (d * Math.PI) / 180;
const deg = (r: number) => (r * 180) / Math.PI;
const round7 = (n: number) => Math.round(n * 1e7) / 1e7;

/** Shapes never exceed this many vertices; the backend accepts up to 500. */
export const CIRCLE_SEGMENTS = 48;

export function distanceM(a: LatLng, b: LatLng): number {
  const dLat = rad(b.latitude - a.latitude);
  const dLon = rad(b.longitude - a.longitude);
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a.latitude)) * Math.cos(rad(b.latitude)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(h)));
}

/** Point reached by travelling `meters` from `origin` on `bearingDeg`. */
export function destination(origin: LatLng, bearingDeg: number, meters: number): LatLng {
  const d = meters / R;
  const b = rad(bearingDeg);
  const lat1 = rad(origin.latitude);
  const lon1 = rad(origin.longitude);
  const lat2 = Math.asin(Math.sin(lat1) * Math.cos(d) + Math.cos(lat1) * Math.sin(d) * Math.cos(b));
  const lon2 = lon1 + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(lat1), Math.cos(d) - Math.sin(lat1) * Math.sin(lat2));
  return { latitude: round7(deg(lat2)), longitude: round7(((deg(lon2) + 540) % 360) - 180) };
}

/** Lengths of each edge of a closed ring, edge i running from point i to i+1. */
export function edgeLengths(points: LatLng[]): number[] {
  if (points.length < 2) return [];
  const closed = points.length >= 3;
  const n = closed ? points.length : points.length - 1;
  return Array.from({ length: n }, (_, i) => distanceM(points[i]!, points[(i + 1) % points.length]!));
}

export function perimeterM(points: LatLng[]): number {
  return edgeLengths(points).reduce((a, b) => a + b, 0);
}

export function midpoint(a: LatLng, b: LatLng): LatLng {
  return { latitude: round7((a.latitude + b.latitude) / 2), longitude: round7((a.longitude + b.longitude) / 2) };
}

/** Vertex average; good enough to measure "how far is the area" from a point. */
export function centre(points: LatLng[]): LatLng | null {
  if (points.length === 0) return null;
  return {
    latitude: points.reduce((s, p) => s + p.latitude, 0) / points.length,
    longitude: points.reduce((s, p) => s + p.longitude, 0) / points.length,
  };
}

/** Axis-aligned rectangle with opposite corners `a` and `b`, clockwise from `a`. */
export function rectangle(a: LatLng, b: LatLng): LatLng[] {
  return [
    { latitude: a.latitude, longitude: a.longitude },
    { latitude: a.latitude, longitude: b.longitude },
    { latitude: b.latitude, longitude: b.longitude },
    { latitude: b.latitude, longitude: a.longitude },
  ];
}

/** East-west and north-south extent of the rectangle a→b, in metres. */
export function rectangleSize(a: LatLng, b: LatLng): { widthM: number; heightM: number } {
  return {
    widthM: distanceM({ latitude: a.latitude, longitude: a.longitude }, { latitude: a.latitude, longitude: b.longitude }),
    heightM: distanceM({ latitude: a.latitude, longitude: a.longitude }, { latitude: b.latitude, longitude: a.longitude }),
  };
}

/** Circle of `radiusM` around `center`, as a polygon of `segments` vertices. */
export function circle(center: LatLng, radiusM: number, segments = CIRCLE_SEGMENTS): LatLng[] {
  return Array.from({ length: segments }, (_, i) => destination(center, (360 / segments) * i, radiusM));
}

export function formatDistance(m: number): string {
  if (!Number.isFinite(m)) return "--";
  if (m >= 10_000) return `${(m / 1000).toFixed(1)} km`;
  if (m >= 1000) return `${(m / 1000).toFixed(2)} km`;
  return `${Math.round(m)} m`;
}

/* -------------------------------------------------------------------------- */
/* import                                                                     */
/* -------------------------------------------------------------------------- */

export type ParseResult = { points: LatLng[]; source: string } | { error: string };

function closeless(points: LatLng[]): LatLng[] {
  const a = points[0];
  const b = points[points.length - 1];
  return points.length > 1 && a && b && a.latitude === b.latitude && a.longitude === b.longitude ? points.slice(0, -1) : points;
}

function checkRange(points: LatLng[], order: string): string | null {
  for (const [i, p] of points.entries()) {
    if (!Number.isFinite(p.latitude) || !Number.isFinite(p.longitude)) return `Point ${i + 1} is not a number.`;
    if (Math.abs(p.latitude) > 90) return `Point ${i + 1}: latitude ${p.latitude} is outside ±90. Values must be ${order}.`;
    if (Math.abs(p.longitude) > 180) return `Point ${i + 1}: longitude ${p.longitude} is outside ±180.`;
  }
  return null;
}

function fromLonLat(coords: unknown[]): LatLng[] {
  return coords.map((c) => {
    const [lon, lat] = c as [number, number];
    return { latitude: Number(lat), longitude: Number(lon) };
  });
}

function geojsonRing(value: unknown): unknown[] | null {
  if (!value || typeof value !== "object") return null;
  const o = value as Record<string, unknown>;
  if (o["type"] === "FeatureCollection" && Array.isArray(o["features"])) {
    for (const f of o["features"]) {
      const ring = geojsonRing(f);
      if (ring) return ring;
    }
    return null;
  }
  if (o["type"] === "Feature") return geojsonRing(o["geometry"]);
  const coords = o["coordinates"];
  if (o["type"] === "Polygon" && Array.isArray(coords)) return (coords[0] as unknown[]) ?? null;
  if (o["type"] === "MultiPolygon" && Array.isArray(coords)) return ((coords[0] as unknown[][])?.[0] as unknown[]) ?? null;
  return null;
}

/**
 * Read a boundary from pasted text: GeoJSON (Polygon, Feature, collection),
 * KML <coordinates> (longitude,latitude[,alt]), or plain "latitude, longitude"
 * pairs, one per line. Plain pairs are never silently swapped: a value
 * outside the latitude range is reported, not reinterpreted.
 */
export function parseBoundary(text: string): ParseResult {
  const t = text.trim();
  if (!t) return { error: "Paste coordinates, GeoJSON or KML first." };

  if (t.startsWith("{")) {
    let json: unknown;
    try {
      json = JSON.parse(t);
    } catch {
      return { error: "This looks like JSON but does not parse." };
    }
    const ring = geojsonRing(json);
    if (!ring) return { error: "No polygon found in this GeoJSON." };
    const points = closeless(fromLonLat(ring));
    const bad = checkRange(points, "[longitude, latitude] in GeoJSON");
    return bad ? { error: bad } : finish(points, "GeoJSON");
  }

  const kml = /<coordinates>([\s\S]*?)<\/coordinates>/i.exec(t);
  if (kml) {
    const tuples = kml[1]!.trim().split(/\s+/).map((s) => s.split(",").map(Number));
    const points = closeless(tuples.map(([lon, lat]) => ({ latitude: lat!, longitude: lon! })));
    const bad = checkRange(points, "longitude,latitude in KML");
    return bad ? { error: bad } : finish(points, "KML");
  }

  const pairs = t
    .split(/[\n;]+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => line.split(/[\s,]+/).filter(Boolean).map(Number));
  if (pairs.some((p) => p.length < 2)) return { error: "Each line needs a latitude and a longitude." };
  const points = closeless(pairs.map(([lat, lon]) => ({ latitude: lat!, longitude: lon! })));
  const bad = checkRange(points, "latitude, longitude");
  return bad ? { error: bad } : finish(points, "coordinates");
}

function finish(points: LatLng[], source: string): ParseResult {
  if (points.length < 3) return { error: `Found ${points.length} point(s); a boundary needs at least three.` };
  if (points.length > 500) return { error: `Found ${points.length} points; the backend accepts at most 500.` };
  return { points: points.map((p) => ({ latitude: round7(p.latitude), longitude: round7(p.longitude) })), source };
}

export function toGeoJson(points: LatLng[]): string {
  const ring = points.map((p) => [p.longitude, p.latitude]);
  if (ring.length) ring.push(ring[0]!);
  return JSON.stringify({ type: "Feature", properties: {}, geometry: { type: "Polygon", coordinates: [ring] } });
}

/* -------------------------------------------------------------------------- */
/* undo / redo                                                                */
/* -------------------------------------------------------------------------- */

export interface History<T> {
  past: T[];
  present: T;
  future: T[];
}

export type HistoryAction<T> = { kind: "set"; value: T } | { kind: "undo" } | { kind: "redo" } | { kind: "reset"; value: T };

const LIMIT = 200;

export function historyReducer<T>(h: History<T>, a: HistoryAction<T>): History<T> {
  switch (a.kind) {
    case "set":
      if (JSON.stringify(a.value) === JSON.stringify(h.present)) return h;
      return { past: [...h.past, h.present].slice(-LIMIT), present: a.value, future: [] };
    case "undo":
      if (h.past.length === 0) return h;
      return { past: h.past.slice(0, -1), present: h.past[h.past.length - 1]!, future: [h.present, ...h.future] };
    case "redo":
      if (h.future.length === 0) return h;
      return { past: [...h.past, h.present], present: h.future[0]!, future: h.future.slice(1) };
    case "reset":
      return { past: [], present: a.value, future: [] };
  }
}

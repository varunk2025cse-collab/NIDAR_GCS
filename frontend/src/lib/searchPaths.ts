// Search routes drawn on the planning map, one line per sector. Points from
// different sectors are never joined: a line between two sectors would look
// like a flight leg that no aircraft is planned to fly.
import type { Waypoint } from "../api/types";

/**
 * With `keys` (one per path, e.g. the sector id), every feature carries its
 * key so the map can emphasise one route, the line asks for direction
 * arrows, and the first and last points are marked as the route's start and
 * end. Without keys the features are as before.
 */
export function searchPathFeatures(
  paths: readonly (readonly Waypoint[])[],
  keys?: readonly string[],
): GeoJSON.FeatureCollection {
  const features: GeoJSON.Feature[] = [];
  paths.forEach((path, pathIndex) => {
    const ordered = [...path].sort((a, b) => a.sequence - b.sequence);
    const key = keys?.[pathIndex];
    const keyed = key !== undefined ? { key } : {};
    if (ordered.length >= 2) {
      features.push({
        type: "Feature",
        properties: { path: pathIndex, ...keyed, ...(key !== undefined ? { arrows: true } : {}) },
        geometry: { type: "LineString", coordinates: ordered.map((w) => [w.longitude, w.latitude]) },
      });
    }
    ordered.forEach((w, i) => {
      const end = key === undefined ? {} : i === 0 ? { end: "start" } : i === ordered.length - 1 ? { end: "finish" } : {};
      features.push({
        type: "Feature",
        properties: { path: pathIndex, sequence: w.sequence, ...keyed, ...end },
        geometry: { type: "Point", coordinates: [w.longitude, w.latitude] },
      });
    });
  });
  return { type: "FeatureCollection", features };
}

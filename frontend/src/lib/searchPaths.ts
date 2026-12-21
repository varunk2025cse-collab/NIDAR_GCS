// Search routes drawn on the planning map, one line per sector. Points from
// different sectors are never joined: a line between two sectors would look
// like a flight leg that no aircraft is planned to fly.
import type { Waypoint } from "../api/types";

export function searchPathFeatures(paths: readonly (readonly Waypoint[])[]): GeoJSON.FeatureCollection {
  const features: GeoJSON.Feature[] = [];
  paths.forEach((path, pathIndex) => {
    const ordered = [...path].sort((a, b) => a.sequence - b.sequence);
    if (ordered.length >= 2) {
      features.push({
        type: "Feature",
        properties: { path: pathIndex },
        geometry: { type: "LineString", coordinates: ordered.map((w) => [w.longitude, w.latitude]) },
      });
    }
    for (const w of ordered) {
      features.push({
        type: "Feature",
        properties: { path: pathIndex, sequence: w.sequence },
        geometry: { type: "Point", coordinates: [w.longitude, w.latitude] },
      });
    }
  });
  return { type: "FeatureCollection", features };
}

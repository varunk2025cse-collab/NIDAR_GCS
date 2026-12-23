/**
 * The tactical map, used by every map-bearing workspace.
 *
 * Rules it exists to enforce:
 *
 *  - **Only a FRESH position gets a live marker.** A normal marker reads as
 *    "it is there now". A STALE reading is drawn hollow and tagged STALE; an
 *    aircraft with no position at all is drawn only at the backend's recorded
 *    last-known point, dashed and labelled with the time it was true.
 *  - **Nothing is interpolated.** Trails are the positions actually received.
 *  - **Survivor accuracy is drawn to scale**, because the delivery aircraft is
 *    dispatched against the accuracy, not the confidence.
 *  - **One world.** World copies are never rendered, so a search area cannot
 *    appear twice and the operational picture never wraps.
 *
 * All text is drawn with HTML markers rather than symbol layers, because
 * symbol layers need a glyph server and the map must work with no network.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import maplibregl, { type Map as MlMap, type Marker } from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import type { DroneCard, LatLng, MapResponse, StaleDrone, Waypoint } from "../api/types";
import { Icon } from "../components/common/Icon";
import { circle, distanceM, edgeLengths, formatDistance, midpoint, rectangle, rectangleSize } from "../lib/boundary";
import { areaM2, formatArea, ringFeature } from "../lib/polygon";
import { searchPathFeatures } from "../lib/searchPaths";
import { BASEMAPS, buildStyle, chosenBasemap, defaultBasemap, rememberBasemap, type BasemapId } from "./basemaps";
import { EMPTY_FC, bounds, circlePolygon } from "./geo";

const SRC = {
  searchArea: "gcs-search-area",
  geofence: "gcs-geofence",
  sectors: "gcs-sectors",
  trails: "gcs-trails",
  routes: "gcs-routes",
  accuracy: "gcs-accuracy",
  waypoints: "gcs-waypoints",
  draft: "gcs-draft",
  preview: "gcs-draft-preview",
} as const;

export type LayerId =
  | "area"
  | "sectors"
  | "geofence"
  | "survivors"
  | "trails"
  | "routes"
  | "waypoints"
  | "aircraft"
  | "launch"
  | "labels";

/** Layers the planner lists, in its own words. */
const PLAN_TOGGLES: { id: LayerId; label: string; title: string }[] = [
  { id: "area", label: "Search boundary", title: "The mission's saved search boundary" },
  { id: "sectors", label: "Sectors", title: "Search sectors cut by the backend" },
  { id: "waypoints", label: "Search routes", title: "Backend lawnmower routes, with direction arrows" },
  { id: "aircraft", label: "Aircraft", title: "Aircraft drawn only at positions they reported" },
  { id: "launch", label: "Launch point", title: "The mission's launch point" },
  { id: "geofence", label: "Geofence", title: "Attached geofences: inclusion (stay inside) and exclusion (restricted)" },
  { id: "labels", label: "Labels", title: "Text labels on the map; crowded labels are hidden, never drawn over each other" },
];

/** What the planner selects on the map. */
export type PlanPick =
  | { kind: "area" }
  | { kind: "sector"; id: string }
  | { kind: "route"; id: string }
  | null;

/**
 * Planner mode. Present only on the mission planner; every other map ignores it.
 */
export interface PlanOverlay {
  /** Sector ids whose outline and route are emphasised. */
  highlight: readonly string[];
  /** The search boundary is the selected object. */
  areaSelected: boolean;
  /** Sector id of each entry of `waypointPaths`, in the same order. */
  pathKeys: readonly string[];
  /** Layers that have real data; the others are not listed. */
  available: Partial<Record<LayerId, boolean>>;
  onPick: (pick: PlanPick) => void;
}

const LAYER_TOGGLES: { id: LayerId; label: string; title: string }[] = [
  { id: "sectors", label: "Sectors", title: "Search sectors and their measured coverage" },
  { id: "geofence", label: "Geofence", title: "Mission geofence. The autopilot enforces it onboard only when its fence is enabled and uploaded." },
  { id: "survivors", label: "Survivors", title: "Survivor positions and to-scale accuracy rings" },
  { id: "trails", label: "Trails", title: "Flown path, from received positions only" },
  { id: "routes", label: "Deliveries", title: "Planned delivery routes and target points" },
  { id: "waypoints", label: "Waypoints", title: "Planned search paths: every sector, or only the sector under review" },
  { id: "labels", label: "Labels", title: "Text labels on the map" },
];

const LAYERS_FOR: Record<LayerId, string[]> = {
  area: ["search-area-fill", "search-area-line", "area-sel"],
  sectors: ["sector-fill", "sector-line", "sector-sel"],
  geofence: ["geofence-line", "geofence-fill"],
  survivors: ["accuracy-fill", "accuracy-line"],
  trails: ["trail-line"],
  routes: ["route-line"],
  waypoints: ["wp-line", "wp-point", "wp-arrow", "wp-end"],
  aircraft: [],
  launch: [],
  labels: [],
};

/**
 * Map colours. "dark" is for imagery and the dark grid; "light" for the plain
 * light surface (light theme, no imagery). Meaning never changes with the
 * palette, only contrast.
 */
interface MapPalette {
  bg: string;
  area: string;
  sector: { completed: string; progress: string; blocked: string; assigned: string; other: string };
  sectorFill: number;
  fence: string;
  exclusion: string;
  accuracy: string;
  delivery: string;
  scout: string;
  wp: string;
  wpPoint: string;
  wpStroke: string;
  start: string;
  startStroke: string;
  finish: string;
  finishStroke: string;
  select: string;
  routeHi: string;
  routeLo: string;
  preview: string;
  arrow: "wp-arrow" | "wp-arrow-dark";
}

const DARK_MAP: MapPalette = {
  bg: "#060a10",
  area: "#4cc2ff",
  sector: { completed: "#3fb68b", progress: "#e0a43a", blocked: "#e5534b", assigned: "#4cc2ff", other: "#7d8fa9" },
  sectorFill: 0.12,
  fence: "#f0883e",
  exclusion: "#e5534b",
  accuracy: "#e0a43a",
  delivery: "#b392f0",
  scout: "#4cc2ff",
  wp: "#d6e2f0",
  wpPoint: "#d6e2f0",
  wpStroke: "#0b1220",
  start: "#3fb68b",
  startStroke: "#0b1220",
  finish: "#0b1220",
  finishStroke: "#ffffff",
  select: "#ffffff",
  routeHi: "#4cc2ff",
  routeLo: "#d6e2f0",
  preview: "#e6edf6",
  arrow: "wp-arrow",
};

const LIGHT_MAP: MapPalette = {
  bg: "#eaeff5",
  area: "#2563eb",
  sector: { completed: "#15803d", progress: "#b45309", blocked: "#dc2626", assigned: "#2563eb", other: "#64748b" },
  sectorFill: 0.1,
  fence: "#ea580c",
  exclusion: "#dc2626",
  accuracy: "#b45309",
  delivery: "#7c3aed",
  scout: "#2563eb",
  wp: "#475569",
  wpPoint: "#ffffff",
  wpStroke: "#334155",
  start: "#16a34a",
  startStroke: "#ffffff",
  finish: "#ffffff",
  finishStroke: "#111827",
  select: "#111827",
  routeHi: "#2563eb",
  routeLo: "#94a3b8",
  preview: "#334155",
  arrow: "wp-arrow-dark",
};

function sectorColour(p: MapPalette): maplibregl.ExpressionSpecification {
  return [
    "match",
    ["get", "state"],
    "COMPLETED", p.sector.completed,
    "IN_PROGRESS", p.sector.progress,
    "BLOCKED", p.sector.blocked,
    "ABORTED", p.sector.blocked,
    "ASSIGNED", p.sector.assigned,
    p.sector.other,
  ] as unknown as maplibregl.ExpressionSpecification;
}

/** Colour every themed layer; safe to call again whenever the surface changes. */
function applyPalette(map: MlMap, p: MapPalette): void {
  const paint = (layer: string, prop: string, value: unknown) => {
    if (map.getLayer(layer)) map.setPaintProperty(layer, prop, value);
  };
  paint("background", "background-color", p.bg);
  paint("search-area-fill", "fill-color", p.area);
  paint("search-area-line", "line-color", p.area);
  paint("sector-fill", "fill-color", sectorColour(p));
  paint("sector-fill", "fill-opacity", p.sectorFill);
  paint("sector-line", "line-color", sectorColour(p));
  paint("sector-sel", "line-color", p.select);
  paint("area-sel", "line-color", p.select);
  paint("geofence-fill", "fill-color", p.exclusion);
  paint("geofence-line", "line-color", ["match", ["get", "fence_type"], "EXCLUSION", p.exclusion, p.fence]);
  paint("accuracy-fill", "fill-color", p.accuracy);
  paint("accuracy-line", "line-color", p.accuracy);
  paint("route-line", "line-color", p.delivery);
  paint("trail-line", "line-color", ["match", ["get", "role"], "DELIVERY", p.delivery, p.scout]);
  paint("wp-line", "line-color", p.wp);
  paint("wp-point", "circle-color", p.wpPoint);
  paint("wp-point", "circle-stroke-color", p.wpStroke);
  paint("wp-end", "circle-color", ["match", ["get", "end"], "start", p.start, p.finish]);
  paint("wp-end", "circle-stroke-color", ["match", ["get", "end"], "start", p.startStroke, p.finishStroke]);
  paint("draft-preview-fill", "fill-color", p.area);
  paint("draft-preview-line", "line-color", p.preview);
  if (map.getLayer("wp-arrow")) map.setLayoutProperty("wp-arrow", "icon-image", p.arrow);
}

/** Small chevrons for route direction, drawn locally (no sprite server). */
function ensureArrowImage(map: MlMap): void {
  drawChevron(map, "wp-arrow", "rgba(6, 10, 16, 0.85)", "#ffffff");
  drawChevron(map, "wp-arrow-dark", "rgba(255, 255, 255, 0.95)", "#1f2937");
}

function drawChevron(map: MlMap, name: string, outline: string, fill: string): void {
  if (map.hasImage(name)) return;
  const size = 24;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.lineWidth = 3.2;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.strokeStyle = outline;
  const chevron = () => {
    ctx.beginPath();
    ctx.moveTo(8, 6);
    ctx.lineTo(16, 12);
    ctx.lineTo(8, 18);
    ctx.stroke();
  };
  chevron();
  ctx.lineWidth = 1.8;
  ctx.strokeStyle = fill;
  chevron();
  map.addImage(name, ctx.getImageData(0, 0, size, size), { pixelRatio: 2 });
}

/**
 * Set once a map finds no cached tiles for the area, so every map opened later
 * in this session starts on the coordinate grid instead of repeating the miss.
 *
 * Offline first: a missing cache never silently switches the map to imagery
 * streamed from the Internet. The operator chooses online imagery explicitly,
 * and while it is shown it is labelled as online (audit UX-08).
 */
let localCacheMissing = false;

function initialBasemap(): BasemapId {
  const chosen = chosenBasemap();
  if (chosen) return chosen;
  const id = defaultBasemap();
  return id === "local" && localCacheMissing ? "none" : id;
}

const ACTIVE_SURVIVOR = ["CONFIRMED", "PENDING_DELIVERY", "ASSIGNED", "DELIVERY_IN_PROGRESS"];
const HIDDEN_SURVIVOR = ["DUPLICATE", "REJECTED", "CANCELLED"];

/** Expression filters (not legacy syntax) that match nothing / everything. */
const MATCH_NONE = ["==", ["literal", 1], ["literal", 0]] as unknown as maplibregl.FilterSpecification;
const MATCH_ALL = ["==", ["literal", 1], ["literal", 1]] as unknown as maplibregl.FilterSpecification;

function installLayers(map: MlMap): void {
  for (const id of Object.values(SRC)) {
    if (!map.getSource(id)) map.addSource(id, { type: "geojson", data: EMPTY_FC });
  }
  const sectorColourDark = sectorColour(DARK_MAP);

  map.addLayer({ id: "search-area-fill", type: "fill", source: SRC.searchArea, paint: { "fill-color": "#4cc2ff", "fill-opacity": 0.05 } });
  map.addLayer({ id: "search-area-line", type: "line", source: SRC.searchArea, paint: { "line-color": "#4cc2ff", "line-width": 1.6, "line-dasharray": [3, 2] } });
  map.addLayer({ id: "sector-fill", type: "fill", source: SRC.sectors, paint: { "fill-color": sectorColourDark, "fill-opacity": 0.12 } });
  map.addLayer({ id: "sector-line", type: "line", source: SRC.sectors, paint: { "line-color": sectorColourDark, "line-width": 1.2 } });
  // Planner selection; filtered to nothing until something is selected.
  map.addLayer({ id: "sector-sel", type: "line", source: SRC.sectors, filter: MATCH_NONE, paint: { "line-color": "#ffffff", "line-width": 3 } });
  map.addLayer({ id: "area-sel", type: "line", source: SRC.searchArea, filter: MATCH_NONE, paint: { "line-color": "#ffffff", "line-width": 3 } });
  map.addLayer({
    id: "geofence-fill",
    type: "fill",
    source: SRC.geofence,
    filter: ["==", ["get", "fence_type"], "EXCLUSION"],
    paint: { "fill-color": "#e5534b", "fill-opacity": 0.08 },
  });
  map.addLayer({
    id: "geofence-line",
    type: "line",
    source: SRC.geofence,
    paint: {
      "line-color": ["match", ["get", "fence_type"], "EXCLUSION", "#e5534b", "#f0883e"],
      "line-width": 2,
      "line-dasharray": [2, 1.5],
    },
  });
  map.addLayer({ id: "accuracy-fill", type: "fill", source: SRC.accuracy, paint: { "fill-color": "#e0a43a", "fill-opacity": 0.1 } });
  map.addLayer({ id: "accuracy-line", type: "line", source: SRC.accuracy, paint: { "line-color": "#e0a43a", "line-width": 1, "line-opacity": 0.7 } });
  map.addLayer({ id: "route-line", type: "line", source: SRC.routes, paint: { "line-color": "#b392f0", "line-width": 1.8, "line-dasharray": [2, 2] } });
  map.addLayer({
    id: "trail-line",
    type: "line",
    source: SRC.trails,
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": ["match", ["get", "role"], "DELIVERY", "#b392f0", "#4cc2ff"], "line-width": 2, "line-opacity": 0.85 },
  });
  map.addLayer({
    id: "wp-line",
    type: "line",
    source: SRC.waypoints,
    filter: ["==", ["geometry-type"], "LineString"],
    paint: { "line-color": "#d6e2f0", "line-width": 1.2, "line-opacity": 0.75, "line-dasharray": [1, 1.4] },
  });
  map.addLayer({
    id: "wp-point",
    type: "circle",
    source: SRC.waypoints,
    filter: ["==", ["geometry-type"], "Point"],
    paint: { "circle-radius": 2.6, "circle-color": "#d6e2f0", "circle-stroke-color": "#0b1220", "circle-stroke-width": 1 },
  });
  // Direction and ends of keyed (planner) routes only.
  ensureArrowImage(map);
  map.addLayer({
    id: "wp-arrow",
    type: "symbol",
    source: SRC.waypoints,
    filter: ["all", ["==", ["geometry-type"], "LineString"], ["==", ["get", "arrows"], true]],
    layout: {
      "symbol-placement": "line",
      "symbol-spacing": 80,
      "icon-image": "wp-arrow",
      "icon-allow-overlap": true,
      "icon-ignore-placement": true,
      "icon-rotation-alignment": "map",
    },
  });
  map.addLayer({
    id: "wp-end",
    type: "circle",
    source: SRC.waypoints,
    filter: ["all", ["==", ["geometry-type"], "Point"], ["has", "end"]],
    paint: {
      "circle-radius": 5,
      "circle-color": ["match", ["get", "end"], "start", "#3fb68b", "#0b1220"],
      "circle-stroke-color": ["match", ["get", "end"], "start", "#0b1220", "#ffffff"],
      "circle-stroke-width": 2,
    },
  });
  map.addLayer({ id: "draft-fill", type: "fill", source: SRC.draft, paint: { "fill-color": ["get", "colour"], "fill-opacity": 0.14 } });
  map.addLayer({ id: "draft-line", type: "line", source: SRC.draft, paint: { "line-color": ["get", "colour"], "line-width": 2.2 } });
  map.addLayer({
    id: "draft-preview-fill",
    type: "fill",
    source: SRC.preview,
    filter: ["==", ["geometry-type"], "Polygon"],
    paint: { "fill-color": "#4cc2ff", "fill-opacity": 0.1 },
  });
  map.addLayer({
    id: "draft-preview-line",
    type: "line",
    source: SRC.preview,
    paint: { "line-color": "#e6edf6", "line-width": 1.4, "line-dasharray": [2, 2] },
  });
}

function setData(map: MlMap, id: string, data: GeoJSON.FeatureCollection | GeoJSON.Feature | null) {
  const source = map.getSource(id);
  if (source && "setData" in source) (source as maplibregl.GeoJSONSource).setData(data ?? EMPTY_FC);
}

function centroid(geometry: GeoJSON.Geometry): [number, number] | null {
  const ring =
    geometry.type === "Polygon" ? geometry.coordinates[0] : geometry.type === "MultiPolygon" ? geometry.coordinates[0]?.[0] : null;
  if (!ring || ring.length === 0) return null;
  const pts = ring.length > 1 ? ring.slice(0, -1) : ring;
  let lon = 0;
  let lat = 0;
  for (const p of pts) {
    lon += p[0] ?? 0;
    lat += p[1] ?? 0;
  }
  return [lon / pts.length, lat / pts.length];
}

const AIRCRAFT_GLYPH =
  '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4 20l8-5 8 5z"/></svg>';
const SURVIVOR_GLYPH =
  '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="7" r="3"/><path d="M5 21v-1a7 7 0 0 1 14 0v1"/></svg>';
const HOME_GLYPH =
  '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 11 12 4l9 7"/><path d="M5 10v10h14V10"/></svg>';
const PACKAGE_GLYPH =
  '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 8 12 3 3 8l9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/></svg>';

function el(tag: string, className: string, text?: string): HTMLElement {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function hhmmss(iso: string | null | undefined): string {
  if (!iso) return "--";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "--" : d.toLocaleTimeString([], { hour12: false });
}

export type DrawTool = "polygon" | "rectangle" | "circle";

/** Above this many points the editor hides edge handles and point numbers. */
const DENSE = 24;

export interface DraftPolygon {
  points: LatLng[];
  kind: "area" | "fence";
  editable: boolean;
  onChange: (points: LatLng[]) => void;
  /** polygon: each click adds a vertex. rectangle/circle: two clicks make the shape. */
  tool?: DrawTool;
  /** Called after a rectangle or circle is placed, so the editor can return to vertex editing. */
  onShapeDone?: () => void;
}

/**
 * Rubber-band preview and cursor readout while drawing. Reads only its
 * arguments, so the map's once-registered mouse handlers can call it.
 */
function drawPreview(
  map: MlMap,
  d: DraftPolygon | null,
  anchor: LatLng | null,
  cursor: LatLng | null,
  pixel: { x: number; y: number } | null,
  readout: HTMLDivElement | null,
): void {
  const show = (text: string | null) => {
    if (!readout) return;
    readout.hidden = !text || !pixel;
    if (text && pixel) {
      readout.textContent = text;
      readout.style.transform = `translate(${Math.round(pixel.x + 16)}px, ${Math.round(pixel.y + 16)}px)`;
    }
  };
  if (!d || !d.editable || !cursor) {
    setData(map, SRC.preview, null);
    show(null);
    return;
  }
  const line = (pts: LatLng[]): GeoJSON.Feature => ({
    type: "Feature",
    properties: {},
    geometry: { type: "LineString", coordinates: pts.map((q) => [q.longitude, q.latitude]) },
  });
  const tool = d.tool ?? "polygon";
  if (tool === "polygon") {
    const last = d.points[d.points.length - 1];
    if (!last) {
      setData(map, SRC.preview, null);
      show("Click to place the first point");
      return;
    }
    const first = d.points[0]!;
    setData(map, SRC.preview, line(d.points.length >= 2 ? [last, cursor, first] : [last, cursor]));
    const area = d.points.length >= 2 ? ` · area ≈${formatArea(areaM2([...d.points, cursor]))}` : "";
    show(`${formatDistance(distanceM(last, cursor))} from point ${d.points.length}${area}`);
    return;
  }
  if (!anchor) {
    setData(map, SRC.preview, null);
    show(tool === "rectangle" ? "Click the first corner" : "Click the centre of the circle");
    return;
  }
  if (tool === "rectangle") {
    setData(map, SRC.preview, ringFeature(rectangle(anchor, cursor)));
    const { widthM, heightM } = rectangleSize(anchor, cursor);
    show(`${formatDistance(widthM)} × ${formatDistance(heightM)} · ${formatArea(widthM * heightM)}`);
    return;
  }
  const radius = distanceM(anchor, cursor);
  setData(map, SRC.preview, {
    type: "FeatureCollection",
    features: [ringFeature(circle(anchor, Math.max(radius, 0.5)))!, line([anchor, cursor])],
  });
  show(`radius ${formatDistance(radius)} · ${formatArea(Math.PI * radius * radius)}`);
}

export interface MapFocus {
  latitude: number;
  longitude: number;
  zoom: number;
  key: number;
}

interface TacticalMapProps {
  mapData: MapResponse | null;
  fleet: DroneCard[];
  variant?: "full" | "panel" | "preview";
  selectedDrone?: string | null;
  onSelectDrone?: (droneId: string) => void;
  selectedSurvivorId?: string | null;
  onSelectSurvivor?: (survivorId: string) => void;
  waypoints?: Waypoint[] | null;
  /** Several routes, one per sector; each is drawn as its own line. */
  waypointPaths?: Waypoint[][] | null;
  draft?: DraftPolygon | null;
  /** Change to re-fit the view to the mission geometry. */
  fitKey?: string | number;
  focus?: MapFocus | null;
  /** Rendered over the map when there is nothing to show. */
  emptyState?: ReactNode;
  /** Extra overlays (drawers, legends) rendered inside the map frame. */
  children?: ReactNode;
  hideLayers?: LayerId[];
  /** Width (px) of an overlay on the right edge; fitting keeps geometry clear of it. */
  insetRight?: number;
  /** Width (px) of an overlay on the left edge, e.g. a floating panel. */
  insetLeft?: number;
  /** When set, a map click picks a point instead of editing the draft. */
  onPick?: ((point: LatLng) => void) | null;
  /** Mission planner mode: selection, route direction, only-real-layers menu. */
  plan?: PlanOverlay | null;
}

export function TacticalMap({
  mapData,
  fleet,
  variant = "full",
  selectedDrone = null,
  onSelectDrone,
  selectedSurvivorId = null,
  onSelectSurvivor,
  waypoints = null,
  waypointPaths = null,
  draft = null,
  fitKey,
  focus = null,
  emptyState,
  children,
  hideLayers = [],
  onPick = null,
  insetRight = 0,
  insetLeft = 0,
  plan = null,
}: TacticalMapProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<MlMap | null>(null);
  const droneMarkers = useRef<Marker[]>([]);
  const overlayMarkers = useRef<Marker[]>([]);
  const vertexMarkers = useRef<Marker[]>([]);
  const basemapTileLoaded = useRef(false);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const selectDroneRef = useRef(onSelectDrone);
  selectDroneRef.current = onSelectDrone;
  const selectSurvivorRef = useRef(onSelectSurvivor);
  selectSurvivorRef.current = onSelectSurvivor;
  const pickRef = useRef(onPick);
  pickRef.current = onPick;
  const planRef = useRef(plan);
  planRef.current = plan;
  const coordRef = useRef<HTMLDivElement | null>(null);
  const declutterRef = useRef<() => void>(() => undefined);
  /** First click of a rectangle or circle, until the second click places it. */
  const shapeAnchor = useRef<LatLng | null>(null);
  const readoutRef = useRef<HTMLDivElement | null>(null);
  /** The view on screen is the fitted one, not one the operator moved to. */
  const viewFitted = useRef(false);
  const refit = useRef<() => void>(() => undefined);

  const [basemap, setBasemap] = useState<BasemapId>(initialBasemap);
  // An operator's own basemap choice is never overridden by the fallback below.
  const userPickedBasemap = useRef(chosenBasemap() !== null);
  // 0 until a style has loaded, then a new number for every style.load. A
  // number, not a flag: a style object can load inside setStyle(), so the
  // "not ready" and "ready" updates are batched together, and a flag would
  // end where it began. The effects below would then not redraw the rebuilt
  // style (palette, routes, labels).
  const [styleReady, setStyleReady] = useState(0);
  const styleGen = useRef(0);
  // False from a basemap switch until its style.load: effects of the render
  // that switched still see styleReady true, and writing to a style that is
  // being replaced throws.
  const styleLive = useRef(false);
  const [styleError, setStyleError] = useState(false);
  const [tileError, setTileError] = useState(false);
  const [online, setOnline] = useState(() => navigator.onLine);
  const [follow, setFollow] = useState(false);
  const [layerMenu, setLayerMenu] = useState(false);
  // The plain map surface follows the console theme; imagery keeps the dark palette.
  const [lightTheme, setLightTheme] = useState(() => document.documentElement.dataset["theme"] === "light");
  useEffect(() => {
    const root = document.documentElement;
    const watch = new MutationObserver(() => setLightTheme(root.dataset["theme"] === "light"));
    watch.observe(root, { attributes: true, attributeFilter: ["data-theme", "data-look"] });
    return () => watch.disconnect();
  }, []);
  const [liveNoteHidden, setLiveNoteHidden] = useState(false);
  const [layers, setLayers] = useState<Record<LayerId, boolean>>({
    area: true,
    aircraft: true,
    launch: true,
    sectors: true,
    geofence: true,
    survivors: true,
    trails: true,
    routes: true,
    waypoints: true,
    labels: true,
  });

  useEffect(() => {
    const up = () => setOnline(true);
    const down = () => setOnline(false);
    window.addEventListener("online", up);
    window.addEventListener("offline", down);
    return () => {
      window.removeEventListener("online", up);
      window.removeEventListener("offline", down);
    };
  }, []);

  const lightSurface = lightTheme && (basemap === "none" || tileError || (BASEMAPS[basemap].requiresInternet && !online));
  const palette = lightSurface ? LIGHT_MAP : DARK_MAP;
  const paletteRef = useRef(palette);
  paletteRef.current = palette;

  /* --- create the map once --------------------------------------------- */
  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;
    const map = new maplibregl.Map({
      container: containerRef.current,
      style: buildStyle(basemap),
      center: [78.5, 20.5],
      zoom: 3.5,
      minZoom: 2,
      maxZoom: 20,
      renderWorldCopies: false,
      attributionControl: { compact: true },
      localIdeographFontFamily: false,
      interactive: variant !== "preview",
    });
    mapRef.current = map;
    if (variant === "full" || planRef.current) map.addControl(new maplibregl.NavigationControl({ visualizePitch: false }), "bottom-right");
    map.addControl(new maplibregl.ScaleControl({ maxWidth: 110, unit: "metric" }), "bottom-left");

    map.on("style.load", () => {
      installLayers(map);
      styleLive.current = true;
      setStyleError(false);
      setStyleReady(++styleGen.current);
    });
    map.on("error", (event) => {
      const sourceId = (event as unknown as { sourceId?: string }).sourceId;
      if (sourceId === "basemap") setTileError(true);
      else setStyleError(true);
    });
    // MapLibre treats a 404 tile as empty and raises no error, and 404 is
    // exactly what an uncached area returns. Imagery is judged by what
    // arrived; polled because after a run of 404s MapLibre emits nothing more.
    map.on("data", (event) => {
      const e = event as unknown as { sourceId?: string; tile?: unknown };
      if (e.sourceId === "basemap" && e.tile) {
        basemapTileLoaded.current = true;
        setTileError(false);
      }
    });
    const basemapCheck = window.setInterval(() => {
      if (map.getSource("basemap") && map.isSourceLoaded("basemap") && !basemapTileLoaded.current) setTileError(true);
    }, 2000);

    map.on("click", (event) => {
      if (pickRef.current) {
        pickRef.current({ latitude: round7(event.lngLat.lat), longitude: round7(event.lngLat.lng) });
        return;
      }
      const d = draftRef.current;
      if (!d || !d.editable) {
        const plan = planRef.current;
        if (plan) plan.onPick(planPickAt(map, event.point));
        return;
      }
      const point = { latitude: round7(event.lngLat.lat), longitude: round7(event.lngLat.lng) };
      const tool = d.tool ?? "polygon";
      if (tool === "polygon") {
        d.onChange([...d.points, point]);
        return;
      }
      const anchor = shapeAnchor.current;
      if (!anchor) {
        shapeAnchor.current = point;
        drawPreview(map, d, point, point, { x: event.point.x, y: event.point.y }, readoutRef.current);
        return;
      }
      if (tool === "circle" && distanceM(anchor, point) < 1) return;
      shapeAnchor.current = null;
      drawPreview(map, null, null, null, null, readoutRef.current);
      d.onChange(tool === "rectangle" ? rectangle(anchor, point) : circle(anchor, distanceM(anchor, point)));
      d.onShapeDone?.();
    });
    map.on("mousemove", (event) => {
      const coord = coordRef.current;
      if (coord) coord.textContent = `${event.lngLat.lat.toFixed(6)}, ${event.lngLat.lng.toFixed(6)}`;
      const d = draftRef.current;
      if (planRef.current && !d?.editable && !pickRef.current) {
        map.getCanvas().style.cursor = planPickAt(map, event.point) ? "pointer" : "";
      }
      if (!d?.editable) return;
      drawPreview(
        map,
        d,
        shapeAnchor.current,
        { latitude: event.lngLat.lat, longitude: event.lngLat.lng },
        { x: event.point.x, y: event.point.y },
        readoutRef.current,
      );
    });
    map.getCanvas().addEventListener("mouseleave", () => {
      drawPreview(map, null, null, null, null, readoutRef.current);
      if (coordRef.current) coordRef.current.textContent = "";
    });
    map.on("moveend", () => declutterRef.current());

    map.on("movestart", (e) => {
      if ("originalEvent" in e && e.originalEvent) viewFitted.current = false; // moved by hand
    });
    const resize = new ResizeObserver(() => {
      map.resize();
      // The panels around the map fill in after it opens; keep the whole
      // mission in view then, unless the operator chose their own view.
      if (viewFitted.current && !draftRef.current) refit.current();
    });
    resize.observe(containerRef.current);

    return () => {
      resize.disconnect();
      window.clearInterval(basemapCheck);
      for (const list of [droneMarkers, overlayMarkers, vertexMarkers]) {
        for (const m of list.current) m.remove();
        list.current = [];
      }
      map.remove();
      mapRef.current = null;
      setStyleReady(0);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* --- basemap switching ------------------------------------------------ */
  const firstStyle = useRef(true);
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    if (firstStyle.current) {
      firstStyle.current = false;
      return;
    }
    styleLive.current = false;
    setStyleReady(0);
    setStyleError(false);
    setTileError(false);
    basemapTileLoaded.current = false;
    // diff: false. A diffed style keeps no layer the basemap style does not
    // name, so every overlay would be dropped, and no style.load would follow
    // to put them back. A full rebuild fires style.load, which reinstalls them.
    map.setStyle(buildStyle(basemap), { diff: false });
  }, [basemap]);

  /* --- layer visibility -------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    for (const [id, visible] of Object.entries(layers) as [LayerId, boolean][]) {
      for (const layerId of LAYERS_FOR[id]) {
        if (map.getLayer(layerId)) {
          map.setLayoutProperty(layerId, "visibility", visible && !hideLayers.includes(id) ? "visible" : "none");
        }
      }
    }
  }, [layers, styleReady, hideLayers]);

  /* --- mission geometry -------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    setData(map, SRC.searchArea, mapData?.search_area ?? null);
    setData(map, SRC.geofence, mapData?.geofences ?? null);
    setData(map, SRC.sectors, mapData?.sectors ?? null);
    setData(map, SRC.trails, mapData?.trails ?? null);
    setData(map, SRC.routes, mapData?.delivery_routes ?? null);
    const rings: GeoJSON.Feature[] = [];
    for (const feature of mapData?.survivors.features ?? []) {
      if (feature.geometry?.type !== "Point") continue;
      const props = (feature.properties ?? {}) as Record<string, unknown>;
      if (HIDDEN_SURVIVOR.includes(String(props["state"]))) continue;
      const accuracy = props["accuracy_m"] ?? props["location_accuracy_m"];
      if (typeof accuracy === "number" && accuracy > 0) {
        const [lon, lat] = feature.geometry.coordinates as [number, number];
        rings.push(circlePolygon(lon, lat, accuracy));
      }
    }
    setData(map, SRC.accuracy, { type: "FeatureCollection", features: rings });
  }, [mapData, styleReady]);

  /* --- waypoints --------------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    const paths = (waypointPaths ?? (waypoints ? [waypoints] : [])).filter((p) => p.length > 0);
    const keys = plan && waypointPaths ? plan.pathKeys.filter((_, i) => (waypointPaths[i]?.length ?? 0) > 0) : undefined;
    setData(map, SRC.waypoints, paths.length ? searchPathFeatures(paths, keys) : null);
  }, [waypoints, waypointPaths, styleReady, plan?.pathKeys]); // eslint-disable-line react-hooks/exhaustive-deps

  /* --- planner emphasis ---------------------------------------------------- */
  const highlightKey = plan ? `${plan.highlight.join(",")}|${plan.areaSelected}` : "";
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    applyPalette(map, palette);
    if (!plan) return;
    const ids = ["literal", [...plan.highlight]];
    const on = ["in", ["get", "key"], ids];
    const any = plan.highlight.length > 0;
    map.setFilter("sector-sel", any ? (["in", ["get", "id"], ids] as unknown as maplibregl.FilterSpecification) : MATCH_NONE);
    map.setFilter("area-sel", plan.areaSelected ? MATCH_ALL : MATCH_NONE);
    const pick = <T,>(hi: T, lo: T, base: T) => (any ? ["case", on, hi, lo] : base) as unknown as maplibregl.ExpressionSpecification;
    map.setPaintProperty("wp-line", "line-color", pick(palette.routeHi, palette.routeLo, palette.wp));
    map.setPaintProperty("wp-line", "line-width", pick(2.6, 1.1, 1.3));
    map.setPaintProperty("wp-line", "line-opacity", pick(1, 0.3, 0.8));
    map.setPaintProperty("wp-point", "circle-opacity", pick(1, 0.25, 1));
    map.setPaintProperty("wp-point", "circle-stroke-opacity", pick(1, 0.25, 1));
    map.setPaintProperty("wp-arrow", "icon-opacity", pick(1, 0.25, 0.9));
    map.setPaintProperty("wp-end", "circle-opacity", pick(1, 0.3, 1));
    map.setPaintProperty("wp-end", "circle-stroke-opacity", pick(1, 0.3, 1));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [highlightKey, styleReady, Boolean(plan), palette]);

  /* --- draft polygon and its draggable vertices --------------------------- */
  const draftKey = draft ? JSON.stringify([draft.points, draft.kind, draft.editable]) : "";
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    for (const m of vertexMarkers.current) m.remove();
    vertexMarkers.current = [];
    const d = draftRef.current;
    if (!d) {
      setData(map, SRC.draft, null);
      drawPreview(map, null, null, null, null, readoutRef.current);
      map.getCanvas().style.cursor = "";
      map.doubleClickZoom.enable();
      return;
    }
    const colour = d.kind === "fence" ? paletteRef.current.fence : paletteRef.current.area;
    const paint = (pts: LatLng[]) => {
      const f = ringFeature(pts);
      setData(map, SRC.draft, f ? { ...f, properties: { colour } } : null);
    };
    paint(d.points);
    map.getCanvas().style.cursor = d.editable || pickRef.current ? "crosshair" : "";
    // A double click while drawing places two points; it must not also zoom.
    if (d.editable) map.doubleClickZoom.disable();
    else map.doubleClickZoom.enable();

    // "+" handle on every edge: click inserts the midpoint, drag places a new
    // point where it is dropped. Each shows the edge's length.
    // Past DENSE points (a circle, an import) handles and labels would bury
    // the outline; points are then small dots, edited by dragging.
    const dense = d.points.length > DENSE;
    if (d.editable && d.points.length >= 2 && !dense) {
      const lengths = edgeLengths(d.points);
      const showLengths = layers.labels;
      lengths.forEach((len, i) => {
        const a = d.points[i]!;
        const b = d.points[(i + 1) % d.points.length]!;
        const node = el("div", `vxm ${d.kind === "fence" ? "vxm--fence" : ""}`);
        node.appendChild(el("span", "vxm__h", "+"));
        if (showLengths) node.appendChild(el("span", "vxm__l", formatDistance(len)));
        node.title = `Edge ${i + 1}: ${formatDistance(len)} — click to add a point here, or drag to place one`;
        let dragged = false;
        node.addEventListener("click", (e) => {
          e.stopPropagation();
          if (dragged) return;
          const current = draftRef.current;
          if (current) current.onChange([...current.points.slice(0, i + 1), midpoint(a, b), ...current.points.slice(i + 1)]);
        });
        node.addEventListener("contextmenu", (e) => e.preventDefault());
        const handle = new maplibregl.Marker({ element: node, draggable: true })
          .setLngLat([(a.longitude + b.longitude) / 2, (a.latitude + b.latitude) / 2])
          .addTo(map);
        handle.on("dragstart", () => {
          dragged = true;
        });
        handle.on("drag", () => {
          const ll = handle.getLngLat();
          const current = draftRef.current;
          if (current) paint([...current.points.slice(0, i + 1), { latitude: ll.lat, longitude: ll.lng }, ...current.points.slice(i + 1)]);
        });
        handle.on("dragend", () => {
          const ll = handle.getLngLat();
          const current = draftRef.current;
          if (current) {
            current.onChange([
              ...current.points.slice(0, i + 1),
              { latitude: round7(ll.lat), longitude: round7(ll.lng) },
              ...current.points.slice(i + 1),
            ]);
          }
        });
        vertexMarkers.current.push(handle);
      });
    }

    d.points.forEach((p, index) => {
      const node = el("div", `vx ${d.kind === "fence" ? "vx--fence" : ""} ${dense ? "vx--dot" : ""}`, dense ? "" : String(index + 1));
      node.title = d.editable ? `Point ${index + 1} — drag to move, right-click to delete` : `Point ${index + 1}`;
      if (d.editable) {
        node.addEventListener("contextmenu", (e) => {
          e.preventDefault();
          e.stopPropagation();
          const current = draftRef.current;
          if (current) current.onChange(current.points.filter((_, i) => i !== index));
        });
        node.addEventListener("click", (e) => e.stopPropagation());
      }
      const marker = new maplibregl.Marker({ element: node, draggable: d.editable })
        .setLngLat([p.longitude, p.latitude])
        .addTo(map);
      // The outline follows the point while it is dragged, not only on drop.
      marker.on("drag", () => {
        const current = draftRef.current;
        if (!current) return;
        const ll = marker.getLngLat();
        paint(current.points.map((q, i) => (i === index ? { latitude: ll.lat, longitude: ll.lng } : q)));
      });
      marker.on("dragend", () => {
        const current = draftRef.current;
        if (!current) return;
        const ll = marker.getLngLat();
        current.onChange(
          current.points.map((q, i) => (i === index ? { latitude: round7(ll.lat), longitude: round7(ll.lng) } : q)),
        );
      });
      vertexMarkers.current.push(marker);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftKey, styleReady, layers.labels, lightSurface]);

  /* --- shape tools: a half-placed shape ends on Esc or a tool change ------- */
  const tool = draft?.editable ? (draft.tool ?? "polygon") : null;
  useEffect(() => {
    shapeAnchor.current = null;
    const map = mapRef.current;
    if (map && styleReady) drawPreview(map, null, null, null, null, readoutRef.current);
    if (!tool) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || !shapeAnchor.current) return;
      shapeAnchor.current = null;
      if (mapRef.current) drawPreview(mapRef.current, null, null, null, null, readoutRef.current);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [tool, styleReady]);

  const picking = onPick !== null;
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    map.getCanvas().style.cursor = picking || draftRef.current?.editable ? "crosshair" : "";
  }, [picking, draftKey]);

  /* --- static markers: sectors, survivors, launch, delivery targets ------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    for (const m of overlayMarkers.current) m.remove();
    overlayMarkers.current = [];
    const add = (lngLat: [number, number], node: HTMLElement) => {
      overlayMarkers.current.push(new maplibregl.Marker({ element: node, anchor: "center" }).setLngLat(lngLat).addTo(map));
    };

    if (layers.sectors && layers.labels && !hideLayers.includes("sectors")) {
      for (const feature of mapData?.sectors.features ?? []) {
        if (!feature.geometry) continue;
        const props = (feature.properties ?? {}) as Record<string, unknown>;
        const label = props["label_position"];
        const point = Array.isArray(label) && label.length === 2 ? (label as [number, number]) : centroid(feature.geometry);
        if (!point) continue;
        const status = String(props["progress_status"] ?? "NOT_STARTED");
        const progress = props["progress"];
        const coverage =
          status === "MEASURED" && typeof progress === "number"
            ? `${Math.round(progress * (progress <= 1 ? 100 : 1))}%`
            : status === "NOT_STARTED"
              ? "not started"
              : "unmeasured";
        const assigned = props["assigned_drone"] ? ` · ${String(props["assigned_drone"])}` : "";
        const code = String(props["sector_code"] ?? "");
        const sectorId = String(props["id"] ?? "");
        if (plan) {
          // Planning: which sector and who flies it; coverage belongs to flight.
          const selected = plan.highlight.includes(sectorId);
          const node = el("button", `mlabel mlabel--plan ${selected ? "mlabel--sel" : ""}`, `${code} · ${props["assigned_drone"] ? String(props["assigned_drone"]) : "unassigned"}`);
          node.setAttribute("type", "button");
          node.dataset["prio"] = selected ? "1" : "6";
          node.title = `Sector ${code}: select to inspect`;
          node.addEventListener("click", (e) => {
            e.stopPropagation();
            if (sectorId) planRef.current?.onPick({ kind: "sector", id: sectorId });
          });
          add(point, node);
          continue;
        }
        // A preview has no room for coverage text; the full map carries it.
        const text = variant === "preview" ? code : `${code}${assigned} · ${coverage}`;
        const node = el("div", `mlabel ${status === "MEASURED" ? "" : "mlabel--dim"}`, text);
        node.dataset["prio"] = "6";
        node.title = status === "MEASURED" ? "Measured mission progress reported by the aircraft" : "No mission-progress telemetry for this sector";
        add(point, node);
      }
    }

    if (layers.survivors && !hideLayers.includes("survivors")) {
      for (const feature of mapData?.survivors.features ?? []) {
        if (feature.geometry?.type !== "Point") continue;
        const props = (feature.properties ?? {}) as Record<string, unknown>;
        const state = String(props["state"] ?? "");
        if (HIDDEN_SURVIVOR.includes(state)) continue;
        const id = String(props["id"] ?? "");
        const code = String(props["survivor_code"] ?? "S?");
        const accuracy = props["accuracy_m"];
        const kind = state === "DELIVERED" ? "delivered" : ACTIVE_SURVIVOR.includes(state) ? "confirmed" : "pending";
        const node = el("button", `mk mk--${kind} ${id === selectedSurvivorId ? "mk--sel" : ""}`);
        node.setAttribute("type", "button");
        node.dataset["prio"] = id === selectedSurvivorId ? "1" : "3";
        node.title = `${code} — ${state}${typeof accuracy === "number" ? ` — located to ±${accuracy.toFixed(0)} m` : " — accuracy unknown"}`;
        const disc = el("span", "mk__ic");
        disc.innerHTML = SURVIVOR_GLYPH;
        node.appendChild(disc);
        if (layers.labels) node.appendChild(el("span", "mlabel", code));
        node.addEventListener("click", (e) => {
          e.stopPropagation();
          if (id) selectSurvivorRef.current?.(id);
        });
        add(feature.geometry.coordinates as [number, number], node);
      }
    }

    if (layers.routes && !hideLayers.includes("routes")) {
      for (const feature of mapData?.delivery_routes.features ?? []) {
        if (feature.geometry?.type !== "LineString") continue;
        const coords = feature.geometry.coordinates;
        const end = coords[coords.length - 1];
        if (!end) continue;
        const props = (feature.properties ?? {}) as Record<string, unknown>;
        const node = el("div", "mk mk--target");
        node.dataset["prio"] = "4";
        node.title = `Delivery ${String(props["task_code"] ?? "")} — ${String(props["state"] ?? "")} (planned target)`;
        const disc = el("span", "mk__ic");
        disc.innerHTML = PACKAGE_GLYPH;
        node.appendChild(disc);
        if (layers.labels) node.appendChild(el("span", "mlabel", String(props["task_code"] ?? "")));
        add(end as [number, number], node);
      }
    }

    if (mapData?.launch_point?.geometry?.type === "Point" && layers.launch) {
      const node = el("div", "mk mk--launch");
      node.dataset["prio"] = "2";
      node.title = "Surveyed launch point";
      const disc = el("span", "mk__ic");
      disc.innerHTML = HOME_GLYPH;
      node.appendChild(disc);
      if (layers.labels) node.appendChild(el("span", "mlabel", "LAUNCH"));
      add(mapData.launch_point.geometry.coordinates as [number, number], node);
    }
    window.requestAnimationFrame(() => declutterRef.current());
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mapData, styleReady, layers, selectedSurvivorId, hideLayers, variant, highlightKey]);

  /* --- aircraft ---------------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady || !styleLive.current) return;
    for (const m of droneMarkers.current) m.remove();
    droneMarkers.current = [];
    if (!layers.aircraft) return;

    const stale = new Map<string, StaleDrone>();
    for (const s of mapData?.drones.stale_drones ?? []) stale.set(s.drone_id, s);

    const place = (card: Pick<DroneCard, "drone_id" | "role">, lngLat: [number, number], mode: "live" | "stale" | "last", tag: string, heading: number | null) => {
      const node = el("button", `dm dm--${card.role} dm--${mode} ${card.drone_id === selectedDrone ? "dm--sel" : ""}`);
      node.setAttribute("type", "button");
      node.title =
        mode === "live" ? `${card.drone_id} — live position` : mode === "stale" ? `${card.drone_id} — position is STALE (no fresh fix)` : `${card.drone_id} — last known position, not live`;
      node.appendChild(el("span", "dm__ring"));
      const body = el("span", "dm__body");
      body.innerHTML = AIRCRAFT_GLYPH;
      // Rotate only to a reported heading; pointing north would be a claim.
      if (heading !== null && mode !== "last") body.style.transform = `rotate(${heading}deg)`;
      node.appendChild(body);
      node.appendChild(el("span", "dm__tag", tag));
      node.addEventListener("click", (e) => {
        e.stopPropagation();
        selectDroneRef.current?.(card.drone_id);
      });
      droneMarkers.current.push(new maplibregl.Marker({ element: node, anchor: "center" }).setLngLat(lngLat).addTo(map));
    };

    for (const card of fleet) {
      if (card.latitude !== null && card.longitude !== null && card.position_status !== "NO_DATA") {
        const fresh = card.position_status === "FRESH";
        place(
          card,
          [card.longitude, card.latitude],
          fresh ? "live" : "stale",
          fresh ? card.drone_id : `${card.drone_id} STALE`,
          // Only a verified compass heading points the arrow; a gyro estimate
          // would look like a real bearing on the map.
          card.heading_status !== "NO_DATA" && card.heading_reference === "COMPASS" ? card.heading_deg : null,
        );
        continue;
      }
      const last = stale.get(card.drone_id)?.last_known_position;
      if (last) place(card, [last.longitude, last.latitude], "last", `${card.drone_id} LAST KNOWN ${hhmmss(last.at)}`, null);
    }
    window.requestAnimationFrame(() => declutterRef.current());
  }, [fleet, mapData, selectedDrone, styleReady, layers.aircraft]);

  /* --- labels never sit on top of each other ------------------------------ */
  declutterRef.current = () => declutterLabels(droneMarkers.current, overlayMarkers.current, containerRef.current?.parentElement ?? null);
  useEffect(() => {
    // Overlays inside the map (legends) announce when they open or close.
    const again = () => window.requestAnimationFrame(() => declutterRef.current());
    window.addEventListener("tmap:declutter", again);
    return () => window.removeEventListener("tmap:declutter", again);
  }, []);

  /* --- follow / fit / focus ---------------------------------------------- */
  const followCard = selectedDrone ? fleet.find((d) => d.drone_id === selectedDrone) : undefined;
  const followLive = Boolean(followCard && followCard.latitude !== null && followCard.longitude !== null && followCard.position_status === "FRESH");
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !follow || !selectedDrone) return;
    const card = fleet.find((d) => d.drone_id === selectedDrone);
    // Only follow a live position; chasing a stale one implies motion.
    if (!card || card.latitude === null || card.longitude === null || card.position_status !== "FRESH") return;
    viewFitted.current = false;
    map.easeTo({ center: [card.longitude, card.latitude], duration: 600 });
  }, [follow, selectedDrone, fleet]);

  const zoomToFit = useCallback(() => {
    const map = mapRef.current;
    if (!map) return false;
    const live: GeoJSON.Feature[] = fleet
      .filter((d) => d.latitude !== null && d.longitude !== null && d.position_status !== "NO_DATA")
      .map((d) => ({ type: "Feature", properties: {}, geometry: { type: "Point", coordinates: [d.longitude as number, d.latitude as number] } }));
    const draftFeature = draftRef.current ? ringFeature(draftRef.current.points) : null;
    const box = bounds([
      mapData?.search_area ?? null,
      mapData?.sectors ?? null,
      mapData?.geofences ?? null,
      mapData?.survivors ?? null,
      mapData?.launch_point ?? null,
      draftFeature,
      { type: "FeatureCollection", features: live },
    ]);
    if (!box) return false;
    const [[minLon, minLat], [maxLon, maxLat]] = box;
    if (minLon === maxLon && minLat === maxLat) map.easeTo({ center: [minLon, minLat], zoom: 16, duration: 500 });
    else {
      const pad = variant === "preview" ? 24 : 64;
      // Full maps carry the basemap toolbar and its note along the top and a
      // legend or scale along the bottom: keep the geometry out from under them.
      const top = variant === "preview" ? pad : pad + 48;
      const bottom = variant === "preview" ? pad : pad + 32;
      map.fitBounds(box, { padding: { top, bottom, left: pad + insetLeft, right: pad + insetRight }, duration: 500, maxZoom: 18 });
    }
    viewFitted.current = true;
    return true;
  }, [fleet, mapData, variant, insetRight, insetLeft]);
  refit.current = () => void zoomToFit();

  const fitted = useRef<string | null>(null);
  const fitToken = `${String(fitKey ?? "")}|${mapData?.mission_id ?? ""}`;
  useEffect(() => {
    if (!styleReady || fitted.current === fitToken) return;
    if (zoomToFit()) fitted.current = fitToken;
  }, [styleReady, fitToken, zoomToFit, mapData, draftKey]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !focus) return;
    viewFitted.current = false;
    map.easeTo({ center: [focus.longitude, focus.latitude], zoom: focus.zoom, duration: 500 });
  }, [focus]);

  const def = BASEMAPS[basemap];
  const imageryMissing = basemap !== "none" && (tileError || (def.requiresInternet && !online));
  // The backend says at startup whether it has a tile cache at all; with none,
  // skip the few seconds of probing and go straight to the coordinate grid.
  useEffect(() => {
    if (localCacheMissing) return;
    const controller = new AbortController();
    fetch("/", { signal: controller.signal, headers: { accept: "application/json" } })
      .then((r) => (r.ok ? r.json() : null))
      .then((info: { tiles?: string | null } | null) => {
        if (!info || !("tiles" in info) || info.tiles) return;
        localCacheMissing = true;
        if (!userPickedBasemap.current) {
          setBasemap((current) => (current === "local" ? "none" : current));
        }
      })
      .catch(() => undefined); // dev server or offline: the tile probe below still applies
    return () => controller.abort();
  }, []);

  // No cached tiles here: fall back to the coordinate grid (operational layers
  // still render) and offer online imagery as an explicit choice below.
  useEffect(() => {
    if (basemap !== "local" || !tileError || userPickedBasemap.current) return;
    localCacheMissing = true;
    setBasemap("none");
  }, [basemap, tileError]);
  const onCacheFallback = basemap === "none" && localCacheMissing && !userPickedBasemap.current;
  const showingOnlineImagery = def.requiresInternet && !imageryMissing;

  const hasGeometry = useMemo(
    () =>
      Boolean(mapData?.search_area) ||
      // A surveyed launch point is drawn and fitted, so "nothing to show" would be false.
      mapData?.launch_point?.geometry?.type === "Point" ||
      (mapData?.sectors.features.length ?? 0) > 0 ||
      (mapData?.geofences.features.length ?? 0) > 0 ||
      // A found survivor is something to show, also before any sector is drawn.
      (mapData?.survivors.features.length ?? 0) > 0 ||
      Boolean(draft && draft.points.length > 0) ||
      fleet.some((d) => d.latitude !== null && d.position_status !== "NO_DATA") ||
      (mapData?.drones.stale_drones ?? []).some((s) => s.last_known_position),
    [mapData, draft, fleet],
  );

  return (
    <div className={`tmap tmap--${variant} ${lightSurface ? "tmap--light" : ""}`}>
      <div ref={containerRef} className="tmap__canvas" />
      <div ref={readoutRef} className="tmap__readout" hidden aria-hidden="true" />
      {basemap === "none" || imageryMissing ? <div className="tmap__grid" /> : null}

      {variant !== "preview" ? (
        <div className="tmap__tools">
          <div className="seg" role="group" aria-label="Basemap">
            {(["local", "satellite", "street", "none"] as BasemapId[]).map((id) => (
              <button
                key={id}
                type="button"
                className={`seg__b ${basemap === id ? "seg__b--on" : ""}`}
                onClick={() => {
                  userPickedBasemap.current = true;
                  rememberBasemap(id);
                  setBasemap(id);
                }}
                disabled={BASEMAPS[id].requiresInternet && !online}
                title={BASEMAPS[id].requiresInternet && !online ? `${BASEMAPS[id].label} needs an Internet connection; this machine is offline.` : BASEMAPS[id].note}
              >
                {BASEMAPS[id].label}
              </button>
            ))}
          </div>
          <div className="tmap__menu">
            <button type="button" className={`seg__b seg__b--solo ${layerMenu ? "seg__b--on" : ""}`} onClick={() => setLayerMenu((v) => !v)} aria-expanded={layerMenu}>
              Layers
            </button>
            {layerMenu ? (
              <div className="tmap__layers">
                {(plan ? PLAN_TOGGLES.filter((t) => plan.available[t.id] !== false) : LAYER_TOGGLES).filter((t) => !hideLayers.includes(t.id)).map((t) => (
                  <label key={t.id} className="ack" title={t.title}>
                    <input type="checkbox" checked={layers[t.id]} onChange={() => setLayers((prev) => ({ ...prev, [t.id]: !prev[t.id] }))} />
                    <span>{t.label}</span>
                  </label>
                ))}
              </div>
            ) : null}
          </div>
          <button type="button" className="seg__b seg__b--solo" onClick={() => zoomToFit()} title="Fit the mission area and aircraft">
            Fit
          </button>
          {onSelectDrone ? (
            <button
              type="button"
              className={`seg__b seg__b--solo ${follow ? "seg__b--on" : ""}`}
              onClick={() => setFollow((f) => !f)}
              disabled={!selectedDrone}
              aria-pressed={follow}
              title={!selectedDrone ? "Select an aircraft first" : followLive ? `Keep ${selectedDrone} centred while its position is fresh` : `${selectedDrone} has no fresh position: Follow starts when one arrives`}
            >
              {follow && selectedDrone && !followLive ? "Follow · waiting" : "Follow"}
            </button>
          ) : null}
        </div>
      ) : null}

      {imageryMissing ? (
        <div className="tmap__note">
          <strong>{tileError ? "Map tile source failed." : "Basemap unavailable."}</strong>{" "}
          {tileError
            ? "Map tiles could not be loaded; operational geometry and telemetry layers are separate."
            : def.requiresInternet && !online
            ? `${def.label} imagery needs an Internet connection.`
            : "No imagery tiles are cached for this area."}{" "}
        </div>
      ) : null}

      {styleError ? <div className="tmap__note tmap__note--error" role="status"><strong>Map service reported an error.</strong> Mission geometry and aircraft telemetry status are shown separately.</div> : null}

      {onCacheFallback && variant !== "preview" && !liveNoteHidden ? (
        <div
          className="tmap__note tmap__note--info tmap__note--line"
          title="No imagery is cached on this ground station for this area. Cache the mission area before deploying (frontend/scripts/cache-tiles.mjs)."
        >
          <span>
            <strong>No background picture saved on this computer</strong>
          </span>
          {online ? (
            <button
              type="button"
              className="tmap__link"
              onClick={() => {
                userPickedBasemap.current = true;
                rememberBasemap("satellite");
                setBasemap("satellite");
              }}
            >
              Show satellite picture (uses the Internet)
            </button>
          ) : null}
          <button type="button" className="tmap__x" onClick={() => setLiveNoteHidden(true)} aria-label="Dismiss imagery note">
            <Icon name="close" size={12} />
          </button>
        </div>
      ) : null}

      {showingOnlineImagery && variant !== "preview" ? (
        <div
          className="tmap__note tmap__note--info tmap__note--line"
          role="status"
          title={`${def.label} imagery is streamed from the Internet and is not available offline.`}
        >
          <span>
            <strong>Online imagery</strong> · {def.label.toLowerCase()} · unavailable without Internet
          </span>
        </div>
      ) : null}

      {!hasGeometry && emptyState ? <div className="tmap__empty">{emptyState}</div> : null}
      {plan ? <div ref={coordRef} className="tmap__coord" aria-live="off" title="Cursor position (WGS 84 latitude, longitude)" /> : null}
      {children}
    </div>
  );
}

/** What a planner click lands on: a route, else a sector, else the search boundary. */
function planPickAt(map: MlMap, p: { x: number; y: number }): PlanPick {
  const visible = ["wp-line", "sector-fill", "search-area-fill"].filter(
    (id) => map.getLayer(id) && map.getLayoutProperty(id, "visibility") !== "none",
  );
  if (!visible.length) return null;
  const box: [[number, number], [number, number]] = [
    [p.x - 5, p.y - 5],
    [p.x + 5, p.y + 5],
  ];
  const hits = map.queryRenderedFeatures(box, { layers: visible });
  const route = hits.find((f) => f.layer.id === "wp-line" && f.properties?.["key"]);
  if (route) return { kind: "route", id: String(route.properties["key"]) };
  const sector = map.queryRenderedFeatures([p.x, p.y], { layers: visible }).find((f) => f.layer.id === "sector-fill" && f.properties?.["id"]);
  if (sector) return { kind: "sector", id: String(sector.properties["id"]) };
  if (hits.some((f) => f.layer.id === "search-area-fill")) return { kind: "area" };
  return null;
}

/**
 * Hide map labels that would sit on another label, a marker symbol or a
 * panel over the map. Aircraft tags always stay; the rest give way by each
 * marker's data-prio (lower wins). A hidden label keeps its marker and
 * tooltip, so nothing is drawn over other text and nothing is lost.
 */
function declutterLabels(drones: Marker[], overlays: Marker[], frame: HTMLElement | null): void {
  type Box = { l: number; t: number; r: number; b: number; owner: HTMLElement };
  const taken: Box[] = [];
  const box = (e: Element, owner: HTMLElement): Box => {
    const r = e.getBoundingClientRect();
    return { l: r.left, t: r.top, r: r.right, b: r.bottom, owner };
  };
  const hits = (a: Box) => taken.some((t) => t.owner !== a.owner && a.l < t.r - 1 && a.r > t.l + 1 && a.t < t.b - 1 && a.b > t.t + 1);
  const all = [...drones, ...overlays].map((m) => m.getElement());
  for (const e of all) for (const ic of e.querySelectorAll(".dm__body, .mk__ic")) taken.push(box(ic, e));
  // Panels drawn over the map (legend) hide the labels under them.
  if (frame) for (const o of frame.querySelectorAll("[data-map-obstacle]")) taken.push(box(o, o as HTMLElement));
  const labels: [number, HTMLElement, HTMLElement][] = [];
  for (const m of drones) {
    const e = m.getElement();
    const tag = e.querySelector<HTMLElement>(".dm__tag");
    if (tag) labels.push([0, tag, e]);
  }
  for (const m of overlays) {
    const e = m.getElement();
    const label = e.classList.contains("mlabel") ? e : e.querySelector<HTMLElement>(".mlabel");
    if (label) labels.push([Number(e.dataset["prio"] ?? 5), label, e]);
  }
  labels.sort((a, b) => a[0] - b[0]);
  for (const [prio, label, owner] of labels) {
    label.style.visibility = "";
    const b = box(label, owner);
    if (b.r - b.l <= 0) continue;
    // An aircraft's own tag is never hidden; everything else gives way to it.
    if (prio > 0 && hits(b)) label.style.visibility = "hidden";
    else taken.push(b);
  }
}

function round7(n: number): number {
  return Math.round(n * 1e7) / 1e7;
}

export function MapLegend() {
  return (
    <div className="legend">
      <span className="legend__i"><i className="lg lg--live" />Aircraft · live</span>
      <span className="legend__i"><i className="lg lg--stale" />Stale / last known</span>
      <span className="legend__i"><i className="lg lg--conf" />Survivor · confirmed</span>
      <span className="legend__i"><i className="lg lg--pend" />Survivor · unverified</span>
      <span className="legend__i"><i className="lg lg--acc" />Position accuracy</span>
      <span className="legend__i"><i className="lg lg--fence" />Geofence</span>
    </div>
  );
}

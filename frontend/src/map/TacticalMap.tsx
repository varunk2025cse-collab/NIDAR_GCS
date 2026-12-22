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

export type LayerId = "sectors" | "geofence" | "survivors" | "trails" | "routes" | "waypoints" | "labels";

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
  sectors: ["sector-fill", "sector-line"],
  geofence: ["geofence-line", "geofence-fill"],
  survivors: ["accuracy-fill", "accuracy-line"],
  trails: ["trail-line"],
  routes: ["route-line"],
  waypoints: ["wp-line", "wp-point"],
  labels: [],
};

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

function installLayers(map: MlMap): void {
  for (const id of Object.values(SRC)) {
    if (!map.getSource(id)) map.addSource(id, { type: "geojson", data: EMPTY_FC });
  }
  const sectorColour = [
    "match",
    ["get", "state"],
    "COMPLETED", "#3fb68b",
    "IN_PROGRESS", "#e0a43a",
    "BLOCKED", "#e5534b",
    "ABORTED", "#e5534b",
    "ASSIGNED", "#4cc2ff",
    "#7d8fa9",
  ] as unknown as maplibregl.ExpressionSpecification;

  map.addLayer({ id: "search-area-fill", type: "fill", source: SRC.searchArea, paint: { "fill-color": "#4cc2ff", "fill-opacity": 0.05 } });
  map.addLayer({ id: "search-area-line", type: "line", source: SRC.searchArea, paint: { "line-color": "#4cc2ff", "line-width": 1.6, "line-dasharray": [3, 2] } });
  map.addLayer({ id: "sector-fill", type: "fill", source: SRC.sectors, paint: { "fill-color": sectorColour, "fill-opacity": 0.12 } });
  map.addLayer({ id: "sector-line", type: "line", source: SRC.sectors, paint: { "line-color": sectorColour, "line-width": 1.2 } });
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
  /** First click of a rectangle or circle, until the second click places it. */
  const shapeAnchor = useRef<LatLng | null>(null);
  const readoutRef = useRef<HTMLDivElement | null>(null);
  /** The view on screen is the fitted one, not one the operator moved to. */
  const viewFitted = useRef(false);
  const refit = useRef<() => void>(() => undefined);

  const [basemap, setBasemap] = useState<BasemapId>(initialBasemap);
  // An operator's own basemap choice is never overridden by the fallback below.
  const userPickedBasemap = useRef(chosenBasemap() !== null);
  const [styleReady, setStyleReady] = useState(false);
  const [styleError, setStyleError] = useState(false);
  const [tileError, setTileError] = useState(false);
  const [online, setOnline] = useState(() => navigator.onLine);
  const [follow, setFollow] = useState(false);
  const [layerMenu, setLayerMenu] = useState(false);
  const [liveNoteHidden, setLiveNoteHidden] = useState(false);
  const [layers, setLayers] = useState<Record<LayerId, boolean>>({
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
    if (variant === "full") map.addControl(new maplibregl.NavigationControl({ visualizePitch: false }), "bottom-right");
    map.addControl(new maplibregl.ScaleControl({ maxWidth: 110, unit: "metric" }), "bottom-left");

    map.on("style.load", () => {
      installLayers(map);
      setStyleError(false);
      setStyleReady(true);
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
      if (!d || !d.editable) return;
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
      const d = draftRef.current;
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
    map.getCanvas().addEventListener("mouseleave", () => drawPreview(map, null, null, null, null, readoutRef.current));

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
      setStyleReady(false);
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
    setStyleReady(false);
    setStyleError(false);
    setTileError(false);
    basemapTileLoaded.current = false;
    map.setStyle(buildStyle(basemap));
  }, [basemap]);

  /* --- layer visibility -------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady) return;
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
    if (!map || !styleReady) return;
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
    if (!map || !styleReady) return;
    const paths = (waypointPaths ?? (waypoints ? [waypoints] : [])).filter((p) => p.length > 0);
    setData(map, SRC.waypoints, paths.length ? searchPathFeatures(paths) : null);
  }, [waypoints, waypointPaths, styleReady]);

  /* --- draft polygon and its draggable vertices --------------------------- */
  const draftKey = draft ? JSON.stringify([draft.points, draft.kind, draft.editable]) : "";
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady) return;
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
    const colour = d.kind === "fence" ? "#f0883e" : "#4cc2ff";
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
  }, [draftKey, styleReady, layers.labels]);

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
    if (!map || !styleReady) return;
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
        // A preview has no room for coverage text; the full map carries it.
        const text = variant === "preview" ? code : `${code}${assigned} · ${coverage}`;
        const node = el("div", `mlabel ${status === "MEASURED" ? "" : "mlabel--dim"}`, text);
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
        node.title = `Delivery ${String(props["task_code"] ?? "")} — ${String(props["state"] ?? "")} (planned target)`;
        const disc = el("span", "mk__ic");
        disc.innerHTML = PACKAGE_GLYPH;
        node.appendChild(disc);
        if (layers.labels) node.appendChild(el("span", "mlabel", String(props["task_code"] ?? "")));
        add(end as [number, number], node);
      }
    }

    if (mapData?.launch_point?.geometry?.type === "Point") {
      const node = el("div", "mk mk--launch");
      node.title = "Surveyed launch point";
      const disc = el("span", "mk__ic");
      disc.innerHTML = HOME_GLYPH;
      node.appendChild(disc);
      if (layers.labels) node.appendChild(el("span", "mlabel", "LAUNCH"));
      add(mapData.launch_point.geometry.coordinates as [number, number], node);
    }
  }, [mapData, styleReady, layers, selectedSurvivorId, hideLayers, variant]);

  /* --- aircraft ---------------------------------------------------------- */
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReady) return;
    for (const m of droneMarkers.current) m.remove();
    droneMarkers.current = [];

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
  }, [fleet, mapData, selectedDrone, styleReady]);

  /* --- follow / fit / focus ---------------------------------------------- */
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
      map.fitBounds(box, { padding: { top: pad, bottom: pad, left: pad + insetLeft, right: pad + insetRight }, duration: 500, maxZoom: 18 });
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
    <div className={`tmap tmap--${variant}`}>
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
                {LAYER_TOGGLES.filter((t) => !hideLayers.includes(t.id)).map((t) => (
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
              title={selectedDrone ? `Keep ${selectedDrone} centred while its position is fresh` : "Select an aircraft first"}
            >
              Follow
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
      {children}
    </div>
  );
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

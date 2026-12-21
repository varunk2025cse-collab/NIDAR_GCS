/**
 * Boundary editor: the drawing toolbar on the map, its keyboard shortcuts,
 * the measurements, and import/export of a ring. Used for the search area
 * and for geofences.
 *
 * Everything here edits a local draft. Nothing reaches the backend until the
 * step's own Save button, which the backend validates again.
 */

import { useEffect, useReducer, useState } from "react";
import type { LatLng } from "../api/types";
import { Icon, type IconName } from "../components/common/Icon";
import { Chip } from "../components/primitives";
import { KV, Notice } from "../components/ui";
import {
  centre,
  distanceM,
  edgeLengths,
  formatDistance,
  historyReducer,
  parseBoundary,
  perimeterM,
  toGeoJson,
  type History,
} from "../lib/boundary";
import { areaM2, formatArea, polygonProblem } from "../lib/polygon";
import type { DrawTool } from "../map/TacticalMap";

/* -------------------------------------------------------------------------- */
/* history                                                                    */
/* -------------------------------------------------------------------------- */

export interface BoundaryHistory<T> {
  value: T;
  set: (value: T) => void;
  reset: (value: T) => void;
  undo: () => void;
  redo: () => void;
  canUndo: boolean;
  canRedo: boolean;
}

export function useBoundaryHistory<T>(initial: T): BoundaryHistory<T> {
  const [h, dispatch] = useReducer(historyReducer<T>, { past: [], present: initial, future: [] } as History<T>);
  return {
    value: h.present,
    set: (value) => dispatch({ kind: "set", value }),
    reset: (value) => dispatch({ kind: "reset", value }),
    undo: () => dispatch({ kind: "undo" }),
    redo: () => dispatch({ kind: "redo" }),
    canUndo: h.past.length > 0,
    canRedo: h.future.length > 0,
  };
}

/* -------------------------------------------------------------------------- */
/* keyboard                                                                   */
/* -------------------------------------------------------------------------- */

const TOOL_KEYS: Record<string, DrawTool> = { p: "polygon", r: "rectangle", c: "circle" };

/**
 * Ctrl+Z / Ctrl+Y (or Ctrl+Shift+Z) undo and redo, Backspace removes the last
 * point, P / R / C pick a tool. Ignored while typing in a field.
 */
export function useDrawKeys(
  active: boolean,
  points: LatLng[],
  history: { undo: () => void; redo: () => void },
  onChange: (p: LatLng[]) => void,
  setTool: (t: DrawTool) => void,
): void {
  useEffect(() => {
    if (!active) return;
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
      const k = e.key.toLowerCase();
      if ((e.ctrlKey || e.metaKey) && k === "z") {
        e.preventDefault();
        if (e.shiftKey) history.redo();
        else history.undo();
      } else if ((e.ctrlKey || e.metaKey) && k === "y") {
        e.preventDefault();
        history.redo();
      } else if ((k === "backspace" || k === "delete") && points.length > 0) {
        e.preventDefault();
        onChange(points.slice(0, -1));
      } else if (!e.ctrlKey && !e.metaKey && !e.altKey && TOOL_KEYS[k]) {
        setTool(TOOL_KEYS[k]);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [active, points, history, onChange, setTool]);
}

/* -------------------------------------------------------------------------- */
/* map toolbar                                                                */
/* -------------------------------------------------------------------------- */

const TOOLS: { id: DrawTool; label: string; icon: IconName; key: string; hint: string }[] = [
  { id: "polygon", label: "Polygon", icon: "polygon", key: "P", hint: "Click to add points. Drag a point to move it, right-click to delete it, drag a + handle to add one." },
  { id: "rectangle", label: "Rectangle", icon: "square", key: "R", hint: "Click one corner, then the opposite corner." },
  { id: "circle", label: "Circle", icon: "circle", key: "C", hint: "Click the centre, then a point on the edge." },
];

export function DrawToolbar({
  kind,
  tool,
  onTool,
  points,
  history,
  onClear,
}: {
  kind: "area" | "fence";
  tool: DrawTool;
  onTool: (t: DrawTool) => void;
  points: LatLng[];
  history: { undo: () => void; redo: () => void; canUndo: boolean; canRedo: boolean };
  onClear: () => void;
}) {
  const problem = polygonProblem(points);
  const current = TOOLS.find((t) => t.id === tool)!;
  const replaces = tool !== "polygon" && points.length > 0;
  return (
    <div className={`dtool ${kind === "fence" ? "dtool--fence" : ""}`} role="toolbar" aria-label={kind === "fence" ? "Geofence drawing tools" : "Search area drawing tools"}>
      <div className="dtool__row">
        <span className="dtool__kind">{kind === "fence" ? "Geofence" : "Search area"}</span>
        <div className="dtool__seg" role="group" aria-label="Shape">
          {TOOLS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`dtool__b ${tool === t.id ? "dtool__b--on" : ""}`}
              onClick={() => onTool(t.id)}
              title={`${t.label} (${t.key}) — ${t.hint}`}
              aria-pressed={tool === t.id}
            >
              <Icon name={t.icon} size={14} />
              <span>{t.label}</span>
            </button>
          ))}
        </div>
        <div className="dtool__seg" role="group" aria-label="History">
          <button type="button" className="dtool__b" onClick={history.undo} disabled={!history.canUndo} title="Undo (Ctrl+Z)" aria-label="Undo">
            <Icon name="undo" size={14} />
          </button>
          <button type="button" className="dtool__b" onClick={history.redo} disabled={!history.canRedo} title="Redo (Ctrl+Y)" aria-label="Redo">
            <Icon name="redo" size={14} />
          </button>
          <button type="button" className="dtool__b" onClick={onClear} disabled={points.length === 0} title="Remove every point (undo brings them back)" aria-label="Remove every point">
            <Icon name="trash" size={14} />
          </button>
        </div>
      </div>
      <div className="dtool__row dtool__stats">
        <span>
          <b>{points.length}</b> pts
        </span>
        <span>
          <b>{points.length >= 3 ? formatArea(areaM2(points)) : "--"}</b> area
        </span>
        <span>
          <b>{points.length >= 2 ? formatDistance(perimeterM(points)) : "--"}</b> perimeter
        </span>
        {points.length === 0 ? null : problem ? (
          <Chip tone="warn" title={problem}>NOT VALID</Chip>
        ) : (
          <Chip tone="ok">VALID</Chip>
        )}
        <span className="dtool__hint">
          {replaces ? `${current.label} replaces the current points (undo restores them). ` : ""}
          {current.hint} Esc cancels a shape · Backspace removes the last point.
        </span>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* measurements                                                               */
/* -------------------------------------------------------------------------- */

/** Rows describing a ring: vertices first (the E2E test reads it), then size. */
export function boundaryRows(
  points: LatLng[],
  launch: LatLng | null,
  metricAreaM2?: number | null,
): [string, React.ReactNode][] {
  const edges = edgeLengths(points);
  const middle = centre(points);
  const rows: [string, React.ReactNode][] = [
    ["Vertices", points.length],
    [
      "Area",
      points.length < 3
        ? "--"
        : metricAreaM2 !== undefined && metricAreaM2 !== null
          ? formatArea(metricAreaM2)
          : `≈${formatArea(areaM2(points))}`,
    ],
    ["Perimeter", points.length >= 2 ? formatDistance(perimeterM(points)) : "--"],
    ["Longest edge", edges.length ? formatDistance(Math.max(...edges)) : "--"],
  ];
  if (launch && middle) rows.push(["Launch point to area centre", formatDistance(distanceM(launch, middle))]);
  return rows;
}

/** Beyond this the launch point is probably mistyped, or the area is out of range. */
const FAR_LAUNCH_M = 10_000;

/**
 * Warns when the launch point is far from the area. A swapped or mistyped
 * coordinate shows up here long before an aircraft tries to fly it.
 */
export function LaunchDistanceCheck({ points, launch }: { points: LatLng[]; launch: LatLng | null }) {
  const middle = centre(points);
  if (!launch || !middle || points.length < 3) return null;
  const d = distanceM(launch, middle);
  if (d <= FAR_LAUNCH_M) return null;
  return (
    <Notice tone="warn" title={`Launch point is ${formatDistance(d)} from this area`}>
      The launch point is at {launch.latitude.toFixed(5)}, {launch.longitude.toFixed(5)}. Check it in Mission details: latitude and
      longitude may be swapped or mistyped. Aircraft fly from the launch point to the area and back on one battery.
    </Notice>
  );
}

/** The saved boundary, as a table. */
export function BoundaryStats({
  points,
  launch,
  metricAreaM2,
}: {
  points: LatLng[];
  launch: LatLng | null;
  metricAreaM2?: number | null;
}) {
  return <KV rows={boundaryRows(points, launch, metricAreaM2)} />;
}

/** The boundary being drawn, as one line (the table is reserved for what is saved). */
export function BoundarySummary({ points, launch }: { points: LatLng[]; launch: LatLng | null }) {
  if (points.length < 2) return null;
  return (
    <p className="small muted">
      {boundaryRows(points, launch)
        .slice(1)
        .map(([k, v]) => `${k} ${String(v)}`)
        .join(" · ")}
    </p>
  );
}

/* -------------------------------------------------------------------------- */
/* import / export                                                            */
/* -------------------------------------------------------------------------- */

export function BoundaryIO({ points, onImport }: { points: LatLng[]; onImport: (p: LatLng[]) => void }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [message, setMessage] = useState<{ tone: "ok" | "bad"; text: string } | null>(null);
  const parsed = text.trim() ? parseBoundary(text) : null;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(toGeoJson(points));
      setMessage({ tone: "ok", text: "Boundary copied as GeoJSON." });
    } catch {
      setMessage({ tone: "bad", text: "The browser refused clipboard access. Select the coordinates in the table instead." });
    }
  };

  return (
    <div className="bio">
      <div className="btnrow">
        <button type="button" className="linkbtn" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? "Hide import" : "Import coordinates, GeoJSON or KML…"}
        </button>
        <span className="spacer" />
        <button type="button" className="linkbtn" onClick={() => void copy()} disabled={points.length < 3}>
          Copy as GeoJSON
        </button>
      </div>
      {open ? (
        <div className="bio__in">
          <textarea
            id="boundary-import"
            className="in mono bio__ta"
            rows={5}
            placeholder={"12.9700, 77.5900\n12.9700, 77.6000\n12.9800, 77.6000\n\nor paste a GeoJSON polygon or KML <coordinates>"}
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setMessage(null);
            }}
          />
          <div className="btnrow">
            <span className="small muted">
              {parsed && "points" in parsed
                ? `${parsed.points.length} points read from ${parsed.source}.`
                : parsed
                  ? parsed.error
                  : "Plain pairs are latitude, longitude. GeoJSON and KML are longitude, latitude."}
            </span>
            <span className="spacer" />
            <button
              type="button"
              className="b b--primary b--sm"
              disabled={!parsed || !("points" in parsed)}
              onClick={() => {
                if (parsed && "points" in parsed) {
                  onImport(parsed.points);
                  setMessage({ tone: "ok", text: `Imported ${parsed.points.length} points. Check them on the map, then save.` });
                  setText("");
                  setOpen(false);
                }
              }}
            >
              Use these points
            </button>
          </div>
        </div>
      ) : null}
      {message ? <Notice tone={message.tone === "ok" ? "ok" : "bad"} title={message.text} /> : null}
    </div>
  );
}

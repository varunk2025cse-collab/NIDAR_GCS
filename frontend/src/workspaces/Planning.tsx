/**
 * Mission planning, as an ordered checklist beside a working map.
 *
 * Planning edits and approvals are separate from aircraft execution. This
 * workspace does not authorize or launch aircraft.
 */

import { createContext, useContext, useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api/client";
import type { LatLng, Mission, MissionPlanReview, Preflight, RegistryEntry, Sector, Waypoint } from "../api/types";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, Value, connectionTone } from "../components/primitives";
import { IdentityChip, readiness } from "../components/widgets";
import { ExecutionButton, ExecutionUnavailableNotice } from "../components/ExecutionControls";
import {
  BlockedReason,
  Button,
  CheckBadge,
  ConfirmDialog,
  ErrorNotice,
  Field,
  MissionStateChip,
  Notice,
  fmtTime,
  humanize,
  parseNumber,
} from "../components/ui";
import { STACKED_QUERY, useMediaQuery } from "../lib/layout";
import { useAction, useQuery } from "../lib/query";
import { kitChecklist } from "../lib/delivery";
import { areaM2, formatArea, pointsOf, polygonProblem } from "../lib/polygon";
import { TacticalMap, type DrawTool, type MapFocus } from "../map/TacticalMap";
import { BoundaryIO, BoundaryStats, BoundarySummary, DrawToolbar, LaunchDistanceCheck, useBoundaryHistory, useDrawKeys } from "./BoundaryEditor";
import { PLANNING_STATES, useConsole } from "../state/console";
import { AutoPlanPanel, MissionFileImport, MissionModeBar, useMissionSetup } from "../components/MissionSetup";
import { confirmDiscard, setUnsaved } from "../state/unsaved";
import { useGcs } from "../state/store";

type Step = "details" | "area" | "aircraft" | "sectors" | "waypoints" | "geofence" | "preflight";
type DrawMode = "area" | "fence" | "launch" | null;

const PREFLIGHT_VALID_MS = 120_000;

/** The map behind the plan; the selected mission's plan renders its map into it. */
const MapSlot = createContext<HTMLElement | null>(null);

/** Width of the floating plan panel, and its margin from the map edge (px). */
const PLAN_PANE = 432;
const EDGE = 12;

/** How much of the map's left edge the plan panel covers. */
function usePlanInset(): number {
  return useMediaQuery(STACKED_QUERY) ? 0 : PLAN_PANE + 2 * EDGE;
}

export function PlanningWorkspace() {
  const ui = useConsole();
  const gcs = useGcs();
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    if (ui.intent === "create") {
      setCreating(true);
      ui.consumeIntent();
    }
  }, [ui]);

  const missions = ui.missions.data ?? [];
  const plannable = missions.filter((m) => PLANNING_STATES.has(m.state));
  const mission = creating ? null : ui.focusMission;
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const insetL = usePlanInset();

  return (
    <MapSlot.Provider value={slot}>
    <div
      className={`plan cockpit ${insetL === 0 ? "cockpit--stacked" : ""}`}
      style={{ "--map-inset-l": `${insetL}px`, "--map-inset-r": "0px", "--pane-l": `${PLAN_PANE}px` } as React.CSSProperties}
    >
      <aside className="plan__side cockpit__pane cockpit__pane--l" aria-label="Mission plan">
        <div className="plan__pick">
          <label className="field field--inline">
            <span className="field__l">Mission</span>
            <select
              className="in"
              value={creating ? "__new" : (mission?.id ?? "")}
              onChange={(e) => {
                if (!confirmDiscard()) return;
                if (e.target.value === "__new") {
                  setCreating(true);
                } else {
                  setCreating(false);
                  ui.pinMission(e.target.value || null);
                }
              }}
            >
              {!mission && !creating ? <option value="">Select a mission…</option> : null}
              {plannable.length ? (
                <optgroup label="In planning">
                  {plannable.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.name} · {m.state}
                    </option>
                  ))}
                </optgroup>
              ) : null}
              {missions.filter((m) => !PLANNING_STATES.has(m.state)).length ? (
                <optgroup label="Launched or closed (read-only)">
                  {missions
                    .filter((m) => !PLANNING_STATES.has(m.state))
                    .map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name} · {m.state}
                      </option>
                    ))}
                </optgroup>
              ) : null}
              {ui.canOperate ? <option value="__new">+ New mission…</option> : null}
            </select>
          </label>
          <Button
            icon="plus"
            size="sm"
            onClick={() => confirmDiscard() && setCreating(true)}
            disabledReason={ui.canOperate ? null : ui.roleReason}
          >
            New
          </Button>
        </div>
        <ErrorNotice error={ui.missions.error} compact />
        {creating ? (
          <CreateMission
            onCreated={(m) => {
              setCreating(false);
              ui.pinMission(m.id);
              ui.missions.refresh();
            }}
            onCancel={() => setCreating(false)}
          />
        ) : mission ? (
          <MissionPlan key={mission.id} mission={mission} />
        ) : (
          <Empty icon="edit" title="No mission selected">
            {ui.canOperate ? "Create a mission to start planning." : ui.roleReason}
          </Empty>
        )}
      </aside>
      <div className="plan__map cockpit__map" ref={setSlot}>
      {creating || !mission ? (
          <TacticalMap
            mapData={null}
            fleet={gcs.fleet}
            variant="panel"
            insetLeft={insetL}
            emptyState={
              <div className="mapempty">
                <Icon name="edit" size={24} />
                <h2>{creating ? "Name the mission first" : "Select or create a mission"}</h2>
                <p className="muted">The search area is drawn here once the mission exists.</p>
              </div>
            }
          />
      ) : null}
      </div>
    </div>
    </MapSlot.Provider>
  );
}

/* -------------------------------------------------------------------------- */
/* create                                                                     */
/* -------------------------------------------------------------------------- */

interface DetailsDraft {
  name: string;
  description: string;
  searchAlt: string;
  deliveryAlt: string;
  durationMin: string;
  launchLat: string;
  launchLon: string;
}

function validateDetails(d: DetailsDraft): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!d.name.trim()) errors.name = "Required.";
  else if (d.name.trim().length > 128) errors.name = "At most 128 characters.";
  const alt = (key: keyof DetailsDraft, label: string) => {
    const v = parseNumber(d[key]);
    if (v === null) return;
    if (Number.isNaN(v) || v <= 0 || v > 500) errors[key] = `${label} must be between 0 and 500 m.`;
  };
  alt("searchAlt", "Search altitude");
  alt("deliveryAlt", "Delivery altitude");
  const dur = parseNumber(d.durationMin);
  if (dur !== null && (Number.isNaN(dur) || dur <= 0 || dur > 1440)) errors.durationMin = "1 to 1440 minutes.";
  const lat = parseNumber(d.launchLat);
  const lon = parseNumber(d.launchLon);
  if ((lat === null) !== (lon === null)) errors.launchLat = "Give both latitude and longitude, or neither.";
  if (lat !== null && (Number.isNaN(lat) || lat < -90 || lat > 90)) errors.launchLat = "Latitude must be −90 to 90.";
  if (lon !== null && (Number.isNaN(lon) || lon < -180 || lon > 180)) errors.launchLon = "Longitude must be −180 to 180.";
  return errors;
}

function detailsBody(d: DetailsDraft) {
  const lat = parseNumber(d.launchLat);
  const lon = parseNumber(d.launchLon);
  const dur = parseNumber(d.durationMin);
  return {
    name: d.name.trim(),
    description: d.description.trim() || null,
    search_altitude_m: parseNumber(d.searchAlt),
    delivery_altitude_m: parseNumber(d.deliveryAlt),
    max_duration_s: dur === null ? null : Math.round(dur * 60),
    launch_point: lat !== null && lon !== null ? { latitude: lat, longitude: lon } : null,
  };
}

function DetailsFields({ draft, set, errors }: { draft: DetailsDraft; set: (d: DetailsDraft) => void; errors: Record<string, string> }) {
  const bind = (key: keyof DetailsDraft) => ({
    value: draft[key],
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => set({ ...draft, [key]: e.target.value }),
  });
  return (
    <div className="form">
      <Field label="Mission name" error={errors.name}>
        <input className="in" maxLength={128} {...bind("name")} />
      </Field>
      <Field label="Description" hint="Optional. Shown to every operator.">
        <textarea className="in" rows={2} {...bind("description")} />
      </Field>
      <div className="form__row">
        <Field label="Search altitude (m AGL)" error={errors.searchAlt} hint="Sets waypoint altitude and camera footprint">
          <input className="in" inputMode="decimal" {...bind("searchAlt")} />
        </Field>
        <Field label="Delivery altitude (m AGL)" error={errors.deliveryAlt}>
          <input className="in" inputMode="decimal" {...bind("deliveryAlt")} />
        </Field>
      </div>
      <Field label="Maximum duration (minutes)" error={errors.durationMin} hint="Blank uses the backend default">
        <input className="in" inputMode="decimal" {...bind("durationMin")} />
      </Field>
      <div className="form__row">
        <Field label="Launch latitude" error={errors.launchLat}>
          <input className="in mono" inputMode="decimal" {...bind("launchLat")} />
        </Field>
        <Field label="Launch longitude" error={errors.launchLon}>
          <input className="in mono" inputMode="decimal" {...bind("launchLon")} />
        </Field>
      </div>
    </div>
  );
}

function CreateMission({ onCreated, onCancel }: { onCreated: (m: Mission) => void; onCancel: () => void }) {
  const ui = useConsole();
  const [draft, setDraft] = useState<DetailsDraft>({
    name: "",
    description: "",
    searchAlt: "40",
    deliveryAlt: "20",
    durationMin: "30",
    launchLat: "",
    launchLon: "",
  });
  const errors = validateDetails(draft);
  const action = useAction<Mission>();
  const invalid = Object.keys(errors).length > 0;

  return (
    <div className="stack">
      <h2 className="plan__h">New mission</h2>
      <DetailsFields draft={draft} set={setDraft} errors={draft.name || draft.description ? errors : { ...errors, name: "" }} />
      <p className="muted small">The search area, aircraft, sectors and geofence are added in the next steps.</p>
      <ErrorNotice error={action.error} />
      <div className="btnrow">
        <Button variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          variant="primary"
          icon="plus"
          busy={action.busy}
          disabledReason={!ui.canOperate ? ui.roleReason : invalid ? "Fix the highlighted fields." : null}
          onClick={async () => {
            const m = await action.run(() => api.createMission(detailsBody(draft)));
            if (m) onCreated(m);
          }}
        >
          Create mission
        </Button>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* plan for an existing mission                                               */
/* -------------------------------------------------------------------------- */

function MissionPlan({ mission }: { mission: Mission }) {
  const ui = useConsole();
  const gcs = useGcs();
  const planInset = usePlanInset();
  const readOnlyReason = !ui.canOperate
    ? ui.roleReason
    : !PLANNING_STATES.has(mission.state)
      ? `Mission is ${mission.state}; plans can only change before launch.`
      : null;

  const map = ui.mission.map;
  const status = ui.mission.status;
  const sectorsQ = ui.mission.sectors;
  const registry = useQuery((signal) => api.registry(signal), []);
  const uuidToDrone = useMemo(() => {
    const m = new Map<string, RegistryEntry>();
    for (const r of registry.data ?? []) m.set(r.id, r);
    return m;
  }, [registry.data]);

  const [step, setStep] = useState<Step>("area");
  const [drawMode, setDrawMode] = useState<DrawMode>(null);
  // Drafts keep an undo history; starting, cancelling or saving resets it.
  const areaHist = useBoundaryHistory<LatLng[] | null>(null);
  const fenceHist = useBoundaryHistory<LatLng[]>([]);
  const areaDraft = areaHist.value;
  const setAreaDraft = areaHist.set;
  const fenceDraft = fenceHist.value;
  const setFenceDraft = fenceHist.set;
  const [drawTool, setDrawTool] = useState<DrawTool>("polygon");
  const [launchPick, setLaunchPick] = useState<LatLng | null>(null);
  const [reviewSector, setReviewSector] = useState<string | null>(null);
  const [waypointCache, setWaypointCache] = useState<Record<string, Waypoint[]>>({});
  const [focus, setFocus] = useState<MapFocus | null>(null);
  const [preflight, setPreflight] = useState<{ result: Preflight; at: number } | null>(null);
  // A validated-but-not-applied mission file, shown read-only on the map.
  const [importPreview, setImportPreview] = useState<LatLng[] | null>(null);
  const setupQ = useMissionSetup(mission.id);
  const refreshSetup = () => {
    ui.mission.refreshAll();
    setupQ.refresh();
  };

  const savedArea = pointsOf(map.data?.search_area ?? null);
  const savedAreaM2 =
    typeof map.data?.search_area?.properties?.["area_m2"] === "number"
      ? (map.data.search_area.properties["area_m2"] as number)
      : null;
  const sectors = sectorsQ.data ?? [];
  const assigned = status.data?.drones ?? [];
  const fences = map.data?.geofences.features ?? [];
  const totalWaypoints = Object.values(waypointCache).reduce((n, w) => n + w.length, 0);

  // Every sector's planned path comes from the backend, so the step shows
  // which sectors have one before the operator reviews them.
  const sectorKey = sectors.map((s) => s.id).join(",");
  useEffect(() => {
    // Forget paths of sectors that no longer exist.
    setWaypointCache((cache) => {
      const ids = new Set(sectors.map((s) => s.id));
      const kept = Object.fromEntries(Object.entries(cache).filter(([id]) => ids.has(id)));
      return Object.keys(kept).length === Object.keys(cache).length ? cache : kept;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sectorKey]);
  useEffect(() => {
    const missing = sectors.filter((s) => !waypointCache[s.id]);
    if (missing.length === 0) return;
    const controller = new AbortController();
    for (const s of missing) {
      api
        .waypoints(mission.id, s.id, controller.signal)
        .then((w) => setWaypointCache((c) => ({ ...c, [s.id]: w })))
        .catch(() => undefined);
    }
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sectorKey, mission.id]);

  // A boundary being drawn is not saved until the operator saves it.
  useEffect(() => {
    setUnsaved(drawMode === "area" ? "The search area you are drawing" : drawMode === "fence" ? "The geofence you are drawing" : null);
    return () => setUnsaved(null);
  }, [drawMode]);

  const assignedCount = sectors.filter((s) => s.assigned_drone_uuid).length;
  const withPaths = sectors.filter((s) => (waypointCache[s.id]?.length ?? 0) > 0).length;
  // A step whose input does not exist yet cannot be worked on.
  const stepLock: Record<Step, string | null> = {
    details: null,
    area: null,
    aircraft: null,
    sectors: savedArea.length < 3 ? "Needs a saved search area" : null,
    waypoints: sectors.length === 0 ? "Needs search sectors" : null,
    geofence: null,
    preflight: null,
  };
  const stepSummary: Record<Step, string> = {
    details: mission.search_altitude_m ? `search ${mission.search_altitude_m} m` : "no search altitude",
    area: savedArea.length >= 3
      ? savedAreaM2 !== null
        ? formatArea(savedAreaM2)
        : `≈${formatArea(areaM2(savedArea))}`
      : drawMode === "area" ? "drawing, unsaved" : "not drawn",
    aircraft: assigned.length ? assigned.map((d) => d.drone_id).join(", ") : "none assigned",
    sectors: sectors.length ? `${sectors.length} · ${assignedCount} assigned` : "none",
    waypoints: sectors.length ? `${withPaths} of ${sectors.length} sectors` : "—",
    geofence: fences.length ? `${fences.length} attached` : drawMode === "fence" ? "drawing, unsaved" : "none",
    preflight: preflight
      ? preflight.result.ready
        ? "READY"
        : `${preflight.result.blocking_count} blocking`
      : "not run",
  };
  const stepState: Record<Step, "done" | "todo" | "warn"> = {
    details: mission.search_altitude_m ? "done" : "warn",
    area: savedArea.length >= 3 ? "done" : "todo",
    aircraft: assigned.length > 0 ? "done" : "todo",
    sectors: sectors.length > 0 && sectors.every((s) => s.assigned_drone_uuid) ? "done" : sectors.length > 0 ? "warn" : "todo",
    waypoints: sectors.length > 0 && withPaths === sectors.length ? "done" : totalWaypoints > 0 ? "warn" : "todo",
    geofence: fences.length > 0 ? "done" : "todo",
    preflight: preflight?.result.ready ? "done" : preflight ? "warn" : "todo",
  };

  const shapeDone = () => setDrawTool("polygon");
  const draft =
    drawMode === "area" && areaDraft
      ? { points: areaDraft, kind: "area" as const, editable: true, onChange: setAreaDraft, tool: drawTool, onShapeDone: shapeDone }
      : drawMode === "fence"
        ? { points: fenceDraft, kind: "fence" as const, editable: true, onChange: setFenceDraft, tool: drawTool, onShapeDone: shapeDone }
        : importPreview && !drawMode
          ? { points: importPreview, kind: "area" as const, editable: false, onChange: () => undefined }
          : null;
  const editing =
    drawMode === "area"
      ? { kind: "area" as const, points: areaDraft ?? [], history: areaHist, set: setAreaDraft }
      : drawMode === "fence"
        ? { kind: "fence" as const, points: fenceDraft, history: fenceHist, set: setFenceDraft }
        : null;
  useDrawKeys(Boolean(editing), editing?.points ?? [], editing?.history ?? areaHist, editing?.set ?? setAreaDraft, setDrawTool);
  const launchPoint = status.data?.launch_point ?? null;

  const steps: { id: Step; title: string; body: React.ReactNode }[] = [
    {
      id: "details",
      title: "Mission details",
      body: (
        <DetailsStep
          mission={mission}
          launch={status.data?.launch_point ?? null}
          readOnlyReason={readOnlyReason}
          picking={drawMode === "launch"}
          picked={launchPick}
          onPick={() => {
            setDrawMode(drawMode === "launch" ? null : "launch");
            setLaunchPick(null);
          }}
          onSaved={() => {
            setDrawMode(null);
            ui.mission.refreshAll();
          }}
        />
      ),
    },
    {
      id: "area",
      title: "Search area",
      body: (
        <>
        <MissionFileImport
          mission={mission}
          readOnlyReason={readOnlyReason ?? (drawMode === "area" ? "Finish or cancel the boundary you are drawing first." : null)}
          sectorCount={sectors.length}
          onPreview={setImportPreview}
          onApplied={refreshSetup}
        />
        <AreaStep
          mission={mission}
          saved={savedArea}
          savedAreaM2={savedAreaM2}
          draft={areaDraft}
          drawing={drawMode === "area"}
          sectorCount={sectors.length}
          launch={launchPoint}
          readOnlyReason={readOnlyReason}
          onStart={() => {
            areaHist.reset(savedArea);
            setDrawTool("polygon");
            setDrawMode("area");
          }}
          onChange={setAreaDraft}
          onCancel={() => {
            areaHist.reset(null);
            setDrawMode(null);
          }}
          onSaved={() => {
            areaHist.reset(null);
            setDrawMode(null);
            ui.mission.refreshAll();
          }}
          onGoto={(f) => setFocus(f)}
        />
        </>
      ),
    },
    {
      id: "aircraft",
      title: "Aircraft",
      body: <AircraftStep mission={mission} assigned={assigned.map((d) => d.drone_id)} readOnlyReason={readOnlyReason} onSaved={() => ui.mission.refreshAll()} />,
    },
    {
      id: "sectors",
      title: "Search sectors",
      body: (
        <>
        <AutoPlanPanel
          mission={mission}
          readOnlyReason={readOnlyReason}
          hasArea={savedArea.length >= 3}
          sectorCount={sectors.length}
          onPlanned={() => {
            setReviewSector(null);
            refreshSetup();
          }}
        />
        <SectorsStep
          mission={mission}
          sectors={sectors}
          hasArea={savedArea.length >= 3}
          assignedIds={assigned.map((d) => d.drone_id)}
          uuidToDrone={uuidToDrone}
          readOnlyReason={readOnlyReason}
          onChanged={() => {
            // Assigning a sector does not change its path; only sectors that
            // no longer exist (plan cleared or re-partitioned) are dropped,
            // and new sector ids are loaded by the effect above.
            setReviewSector(null);
            refreshSetup();
          }}
        />
        </>
      ),
    },
    {
      id: "waypoints",
      title: "Search paths",
      body: (
        <WaypointStep
          mission={mission}
          sectors={sectors}
          cache={waypointCache}
          review={reviewSector}
          readOnlyReason={readOnlyReason}
          onReview={setReviewSector}
          onGenerated={(sectorId, w) => {
            setWaypointCache((c) => ({ ...c, [sectorId]: w }));
            setReviewSector(sectorId);
          }}
        />
      ),
    },
    {
      id: "geofence",
      title: "Geofence",
      body: (
        <GeofenceStep
          mission={mission}
          attached={fences}
          draft={fenceDraft}
          drawing={drawMode === "fence"}
          searchArea={savedArea}
          readOnlyReason={readOnlyReason}
          launch={launchPoint}
          onStart={(seed) => {
            fenceHist.reset(seed);
            setDrawTool("polygon");
            setDrawMode("fence");
          }}
          onChange={setFenceDraft}
          onCancel={() => {
            fenceHist.reset([]);
            setDrawMode(null);
          }}
          onSaved={() => {
            fenceHist.reset([]);
            setDrawMode(null);
            ui.mission.refreshAll();
          }}
        />
      ),
    },
    {
      id: "preflight",
      title: "Preflight and approval",
      body: (
        <PreflightStep
          mission={mission}
          preflight={preflight}
          canOperate={ui.canOperate}
          roleReason={ui.roleReason}
          onResult={(result) => setPreflight({ result, at: Date.now() })}
        />
      ),
    },
  ];

  return (
    <>
      <div className="plan__mhead">
        <div>
          <h2 className="plan__h">{mission.name}</h2>
          <span className="muted small">created {fmtTime(mission.created_at, true)}</span>
        </div>
        <MissionStateChip state={mission.state} />
      </div>
      <MissionModeBar setup={setupQ} />
      {readOnlyReason ? <BlockedReason>{readOnlyReason}</BlockedReason> : null}
      <ErrorNotice error={map.error ?? status.error ?? sectorsQ.error} compact />
      <ol className="steps">
        {steps.map((s, i) => (
          <li key={s.id} className={`step step--${stepLock[s.id] ? "locked" : stepState[s.id]} ${step === s.id && !stepLock[s.id] ? "step--open" : ""}`}>
            <button
              type="button"
              className="step__h"
              onClick={() => setStep(s.id)}
              disabled={Boolean(stepLock[s.id])}
              title={stepLock[s.id] ?? undefined}
              aria-expanded={step === s.id}
            >
              <span className="step__n">{stepLock[s.id] ? <Icon name="shield" size={11} /> : stepState[s.id] === "done" ? <Icon name="check" size={12} /> : i + 1}</span>
              <span className="step__t">{s.title}</span>
              <span className="step__s">{stepLock[s.id] ?? stepSummary[s.id]}</span>
              <Icon name="chevron" size={13} className="step__c" />
            </button>
            {step === s.id && !stepLock[s.id] ? <div className="step__b">{s.body}</div> : null}
          </li>
        ))}
      </ol>
      {/* the map lives in the right column; rendered through a portal-free sibling */}
      <PlanMapPortal>
        <TacticalMap
          mapData={map.data ?? null}
          fleet={gcs.fleet}
          variant="panel"
          insetLeft={planInset}
          draft={draft}
          waypointPaths={
            reviewSector
              ? waypointCache[reviewSector]
                ? [waypointCache[reviewSector]]
                : null
              : sectors.map((s) => waypointCache[s.id] ?? []).filter((w) => w.length > 0)
          }
          fitKey={`${mission.id}`}
          focus={focus}
          onPick={
            drawMode === "launch"
              ? (p) => {
                  setLaunchPick(p);
                }
              : null
          }
          emptyState={
            drawMode === "area" ? null : (
              <div className="mapempty">
                <Icon name="edit" size={24} />
                <h2>No search area yet</h2>
                <p className="muted">
                  Open <strong>Search area</strong> and choose <em>Draw on map</em>, or enter coordinates. Use{" "}
                  <em>Centre map</em> to move to the operating area first.
                </p>
              </div>
            )
          }
        >
          {drawMode === "launch" ? (
            <div className="drawhint">
              <Icon name="crosshair" size={14} />
              Click the map to place the launch point.
            </div>
          ) : editing ? (
            <DrawToolbar
              kind={editing.kind}
              tool={drawTool}
              onTool={setDrawTool}
              points={editing.points}
              history={editing.history}
              onClear={() => editing.set([])}
            />
          ) : null}
        </TacticalMap>
      </PlanMapPortal>
    </>
  );
}

/** The plan's map belongs in the right-hand column of the workspace grid. */
function PlanMapPortal({ children }: { children: React.ReactNode }) {
  const slot = useContext(MapSlot);
  return slot ? createPortal(children, slot) : null;
}

/* -------------------------------------------------------------------------- */
/* steps                                                                      */
/* -------------------------------------------------------------------------- */

function DetailsStep({
  mission,
  launch,
  readOnlyReason,
  picking,
  picked,
  onPick,
  onSaved,
}: {
  mission: Mission;
  launch: { latitude: number; longitude: number } | null;
  readOnlyReason: string | null;
  picking: boolean;
  picked: LatLng | null;
  onPick: () => void;
  onSaved: () => void;
}) {
  const initial: DetailsDraft = {
    name: mission.name,
    description: mission.description ?? "",
    searchAlt: mission.search_altitude_m?.toString() ?? "",
    deliveryAlt: mission.delivery_altitude_m?.toString() ?? "",
    durationMin: mission.max_duration_s ? String(Math.round(mission.max_duration_s / 60)) : "",
    launchLat: launch?.latitude.toString() ?? "",
    launchLon: launch?.longitude.toString() ?? "",
  };
  const [draft, setDraft] = useState(initial);
  useEffect(() => {
    if (picked) setDraft((d) => ({ ...d, launchLat: picked.latitude.toString(), launchLon: picked.longitude.toString() }));
  }, [picked]);
  const errors = validateDetails(draft);
  const action = useAction<Mission>();
  const dirty = JSON.stringify(draft) !== JSON.stringify(initial);

  return (
    <div className="stack">
      <DetailsFields draft={draft} set={setDraft} errors={errors} />
      <div className="btnrow">
        <Button size="sm" icon="crosshair" variant={picking ? "primary" : "default"} onClick={onPick} disabledReason={readOnlyReason}>
          {picking ? "Picking launch point…" : "Pick launch point on map"}
        </Button>
        <span className="spacer" />
        <Button
          variant="primary"
          size="sm"
          busy={action.busy}
          disabledReason={readOnlyReason ?? (Object.keys(errors).length ? "Fix the highlighted fields." : !dirty ? "No changes to save." : null)}
          onClick={async () => {
            const body = detailsBody(draft);
            const ok = await action.run(() =>
              api.updateMission(mission.id, {
                ...body,
                launch_point: body.launch_point ?? undefined,
              }),
            );
            if (ok) onSaved();
          }}
        >
          Save details
        </Button>
      </div>
      {action.result && !action.error ? <Notice tone="ok" title="Saved to the backend" /> : null}
      <ErrorNotice error={action.error} />
    </div>
  );
}

function AreaStep({
  mission,
  saved,
  savedAreaM2,
  draft,
  drawing,
  sectorCount,
  launch,
  readOnlyReason,
  onStart,
  onChange,
  onCancel,
  onSaved,
  onGoto,
}: {
  mission: Mission;
  saved: LatLng[];
  savedAreaM2: number | null;
  draft: LatLng[] | null;
  drawing: boolean;
  sectorCount: number;
  launch: LatLng | null;
  readOnlyReason: string | null;
  onStart: () => void;
  onChange: (p: LatLng[]) => void;
  onCancel: () => void;
  onSaved: () => void;
  onGoto: (f: MapFocus) => void;
}) {
  const action = useAction<Mission>();
  const [gotoText, setGotoText] = useState("");
  const points = drawing && draft ? draft : saved;
  const problem = drawing ? polygonProblem(points) : null;
  const blocked =
    readOnlyReason ??
    (sectorCount > 0
      ? `${sectorCount} sector(s) were cut from the current area. Clear the sector plan before changing it.`
      : null);

  const parsedGoto = (() => {
    const parts = gotoText.split(/[ ,]+/).filter(Boolean).map(Number);
    if (parts.length !== 2 || parts.some((n) => !Number.isFinite(n))) return null;
    const [lat, lon] = parts as [number, number];
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) return null;
    return { lat, lon };
  })();

  return (
    <div className="stack">
      {saved.length >= 3 && !drawing ? (
        <>
          <BoundaryStats points={saved} launch={launch} metricAreaM2={savedAreaM2} />
          <LaunchDistanceCheck points={saved} launch={launch} />
        </>
      ) : !drawing ? (
        <p className="muted">No search area is stored for this mission.</p>
      ) : null}

      <div className="form__row form__row--end">
        <Field label="Centre map at (lat, lon)" hint="Move the map to the operating area before drawing" error={gotoText && !parsedGoto ? "Enter latitude, longitude" : null}>
          <input className="in mono" placeholder="12.9700, 77.5900" value={gotoText} onChange={(e) => setGotoText(e.target.value)} />
        </Field>
        <Button size="sm" disabledReason={parsedGoto ? null : "Enter a valid coordinate pair."} onClick={() => parsedGoto && onGoto({ latitude: parsedGoto.lat, longitude: parsedGoto.lon, zoom: 15, key: Date.now() })}>
          Centre
        </Button>
      </div>

      {drawing ? (
        <>
          <p className="small muted">
            Draw with the toolbar on the map: polygon, rectangle or circle. Drag points to adjust; drag a{" "}
            <strong>+</strong> handle to add one. Ctrl+Z undoes.
          </p>
          <BoundarySummary points={points} launch={launch} />
          <LaunchDistanceCheck points={points} launch={launch} />
          {problem ? <Notice tone="warn" title="Not a valid boundary yet">{problem}</Notice> : <Notice tone="ok" title="Boundary is valid" />}
          <BoundaryIO points={points} onImport={onChange} />
          <VertexTable points={points} onChange={onChange} />
          <ErrorNotice error={action.error} />
          <div className="btnrow">
            <Button variant="ghost" size="sm" onClick={onCancel}>
              Cancel
            </Button>
            <Button size="sm" variant="ghost" icon="trash" onClick={() => onChange([])} disabled={points.length === 0}>
              Clear points
            </Button>
            <span className="spacer" />
            <Button
              variant="primary"
              size="sm"
              busy={action.busy}
              disabledReason={blocked ?? problem}
              onClick={async () => {
                const ok = await action.run(() => api.updateMission(mission.id, { search_area: { points } }));
                if (ok) onSaved();
              }}
            >
              Save search area
            </Button>
          </div>
        </>
      ) : (
        <>
          <div className="btnrow">
            <Button icon="edit" size="sm" variant="primary" onClick={onStart} disabledReason={blocked}>
              {saved.length ? "Edit search area" : "Draw on map"}
            </Button>
          </div>
          <BlockedReason>{blocked}</BlockedReason>
        </>
      )}
    </div>
  );
}

function VertexTable({ points, onChange }: { points: LatLng[]; onChange: (p: LatLng[]) => void }) {
  const update = (i: number, key: keyof LatLng, text: string) => {
    const n = Number(text);
    if (!Number.isFinite(n)) return;
    onChange(points.map((p, j) => (j === i ? { ...p, [key]: n } : p)));
  };
  return (
    <div className="vtable">
      <div className="vtable__h">
        <span>#</span>
        <span>Latitude</span>
        <span>Longitude</span>
        <span />
      </div>
      {points.length === 0 ? <p className="muted small pad">Click the map to add the first point, or add one here.</p> : null}
      {points.map((p, i) => (
        <div className="vtable__r" key={i}>
          <span className="mono">{i + 1}</span>
          <input className="in in--sm mono" defaultValue={p.latitude} key={`la${i}-${p.latitude}`} onBlur={(e) => update(i, "latitude", e.target.value)} />
          <input className="in in--sm mono" defaultValue={p.longitude} key={`lo${i}-${p.longitude}`} onBlur={(e) => update(i, "longitude", e.target.value)} />
          <button type="button" className="iconbtn" title={`Delete point ${i + 1}`} onClick={() => onChange(points.filter((_, j) => j !== i))}>
            <Icon name="trash" size={13} />
          </button>
        </div>
      ))}
      {points.length > 0 ? (
        <button
          type="button"
          className="linkbtn"
          onClick={() => {
            const last = points[points.length - 1]!;
            onChange([...points, { latitude: last.latitude + 0.0005, longitude: last.longitude }]);
          }}
        >
          + Add point after #{points.length}
        </button>
      ) : null}
    </div>
  );
}

function AircraftStep({
  mission,
  assigned,
  readOnlyReason,
  onSaved,
}: {
  mission: Mission;
  assigned: string[];
  readOnlyReason: string | null;
  onSaved: () => void;
}) {
  const gcs = useGcs();
  const [chosen, setChosen] = useState<string[]>(assigned);
  useEffect(() => setChosen(assigned), [assigned.join(",")]); // eslint-disable-line react-hooks/exhaustive-deps
  const action = useAction();
  const added = chosen.filter((id) => !assigned.includes(id));

  return (
    <div className="stack">
      <p className="muted small">
        Aircraft assigned to the mission are the ones preflight checks and launch arms. Assignment can be made while
        aircraft are offline; preflight will report them.
      </p>
      <div className="checks-grid">
        {gcs.fleet.map((card) => {
          const isAssigned = assigned.includes(card.drone_id);
          const ready = readiness(card);
          return (
            <label key={card.drone_id} className={`ack ack--box acft ${isAssigned ? "ack--locked" : ""}`}>
              <input
                type="checkbox"
                checked={chosen.includes(card.drone_id)}
                disabled={isAssigned || Boolean(readOnlyReason)}
                onChange={(e) => setChosen((c) => (e.target.checked ? [...c, card.drone_id] : c.filter((x) => x !== card.drone_id)))}
              />
              <span className="acft__b">
                <span className="acft__h">
                  <strong>{card.drone_id}</strong>
                  <small className="muted">{card.role}</small>
                  {isAssigned ? <Chip tone="info">ASSIGNED</Chip> : null}
                  <span className="spacer" />
                  <Chip tone={ready.tone} title={ready.why}>{ready.label}</Chip>
                </span>
                <span className="acft__d">
                  <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
                  <IdentityChip card={card} />
                  <span className="small">
                    Battery <Value value={card.battery_percent} status={card.battery_status} unit="%" /> · GPS{" "}
                    <Value value={card.gps_fix} status={card.gps_status} />
                  </span>
                </span>
              </span>
            </label>
          );
        })}
      </div>
      <p className="muted small">
        Readiness here is what the aircraft is reporting now. Preflight makes the binding check. The backend has no un-assign
        endpoint, so assignment only adds aircraft.
      </p>
      <ErrorNotice error={action.error} />
      <div className="btnrow">
        <Button
          variant="primary"
          size="sm"
          busy={action.busy}
          disabledReason={readOnlyReason ?? (added.length === 0 ? "Select aircraft that are not yet assigned." : null)}
          onClick={async () => {
            const ok = await action.run(() => api.assignDrones(mission.id, chosen));
            if (ok) onSaved();
          }}
        >
          Assign {added.length ? added.join(", ") : "aircraft"}
        </Button>
      </div>
    </div>
  );
}

function SectorsStep({
  mission,
  sectors,
  hasArea,
  assignedIds,
  uuidToDrone,
  readOnlyReason,
  onChanged,
}: {
  mission: Mission;
  sectors: Sector[];
  hasArea: boolean;
  assignedIds: string[];
  uuidToDrone: Map<string, RegistryEntry>;
  readOnlyReason: string | null;
  onChanged: () => void;
}) {
  const gcs = useGcs();
  const scouts = gcs.fleet.filter((d) => d.role === "SCOUT");
  const assignedScouts = scouts.filter((d) => assignedIds.includes(d.drone_id));
  const [count, setCount] = useState(String(Math.max(1, assignedScouts.length || scouts.length || 1)));
  const [confirmClear, setConfirmClear] = useState(false);
  const partition = useAction();
  const clear = useAction();
  const assign = useAction();
  const autoAssign = useAction<Awaited<ReturnType<typeof api.autoAssignSectors>>>();
  const n = parseNumber(count);
  const countError = n === null || Number.isNaN(n) || !Number.isInteger(n) || n < 1 || n > 32 ? "1 to 32 sectors" : null;
  const started = sectors.some((s) => !["UNASSIGNED", "ASSIGNED"].includes(s.state));

  return (
    <div className="stack">
      {sectors.length === 0 ? (
        <>
          <p className="muted small">
            The backend partitions the saved boundary into approximately equal-area metric bands.
            Irregular bands may produce multiple connected sectors; inspect each sector and route before approval.
          </p>
          <div className="form__row form__row--end">
            <Field label="Number of sectors" error={countError}>
              <input className="in" inputMode="numeric" value={count} onChange={(e) => setCount(e.target.value)} />
            </Field>
            <Button
              variant="primary"
              size="sm"
              busy={partition.busy}
              disabledReason={readOnlyReason ?? (!hasArea ? "Save a search area first." : countError)}
              onClick={async () => {
                const ok = await partition.run(() => api.autoPartition(mission.id, n as number));
                if (ok) onChanged();
              }}
            >
              Generate sectors
            </Button>
          </div>
          <ErrorNotice error={partition.error} />
        </>
      ) : (
        <>
          <table className="tbl tbl--sectors">
            <thead>
              <tr>
                <th>Sector</th>
                <th>Area</th>
                <th>Route / workload</th>
                <th>Aircraft</th>
              </tr>
            </thead>
            <tbody>
              {sectors.map((s) => {
                const current = s.assigned_drone_uuid ? (uuidToDrone.get(s.assigned_drone_uuid)?.drone_id ?? "?") : "";
                return (
                  <tr key={s.id}>
                    <td>
                      <div className="tbl--sectors__id">
                        <span className="tbl--sectors__code mono">{s.sector_code}</span>
                        <Chip tone={s.state === "UNASSIGNED" ? "warn" : "info"}>{s.state}</Chip>
                      </div>
                    </td>
                    <td className="tbl--sectors__nowrap">{s.area_m2 ? formatArea(s.area_m2) : "--"}</td>
                    <td className="small">
                      {s.route_length_m == null
                        ? "Not generated"
                        : `${formatRouteDistance(s.route_length_m)}${s.estimated_duration_s == null ? " · length only" : ` · ≈${Math.round(s.estimated_duration_s / 60)} min`}`}
                    </td>
                    <td>
                      <select
                        className="in in--sm"
                        aria-label={`Aircraft for sector ${s.sector_code}`}
                        value={current}
                        disabled={Boolean(readOnlyReason) || assign.busy || !["UNASSIGNED", "ASSIGNED"].includes(s.state)}
                        onChange={async (e) => {
                          if (!e.target.value) return;
                          const ok = await assign.run(() => api.assignSector(mission.id, s.id, e.target.value));
                          if (ok) onChanged();
                        }}
                      >
                        <option value="">None</option>
                        {scouts.map((d) => (
                          <option key={d.drone_id} value={d.drone_id}>
                            {d.drone_id}
                            {assignedIds.includes(d.drone_id) ? "" : " (not on mission)"}
                          </option>
                        ))}
                      </select>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <ErrorNotice error={assign.error} />
          <ErrorNotice error={autoAssign.error} />
          {autoAssign.result ? (
            <Notice tone="info" title={autoAssign.result.message}>
              Assignment basis: {String(autoAssign.result.detail["workload_basis"] ?? "unknown").replaceAll("_", " ").toLowerCase()}.
              {autoAssign.result.detail["workload_basis"] === "GEOMETRIC_AREA_ONLY"
                ? " No route workload has been generated yet."
                : " This is a planning estimate, not flight-time validation."}
            </Notice>
          ) : null}
          <div className="btnrow">
            <Button
              size="sm"
              variant="primary"
              busy={autoAssign.busy}
              disabledReason={
                readOnlyReason ??
                (scouts.filter((scout) => scout.connection_state === "CONNECTED").length === 0
                  ? "No connected scouts are available for auto-assignment."
                  : started
                    ? "Started sector ownership cannot be changed here."
                    : null)
              }
              onClick={async () => {
                const result = await autoAssign.run(() => api.autoAssignSectors(mission.id));
                if (result) onChanged();
              }}
            >
              Balance across connected scouts
            </Button>
            <Button
              size="sm"
              variant="ghost"
              icon="trash"
              disabledReason={readOnlyReason ?? (started ? "Sectors that have been started cannot be deleted." : null)}
              onClick={() => setConfirmClear(true)}
            >
              Clear sector plan
            </Button>
          </div>
        </>
      )}
      {confirmClear ? (
        <ConfirmDialog
          title="Clear the sector plan?"
          body={`All ${sectors.length} sectors and their generated waypoints will be deleted so the area can be re-planned. Nothing has been flown.`}
          confirmLabel="Delete sectors"
          variant="danger"
          busy={clear.busy}
          error={clear.error}
          onClose={() => setConfirmClear(false)}
          onConfirm={async () => {
            const ok = await clear.run(() => api.clearSectors(mission.id));
            if (ok) {
              setConfirmClear(false);
              onChanged();
            }
          }}
        />
      ) : null}
    </div>
  );
}

function WaypointStep({
  mission,
  sectors,
  cache,
  review,
  readOnlyReason,
  onReview,
  onGenerated,
}: {
  mission: Mission;
  sectors: Sector[];
  cache: Record<string, Waypoint[]>;
  review: string | null;
  readOnlyReason: string | null;
  onReview: (id: string | null) => void;
  onGenerated: (sectorId: string, w: Waypoint[]) => void;
}) {
  const [mode, setMode] = useState<"fov" | "spacing">("fov");
  const [fov, setFov] = useState("62.2");
  const [overlap, setOverlap] = useState("20");
  const [spacing, setSpacing] = useState("40");
  const [speed, setSpeed] = useState("");
  const action = useAction<Waypoint[]>();

  const fovN = parseNumber(fov);
  const overlapN = parseNumber(overlap);
  const spacingN = parseNumber(spacing);
  const speedN = parseNumber(speed);
  const altitude = mission.search_altitude_m;
  const footprint = fovN && altitude ? 2 * altitude * Math.tan(((fovN as number) * Math.PI) / 360) : null;
  const derived = footprint && overlapN !== null && !Number.isNaN(overlapN) ? footprint * (1 - (overlapN as number) / 100) : null;

  const formError =
    mode === "fov"
      ? !altitude
        ? "Set a search altitude in Mission details; spacing is derived from it."
        : fovN === null || Number.isNaN(fovN) || fovN <= 0 || fovN >= 180
          ? "Camera field of view must be between 0 and 180°."
          : overlapN === null || Number.isNaN(overlapN) || overlapN < 0 || overlapN >= 90
            ? "Overlap must be 0–89%."
            : null
      : spacingN === null || Number.isNaN(spacingN) || spacingN <= 0 || spacingN > 500
        ? "Line spacing must be 0–500 m."
        : null;
  const speedError = speedN !== null && (Number.isNaN(speedN) || speedN <= 0 || speedN > 30) ? "0–30 m/s" : null;

  if (sectors.length === 0) return <p className="muted">Generate sectors first.</p>;

  const generate = async (sectorId: string) => {
    const body =
      mode === "fov"
        ? { horizontal_fov_deg: fovN as number, overlap_fraction: (overlapN as number) / 100 }
        : { line_spacing_m: spacingN as number };
    const w = await action.run(() => api.generateWaypoints(mission.id, sectorId, { ...body, ...(speedN ? { speed_mps: speedN } : {}) }));
    if (w) onGenerated(sectorId, w);
  };

  return (
    <div className="stack">
      <div className="seg seg--inline">
        <button type="button" className={`seg__b ${mode === "fov" ? "seg__b--on" : ""}`} onClick={() => setMode("fov")}>
          From camera footprint
        </button>
        <button type="button" className={`seg__b ${mode === "spacing" ? "seg__b--on" : ""}`} onClick={() => setMode("spacing")}>
          Explicit spacing
        </button>
      </div>
      {mode === "fov" ? (
        <div className="form__row">
          <Field label="Horizontal FOV (°)">
            <input className="in" inputMode="decimal" value={fov} onChange={(e) => setFov(e.target.value)} />
          </Field>
          <Field label="Side overlap (%)">
            <input className="in" inputMode="decimal" value={overlap} onChange={(e) => setOverlap(e.target.value)} />
          </Field>
        </div>
      ) : (
        <Field label="Line spacing (m)">
          <input className="in" inputMode="decimal" value={spacing} onChange={(e) => setSpacing(e.target.value)} />
        </Field>
      )}
      <Field label="Speed (m/s)" hint="Blank uses the aircraft's mission speed" error={speedError}>
        <input className="in" inputMode="decimal" value={speed} onChange={(e) => setSpeed(e.target.value)} />
      </Field>
      {mode === "fov" && derived ? (
        <p className="small muted">
          At {altitude} m the footprint is {footprint!.toFixed(1)} m wide; passes {derived.toFixed(1)} m apart (computed by the
          backend from the same inputs).
        </p>
      ) : null}
      <BlockedReason>{formError}</BlockedReason>
      <table className="tbl">
        <thead>
          <tr>
            <th>Sector</th>
            <th>Waypoints</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {sectors.map((s) => {
            const w = cache[s.id];
            return (
              <tr key={s.id} className={review === s.id ? "tbl__sel" : ""}>
                <td className="mono">{s.sector_code}</td>
                <td>
                  {!w ? (
                    <span className="muted">loading…</span>
                  ) : w.length === 0 ? (
                    <span className="muted">no path generated</span>
                  ) : (
                    `${w.length} · ${pathLength(w)}`
                  )}
                </td>
                <td className="tbl__act">
                  <Button size="sm" variant="ghost" icon="eye" onClick={() => onReview(review === s.id ? null : s.id)}>
                    {review === s.id ? "Hide" : "Review"}
                  </Button>
                  <Button
                    size="sm"
                    busy={action.busy}
                    disabledReason={readOnlyReason ?? formError ?? speedError ?? (!["UNASSIGNED", "ASSIGNED"].includes(s.state) ? "Sector already started." : null)}
                    onClick={() => void generate(s.id)}
                  >
                    {w && w.length ? "Regenerate" : "Generate"}
                  </Button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <ErrorNotice error={action.error} />
      {review && cache[review]?.length === 0 ? <Notice tone="warn" title="This sector has no generated path yet." /> : null}
    </div>
  );
}

function pathLength(w: Waypoint[]): string {
  const sorted = [...w].sort((a, b) => a.sequence - b.sequence);
  let m = 0;
  for (let i = 1; i < sorted.length; i += 1) {
    const a = sorted[i - 1]!;
    const b = sorted[i]!;
    const dLat = ((b.latitude - a.latitude) * Math.PI) / 180;
    const dLon = ((b.longitude - a.longitude) * Math.PI) / 180;
    const x = dLon * Math.cos(((a.latitude + b.latitude) * Math.PI) / 360);
    m += Math.sqrt(x * x + dLat * dLat) * 6_371_008.8;
  }
  return m >= 1000 ? `${(m / 1000).toFixed(2)} km` : `${Math.round(m)} m`;
}

function formatRouteDistance(metres: number): string {
  return metres >= 1000 ? `${(metres / 1000).toFixed(2)} km` : `${Math.round(metres)} m`;
}

function GeofenceStep({
  mission,
  attached,
  draft,
  drawing,
  searchArea,
  launch,
  readOnlyReason,
  onStart,
  onChange,
  onCancel,
  onSaved,
}: {
  mission: Mission;
  attached: GeoJSON.Feature[];
  draft: LatLng[];
  drawing: boolean;
  searchArea: LatLng[];
  launch: LatLng | null;
  readOnlyReason: string | null;
  onStart: (seed: LatLng[]) => void;
  onChange: (p: LatLng[]) => void;
  onCancel: () => void;
  onSaved: () => void;
}) {
  const [name, setName] = useState(`${mission.name} fence`);
  const [type, setType] = useState<"INCLUSION" | "EXCLUSION">("INCLUSION");
  const [maxAlt, setMaxAlt] = useState("120");
  const create = useAction();
  const upload = useAction<Awaited<ReturnType<typeof api.uploadGeofence>>>();
  const problem = drawing ? polygonProblem(draft) : null;
  const area = drawing ? areaM2(draft) : 0;
  const maxAltN = parseNumber(maxAlt);
  const altError = maxAltN !== null && (Number.isNaN(maxAltN) || maxAltN <= 0 || maxAltN > 1000) ? "0–1000 m" : null;
  const formError = !name.trim() ? "Name the geofence." : problem ?? (area > 0 && area < 100 ? "Geofence must be at least 100 m²." : null) ?? altError;

  return (
    <div className="stack">
      {attached.length ? (
        <ul className="plainlist">
          {attached.map((f, i) => {
            const p = (f.properties ?? {}) as Record<string, unknown>;
            return (
              <li key={i}>
                <Chip tone={p["fence_type"] === "EXCLUSION" ? "bad" : "warn"}>{String(p["fence_type"])}</Chip> <strong>{typeof p["name"] === "string" && p["name"] ? p["name"] : "unnamed fence"}</strong>
                {p["max_altitude_m"] ? <span className="muted"> · max {String(p["max_altitude_m"])} m</span> : null}
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="muted small">No geofence is attached. Preflight checks for one.</p>
      )}

      {drawing ? (
        <>
          <div className="form__row">
            <Field label="Name">
              <input className="in" value={name} maxLength={128} onChange={(e) => setName(e.target.value)} />
            </Field>
            <Field label="Type">
              <select className="in" value={type} onChange={(e) => setType(e.target.value as "INCLUSION" | "EXCLUSION")}>
                <option value="INCLUSION">Inclusion (stay inside)</option>
                <option value="EXCLUSION">Exclusion (keep out)</option>
              </select>
            </Field>
          </div>
          <Field label="Max altitude (m)" error={altError}>
            <input className="in" inputMode="decimal" value={maxAlt} onChange={(e) => setMaxAlt(e.target.value)} />
          </Field>
          <BoundarySummary points={draft} launch={launch} />
          <BoundaryIO points={draft} onImport={onChange} />
          <VertexTable points={draft} onChange={onChange} />
          <BlockedReason>{formError}</BlockedReason>
          <ErrorNotice error={create.error} />
          <div className="btnrow">
            <Button size="sm" variant="ghost" onClick={onCancel}>
              Cancel
            </Button>
            <span className="spacer" />
            <Button
              size="sm"
              variant="primary"
              busy={create.busy}
              disabledReason={readOnlyReason ?? formError}
              onClick={async () => {
                const fence = await create.run(async () => {
                  const g = await api.createGeofence({
                    name: name.trim(),
                    fence_type: type,
                    boundary: { points: draft },
                    max_altitude_m: maxAltN,
                  });
                  await api.attachGeofence(g.id, mission.id);
                  return g;
                });
                if (fence) onSaved();
              }}
            >
              Create and attach
            </Button>
          </div>
        </>
      ) : (
        <div className="btnrow">
          <Button size="sm" icon="edit" onClick={() => onStart([])} disabledReason={readOnlyReason}>
            Draw geofence
          </Button>
          <Button
            size="sm"
            onClick={() => onStart(searchArea)}
            disabledReason={readOnlyReason ?? (searchArea.length < 3 ? "No search area to copy." : null)}
            title="Start from the search-area outline, then move the points outward"
          >
            Start from search area
          </Button>
        </div>
      )}

      <div className="divider" />
      <ExecutionUnavailableNotice />
      <p className="small muted">
        Uploading would send the attached fence to every assigned aircraft. That aircraft operation is unavailable until backend execution authorization is implemented.
      </p>
      <ExecutionButton
        size="sm"
        icon="upload"
      >
        Upload to aircraft
      </ExecutionButton>
      <ErrorNotice error={upload.error} />
      {upload.result ? (
        <table className="tbl">
          <thead>
            <tr>
              <th>Aircraft</th>
              <th>Result</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {upload.result.results.map((r) => (
              <tr key={r.drone_id}>
                <td>{r.drone_id}</td>
                <td>
                  <Chip tone={r.acknowledged ? "info" : "bad"}>{r.acknowledged ? "ACCEPTED BY AUTOPILOT" : r.state}</Chip>
                </td>
                <td className="small">{r.detail ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </div>
  );
}

function PreflightStep({
  mission,
  preflight,
  canOperate,
  roleReason,
  onResult,
}: {
  mission: Mission;
  preflight: { result: Preflight; at: number } | null;
  canOperate: boolean;
  roleReason: string;
  onResult: (p: Preflight) => void;
}) {
  const run = useAction<Preflight>();
  const approval = useAction<MissionPlanReview>();
  const review = useQuery((signal) => api.missionReview(mission.id, signal), [mission.id], { intervalMs: 10_000 });
  const [acknowledged, setAcknowledged] = useState<Set<string>>(new Set());
  const [confirmApproval, setConfirmApproval] = useState(false);
  const [loaded, setLoaded] = useState<Set<string>>(new Set());
  const [kitMass, setKitMass] = useState("");
  const kitAircraft = review.data?.kit_aircraft ?? [];
  // An aircraft that can no longer carry a kit is not sent as loaded.
  const kits = kitChecklist(new Set(kitAircraft.filter((a) => !a.problem && loaded.has(a.drone_id)).map((a) => a.drone_id)), kitMass);
  const recordedKits = review.data?.kits?.loaded ?? [];
  const [, force] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => force((n) => n + 1), 5000);
    return () => window.clearInterval(id);
  }, []);

  const age = preflight ? Date.now() - preflight.at : null;
  const fresh = age !== null && age < PREFLIGHT_VALID_MS;
  const warnings = preflight?.result.checks.filter((check) => check.status === "WARN") ?? [];
  const requiredWarningIds = warnings.map((check) => check.acknowledgement_id).filter((id): id is string => Boolean(id));
  const allWarningsAcknowledged = requiredWarningIds.every((id) => acknowledged.has(id));
  const approvalBlocked = !canOperate
    ? roleReason
    : !PLANNING_STATES.has(mission.state)
      ? `Mission is ${mission.state}.`
      : !preflight
        ? "Run preflight first."
        : !preflight.result.ready
          ? `Preflight has ${preflight.result.blocking_count} blocking FAIL or UNKNOWN check(s). Resolve them and re-run.`
          : !fresh
            ? "Preflight result is older than 2 minutes. Re-run it."
            : !allWarningsAcknowledged
              ? "Review and acknowledge every current warning before approving this plan."
              : kits.error;

  useEffect(() => setAcknowledged(new Set()), [preflight?.result.generated_at]);

  const grouped = useMemo(() => {
    const out = new Map<string, Preflight["checks"]>();
    for (const c of preflight?.result.checks ?? []) {
      const key = c.drone ?? "Mission";
      out.set(key, [...(out.get(key) ?? []), c]);
    }
    return [...out.entries()];
  }, [preflight]);

  return (
    <div className="stack">
      <p className="small muted">
        Preflight reads the real aircraft — link, identity, GPS, battery, health, home position — and the plan. It
        sends no commands.
      </p>
      <p className="small muted">Preflight, operator approval, and execution authorization are separate. This step only records approval of the saved plan and current warnings; it does not upload, arm, take off, or authorize aircraft execution.</p>
      <div className="btnrow">
        <Button
          icon="refresh"
          size="sm"
          busy={run.busy}
          disabledReason={canOperate ? null : roleReason}
          onClick={async () => {
            const r = await run.run(() => api.preflight(mission.id));
            if (r) onResult(r);
          }}
        >
          {preflight ? "Re-run preflight" : "Run preflight"}
        </Button>
        {preflight ? (
          <Chip tone={preflight.result.ready ? "ok" : "bad"}>
            {preflight.result.ready
              ? `READY · ${preflight.result.warning_count} WARN`
              : `${preflight.result.failure_count} FAIL · ${preflight.result.unknown_count} UNKNOWN · ${preflight.result.warning_count} WARN`}
          </Chip>
        ) : null}
        {preflight ? <span className="muted small">{Math.round((age ?? 0) / 1000)}s ago</span> : null}
      </div>
      <ErrorNotice error={run.error} />
      {grouped.map(([group, checks]) => (
        <div key={group} className="pfgroup">
          <h4>{group}</h4>
          <ul className="checks">
            {checks.map((c, i) => (
              <li key={i}>
                <CheckBadge status={c.status} />
                <span className="checks__n">{humanize(c.check)}</span>
                <span className="checks__r">{c.reason ?? (c.status === "PASS" ? "" : "")}</span>
              </li>
            ))}
          </ul>
        </div>
      ))}
      {warnings.length ? (
        <div className="stack" aria-label="Warning acknowledgements">
          <h4>Review current warnings</h4>
          {warnings.map((warning) => (
            <label className="ack ack--box" key={warning.acknowledgement_id ?? warning.check}>
              <input
                type="checkbox"
                checked={Boolean(warning.acknowledgement_id && acknowledged.has(warning.acknowledgement_id))}
                disabled={!canOperate || !fresh || !warning.acknowledgement_id}
                onChange={(event) => setAcknowledged((current) => {
                  const next = new Set(current);
                  if (event.target.checked && warning.acknowledgement_id) next.add(warning.acknowledgement_id);
                  else if (warning.acknowledgement_id) next.delete(warning.acknowledgement_id);
                  return next;
                })}
              />
              <span>
                <strong>{warning.drone ? `${warning.drone} · ` : ""}{humanize(warning.check)}</strong>
                <small className="muted">{warning.reason ?? "Review this warning."}</small>
              </span>
            </label>
          ))}
        </div>
      ) : null}
      {kitAircraft.length ? (
        <div className="stack" aria-label="Kit checklist">
          <h4>Survivor kits loaded</h4>
          <p className="small muted">
            Tick an aircraft only after you have seen the kit fixed in its gripper. This is the only evidence that a kit is aboard: one
            kit per aircraft and flight, and none can be added after Start.
          </p>
          {kitAircraft.map((a) => (
            <label className="ack ack--box" key={a.drone_id}>
              <input
                type="checkbox"
                checked={!a.problem && loaded.has(a.drone_id)}
                disabled={!canOperate || Boolean(a.problem)}
                onChange={(event) => {
                  const on = event.target.checked;
                  setLoaded((current) => {
                    const next = new Set(current);
                    if (on) next.add(a.drone_id);
                    else next.delete(a.drone_id);
                    return next;
                  });
                }}
              />
              <span>
                <strong>{a.drone_id} carries a kit</strong>
                <small className="muted">
                  {a.problem ? `Cannot carry a kit: ${a.problem}` : `Capacity ${a.payload_capacity_g} g`}
                </small>
              </span>
            </label>
          ))}
          {kits.kits_loaded.length ? (
            <Field label="Kit mass, each (g)" error={kits.error}>
              <input className="in" inputMode="numeric" value={kitMass} onChange={(event) => setKitMass(event.target.value)} />
            </Field>
          ) : (
            <p className="small">No kit ticked: survivors can be found and confirmed, but no kit will be delivered in this run.</p>
          )}
        </div>
      ) : null}
      <div className="divider" />
      <Button variant="primary" icon="check" disabledReason={approvalBlocked} onClick={() => setConfirmApproval(true)}>
        Approve saved mission plan
      </Button>
      <BlockedReason>{approvalBlocked}</BlockedReason>
      <ErrorNotice error={approval.error ?? review.error} />
      <Notice
        tone={review.data?.operator_approved ? "ok" : "warn"}
        title={review.data?.operator_approved ? "Operator approval is current" : review.data?.stale_reason ?? "Plan approval required"}
      >
        <p className="small">
          Preflight: {review.data?.preflight_passed ? "PASSED" : "BLOCKED OR NOT CHECKED"} · Operator approval: {review.data?.operator_approved ? "APPROVED" : "NOT APPROVED"} · Execution authorization: NOT AUTHORIZED
        </p>
        {review.data?.approved_at ? <p className="small">Approved {fmtTime(review.data.approved_at, true)}. A plan or preflight evidence change makes this approval stale.</p> : null}
        {review.data?.approved_at ? (
          <p className="small">
            Kits recorded: {recordedKits.length ? `${recordedKits.map((k) => k.drone_id).join(", ")} (${review.data.kits?.kit_mass_g} g each)` : "none"}.
          </p>
        ) : null}
      </Notice>
      {confirmApproval ? (
        <ConfirmDialog
          title={`Approve ${mission.name}?`}
          body="The backend re-runs preflight and records your warning acknowledgements against this exact saved plan. This does not authorize or begin aircraft execution."
          acknowledgements={[
            "I reviewed every listed warning and approve this saved mission plan.",
            ...(kitAircraft.length
              ? [kits.kits_loaded.length ? `A kit of ${kits.kit_mass_g} g is fixed in the gripper of: ${kits.kits_loaded.join(", ")}.` : "No aircraft carries a kit; none will be delivered."]
              : []),
          ]}
          confirmLabel="Record plan approval"
          busy={approval.busy}
          error={approval.error}
          onClose={() => setConfirmApproval(false)}
          onConfirm={async () => {
            const result = await approval.run(() => api.approveMissionPlan(mission.id, requiredWarningIds, { kits_loaded: kits.kits_loaded, kit_mass_g: kits.kit_mass_g }));
            if (result) {
              setConfirmApproval(false);
              review.refresh();
            }
          }}
        />
      ) : null}
    </div>
  );
}

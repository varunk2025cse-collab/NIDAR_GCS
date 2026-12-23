/**
 * Console-wide context: who is signed in, which workspace is open, and which
 * mission the workspaces are looking at.
 *
 * The focused mission is, in order: the one the operator picked, the mission
 * the backend reports as active, or the most recent mission still being
 * planned. It is a viewing choice only -- it changes nothing on the backend.
 *
 * Mission data (map geometry, sectors, survivors, deliveries) is fetched once
 * here for the focused mission and shared, and re-fetched when the event
 * stream says something relevant changed.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { api } from "../api/client";
import type {
  DeliveryTask,
  MapResponse,
  Mission,
  MissionStatus,
  Operator,
  Sector,
  SectorCoverage,
  Survivor,
  SurvivorSummary,
} from "../api/types";
import { useQuery, type Query } from "../lib/query";
import { useGcs } from "./store";
import { confirmDiscard } from "./unsaved";

export type WorkspaceId =
  | "fly"
  | "hud"
  | "setup"
  | "overview"
  | "map"
  | "planning"
  | "ops"
  | "fleet"
  | "cameras"
  | "survivors"
  | "history"
  | "system";

export const ACTIVE_STATES = new Set([
  "ARMING",
  "TAKEOFF",
  "SEARCHING",
  "SURVIVOR_RESPONSE",
  "DELIVERY",
  "RTL",
  "PAUSED",
  "EMERGENCY",
]);
export const PLANNING_STATES = new Set(["DRAFT", "READY"]);
export const TERMINAL_STATES = new Set(["COMPLETED", "ABORTED", "PARTIAL_ABORT_FAILURE", "FAILED"]);

interface NavOptions {
  missionId?: string | null;
  droneId?: string | null;
  survivorId?: string | null;
  intent?: string | null;
}

interface ConsoleValue {
  operator: Operator | null;
  canOperate: boolean;
  isAdmin: boolean;
  roleReason: string;

  view: WorkspaceId;
  navigate: (view: WorkspaceId, options?: NavOptions) => void;
  /** One-shot hint for the target workspace, e.g. "create" for planning. */
  intent: string | null;
  consumeIntent: () => void;

  missions: Query<Mission[]>;
  focusMission: Mission | null;
  focusMissionId: string | null;
  pinMission: (missionId: string | null) => void;

  selectedDrone: string | null;
  selectDrone: (droneId: string | null) => void;
  selectedSurvivorId: string | null;
  selectSurvivor: (survivorId: string | null) => void;

  mission: MissionData;
}

export interface MissionData {
  map: Query<MapResponse>;
  status: Query<MissionStatus>;
  sectors: Query<Sector[]>;
  coverage: Query<SectorCoverage>;
  survivors: Query<Survivor[]>;
  survivorSummary: Query<SurvivorSummary>;
  deliveries: Query<DeliveryTask[]>;
  refreshAll: () => void;
}

const ConsoleContext = createContext<ConsoleValue | null>(null);

/** Event types after which mission data on screen is out of date. */
const MISSION_EVENT = /^(MISSION|SECTOR|SURVIVOR|DELIVERY|GEOFENCE|DETECTION)/;

export function ConsoleProvider({
  operator,
  children,
}: {
  operator: Operator | null;
  children: ReactNode;
}) {
  const gcs = useGcs();
  const [view, setView] = useState<WorkspaceId>("overview");
  const [intent, setIntent] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const [selectedDrone, setSelectedDrone] = useState<string | null>(null);
  const [selectedSurvivorId, setSelectedSurvivorId] = useState<string | null>(null);

  const missions = useQuery((signal) => api.missions(signal), [], { intervalMs: 15000 });

  const focusMission = useMemo<Mission | null>(() => {
    const list = missions.data ?? [];
    if (pinned) {
      return list.find((m) => m.id === pinned) ?? (gcs.mission?.id === pinned ? gcs.mission : null);
    }
    if (gcs.mission) return gcs.mission;
    const planned = list
      .filter((m) => PLANNING_STATES.has(m.state))
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
    return planned[0] ?? null;
  }, [pinned, missions.data, gcs.mission]);

  const focusMissionId = focusMission?.id ?? null;

  const map = useQuery(
    focusMissionId ? (signal) => api.missionMap(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 5000 },
  );
  const status = useQuery(
    focusMissionId ? (signal) => api.missionStatus(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 5000 },
  );
  const sectors = useQuery(
    focusMissionId ? (signal) => api.sectors(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 10000 },
  );
  const coverage = useQuery(
    focusMissionId ? (signal) => api.sectorCoverage(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 10000 },
  );
  const survivors = useQuery(
    focusMissionId ? (signal) => api.survivors(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 10000 },
  );
  const survivorSummary = useQuery(
    focusMissionId ? (signal) => api.survivorSummary(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 10000 },
  );
  const deliveries = useQuery(
    focusMissionId ? (signal) => api.deliveries(focusMissionId, signal) : null,
    [focusMissionId],
    { intervalMs: 10000 },
  );

  const refreshAll = useCallback(() => {
    map.refresh();
    status.refresh();
    sectors.refresh();
    coverage.refresh();
    survivors.refresh();
    survivorSummary.refresh();
    deliveries.refresh();
    missions.refresh();
  }, [map, status, sectors, coverage, survivors, survivorSummary, deliveries, missions]);

  // React to the event stream rather than waiting for the next poll.
  const refreshRef = useRef(refreshAll);
  refreshRef.current = refreshAll;
  const latest = gcs.events[0];
  const latestKey = latest ? `${latest.event_type}@${latest.occurred_at}` : "";
  useEffect(() => {
    if (!latest || !MISSION_EVENT.test(latest.event_type)) return;
    const timer = window.setTimeout(() => refreshRef.current(), 250);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [latestKey]);

  const navigate = useCallback((next: WorkspaceId, options: NavOptions = {}) => {
    // Leaving a workspace mid-drawing would silently drop the drawing.
    if (!confirmDiscard()) return;
    if (options.missionId !== undefined) setPinned(options.missionId);
    if (options.droneId !== undefined) setSelectedDrone(options.droneId);
    if (options.survivorId !== undefined) setSelectedSurvivorId(options.survivorId);
    setIntent(options.intent ?? null);
    setView(next);
  }, []);

  const role = operator?.role ?? null;
  const canOperate = role === "ADMIN" || role === "OPERATOR";
  const value: ConsoleValue = {
    operator,
    canOperate,
    isAdmin: role === "ADMIN",
    roleReason: canOperate
      ? ""
      : `Your role (${role ?? "unknown"}) is read-only. OPERATOR or ADMIN is required.`,
    view,
    navigate,
    intent,
    consumeIntent: () => setIntent(null),
    missions,
    focusMission,
    focusMissionId,
    pinMission: setPinned,
    selectedDrone: selectedDrone ?? gcs.fleet[0]?.drone_id ?? null,
    selectDrone: setSelectedDrone,
    selectedSurvivorId,
    selectSurvivor: setSelectedSurvivorId,
    mission: { map, status, sectors, coverage, survivors, survivorSummary, deliveries, refreshAll },
  };

  return <ConsoleContext.Provider value={value}>{children}</ConsoleContext.Provider>;
}

export function useConsole(): ConsoleValue {
  const context = useContext(ConsoleContext);
  if (!context) throw new Error("useConsole must be used inside <ConsoleProvider>");
  return context;
}

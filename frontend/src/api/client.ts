/**
 * REST client.
 *
 * Two things this deliberately does NOT do:
 *
 *  - It never invents a fallback value when a request fails. A failed fetch
 *    surfaces as an error the panel renders as unavailable; it does not quietly
 *    degrade to stale or default data.
 *  - It never treats an accepted command as a completed one. Command endpoints
 *    return a command record; the caller must follow its lifecycle.
 */

import type {
  ActiveAlert,
  AutopilotConfig,
  AlertRecord,
  AuditEntry,
  CalibrationState,
  Camera,
  CommandOutcome,
  CommandRecord,
  DashboardResponse,
  DeliveryDetail,
  DeliveryDispatch,
  DeliverySafety,
  DeliveryTask,
  MissionDeliveries,
  DeliveryCalibration,
  DispatcherStatus,
  DroneDetail,
  DroneHealth,
  EventRecord,
  FleetResponse,
  Geofence,
  GeofenceUploadResult,
  LatLng,
  LaunchAreaView,
  MapResponse,
  MissionBudget,
  MessageResponse,
  Mission,
  MissionCreate,
  MissionPlanReview,
  MissionStatus,
  MissionUpdate,
  Operator,
  OperatorRecord,
  OperatorRole,
  Preflight,
  RegistryEntry,
  Sector,
  SectorCoverage,
  Survivor,
  SurvivorSummary,
  SurvivorDetail,
  SurvivorEvidence,
  SystemHealth,
  TelemetryHistory,
  TokenResponse,
  VideoSummary,
  PlaybackSession,
  RecentDetection,
  Waypoint,
  WorkflowResult,
  ReassignmentProposal,
  ScoutAvailability,
  AutoPlanResult,
  BoundaryImportResult,
  DecisionLog,
  MissionSetup,
} from "./types";

const BASE = import.meta.env.VITE_API_BASE ?? "/api/v1";
const TOKEN_KEY = "nidar.gcs.token";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: unknown;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/* -------------------------------------------------------------------------- */
/* token storage                                                              */
/* -------------------------------------------------------------------------- */

let memoryToken: string | null = null;

export function getToken(): string | null {
  if (memoryToken) return memoryToken;
  try {
    memoryToken = window.sessionStorage.getItem(TOKEN_KEY);
  } catch {
    // Private mode or blocked storage. The token simply does not survive a
    // reload; the operator logs in again. Never a crash mid-mission.
    memoryToken = null;
  }
  return memoryToken;
}

export function setToken(token: string | null): void {
  memoryToken = token;
  try {
    if (token) window.sessionStorage.setItem(TOKEN_KEY, token);
    else window.sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* in-memory only */
  }
}

/* -------------------------------------------------------------------------- */
/* core request                                                               */
/* -------------------------------------------------------------------------- */

type Method = "GET" | "POST" | "PATCH" | "DELETE";

interface RequestOptions {
  method?: Method;
  body?: unknown;
  /** Operations that could move an aircraft must be replay-safe. */
  idempotencyKey?: string;
  signal?: AbortSignal;
  /** Treat these statuses as data rather than throwing (e.g. 409 calibration). */
  allowStatus?: number[];
}

export interface Result<T> {
  status: number;
  data: T;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<Result<T>> {
  const { method = "GET", body, idempotencyKey, signal, allowStatus = [] } = options;

  const headers: Record<string, string> = { Accept: "application/json" };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  // A file upload sets its own multipart boundary; everything else is JSON.
  const multipart = typeof FormData !== "undefined" && body instanceof FormData;
  if (body !== undefined && !multipart) headers["Content-Type"] = "application/json";
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : multipart ? (body as FormData) : JSON.stringify(body),
      signal,
    });
  } catch (cause) {
    // The ground station is unreachable. Say exactly that -- do not let a
    // network failure be mistaken for "the drone reports nothing".
    throw new ApiError(0, "GCS_UNREACHABLE", "Cannot reach the GCS backend", cause);
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }

  if (!response.ok && !allowStatus.includes(response.status)) {
    if (response.status === 401 && token) {
      // An expired or revoked session: return to sign-in rather than leave
      // every panel failing silently behind a console that looks signed in.
      setToken(null);
      window.dispatchEvent(new Event("gcs:unauthenticated"));
    }
    const envelope = (payload ?? {}) as {
      error?: { code?: string; message?: string; details?: unknown };
      detail?: unknown;
    };
    const code = envelope.error?.code ?? `HTTP_${response.status}`;
    const message =
      envelope.error?.message ??
      (typeof envelope.detail === "string" ? envelope.detail : response.statusText) ??
      "Request failed";
    throw new ApiError(response.status, code, message, envelope.error?.details ?? envelope.detail);
  }

  return { status: response.status, data: payload as T };
}

async function get<T>(path: string, signal?: AbortSignal, allowStatus?: number[]): Promise<T> {
  return (await request<T>(path, { signal, allowStatus })).data;
}

async function send<T>(method: Method, path: string, body?: unknown, idempotent = false): Promise<T> {
  return (
    await request<T>(path, {
      method,
      body,
      idempotencyKey: idempotent ? crypto.randomUUID() : undefined,
    })
  ).data;
}

/* -------------------------------------------------------------------------- */
/* endpoints                                                                  */
/* -------------------------------------------------------------------------- */

/** An authenticated evidence image as an object URL (``evidence:D1/<id>`` references). */
export async function evidenceObjectUrl(reference: string, signal?: AbortSignal): Promise<string> {
  const m = /^evidence:([A-Za-z0-9._-]+)\/([A-Za-z0-9._-]+)$/.exec(reference);
  if (!m) throw new ApiError(0, "BAD_REFERENCE", `Not a GCS evidence reference: ${reference}`);
  const token = getToken();
  const response = await fetch(`${BASE}/survivors/evidence/${m[1]}/${m[2]}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    signal,
  });
  if (!response.ok) throw new ApiError(response.status, `HTTP_${response.status}`, "Evidence image not available");
  return URL.createObjectURL(await response.blob());
}

export const api = {
  // -- scout availability and sector reassignment ---------------------------
  scoutAvailability: (signal?: AbortSignal) => get<ScoutAvailability[]>("/reassignment/scouts", signal),
  reassignments: (missionId?: string, signal?: AbortSignal) =>
    get<ReassignmentProposal[]>(`/reassignment/proposals${missionId ? `?mission_id=${encodeURIComponent(missionId)}` : ""}`, signal),
  approveReassignment: (id: string) => send<ReassignmentProposal>("POST", `/reassignment/proposals/${id}/approve`),
  rejectReassignment: (id: string, reason: string) => send<ReassignmentProposal>("POST", `/reassignment/proposals/${id}/reject`, { reason }),
  reevaluateReassignment: (id: string) => send<ReassignmentProposal>("POST", `/reassignment/proposals/${id}/reevaluate`),
  markScoutUnavailable: (drone: string, reason: string) => send<unknown>("POST", `/reassignment/scouts/${drone}/unavailable`, { reason }),
  acceptScoutRecovery: (drone: string) => send<ScoutAvailability>("POST", `/reassignment/scouts/${drone}/accept-recovery`),
  async login(username: string, password: string): Promise<TokenResponse> {
    const { data } = await request<TokenResponse>("/auth/login", {
      method: "POST",
      body: { username, password },
    });
    setToken(data.access_token);
    return data;
  },

  logout(): void {
    // Best effort: revoke server-side, then forget the token regardless.
    void request("/auth/logout", { method: "POST" }).catch(() => undefined);
    setToken(null);
  },

  me: (signal?: AbortSignal) => get<Operator>("/auth/me", signal),
  changePassword: (current_password: string, new_password: string) =>
    send<MessageResponse>("POST", "/auth/password", { current_password, new_password }),
  operators: (signal?: AbortSignal) => get<OperatorRecord[]>("/auth/operators", signal),
  createOperator: (body: { username: string; password: string; full_name?: string | null; role: OperatorRole }) =>
    send<OperatorRecord>("POST", "/auth/operators", body),
  updateOperator: (id: string, body: { full_name?: string | null; role?: OperatorRole; is_active?: boolean }) =>
    send<OperatorRecord>("PATCH", `/auth/operators/${id}`, body),

  /* ---- live state -------------------------------------------------------- */

  dashboard: (signal?: AbortSignal) => get<DashboardResponse>("/dashboard", signal),
  fleet: (signal?: AbortSignal) => get<FleetResponse>("/drones", signal),
  /** Re-read ArduPilot safety parameters (PARAM_REQUEST_READ only; changes nothing). */
  refreshAutopilotConfig: (id: string) =>
    send<AutopilotConfig>("POST", `/drones/${encodeURIComponent(id)}/autopilot-config/refresh`),
  registry: (signal?: AbortSignal) => get<RegistryEntry[]>("/drones/registry", signal),
  drone: (droneId: string, signal?: AbortSignal) => get<DroneDetail>(`/drones/${droneId}`, signal),
  /** Current telemetry of one aircraft, every field with its own freshness. */
  droneTelemetry: (droneId: string, signal?: AbortSignal) =>
    get<DroneDetail>(`/drones/${encodeURIComponent(droneId)}/telemetry`, signal),
  droneHealth: (droneId: string, signal?: AbortSignal) =>
    get<DroneHealth>(`/drones/${droneId}/health`, signal),
  droneCommands: (droneId: string, signal?: AbortSignal) =>
    get<CommandRecord[]>(`/drones/${droneId}/commands?limit=100`, signal),
  telemetryHistory: (droneId: string, signal?: AbortSignal) =>
    get<TelemetryHistory>(`/drones/${droneId}/telemetry/history`, signal),

  systemHealth: (signal?: AbortSignal) => get<SystemHealth>("/system/health", signal, [503]),
  systemStatus: (signal?: AbortSignal) => get<Record<string, unknown>>("/system/status", signal),

  /**
   * Delivery readiness. The backend answers 409 while the energy model is
   * UNCALIBRATED, which is a legitimate state and not an error -- the console
   * must surface it up front rather than at the moment aid is needed.
   */
  async calibration(signal?: AbortSignal): Promise<DeliveryCalibration> {
    const { status, data } = await request<CalibrationState>("/system/calibration", {
      signal,
      allowStatus: [409],
    });
    // Calibration is true only when the status is successful and the body agrees.
    return {
      calibrated: status === 200 && data?.calibrated !== false,
      delivery_dispatch_enabled: data?.delivery_dispatch_enabled === true,
      allow_uncalibrated_delivery: data?.allow_uncalibrated_delivery === true,
      state: data ?? { calibrated: false },
    };
  },

  cameras: (signal?: AbortSignal) => get<Camera[]>("/video/cameras", signal),
  videoSummary: (signal?: AbortSignal) => get<VideoSummary>("/video/summary", signal),
  refreshStreams: () => send<VideoSummary>("POST", "/video/refresh"),
  /** A short-lived, camera-bound admission to the camera's gateway. */
  cameraSession: (cameraId: string) => send<PlaybackSession>("POST", `/video/cameras/${encodeURIComponent(cameraId)}/session`),
  recentDetections: (windowS: number, signal?: AbortSignal) =>
    get<RecentDetection[]>(`/video/detections/recent?window_s=${windowS}`, signal),

  /* ---- missions ---------------------------------------------------------- */

  missions: (signal?: AbortSignal) => get<Mission[]>("/missions?limit=200", signal),
  activeMission: (signal?: AbortSignal) => get<Mission | null>("/missions/active", signal),
  mission: (id: string, signal?: AbortSignal) => get<Mission>(`/missions/${id}`, signal),
  // -- mission setup (Stage C): boundary file, automatic plan, mode, decisions
  importBoundary: (id: string, file: File, opts: { apply: boolean; csvLatitude?: string; csvLongitude?: string; csvRole?: string }) => {
    const form = new FormData();
    form.append("file", file);
    if (opts.csvLatitude) form.append("csv_latitude", opts.csvLatitude);
    if (opts.csvLongitude) form.append("csv_longitude", opts.csvLongitude);
    if (opts.csvRole) form.append("csv_role", opts.csvRole);
    return send<BoundaryImportResult>("POST", `/missions/${id}/boundary-import?apply=${opts.apply ? "true" : "false"}`, form);
  },
  autoPlan: (id: string, body: { line_spacing_m: number; speed_mps?: number; altitude_m?: number }) =>
    send<AutoPlanResult>("POST", `/missions/${id}/auto-plan`, body),
  missionSetup: (id: string, signal?: AbortSignal) => get<MissionSetup>(`/missions/${id}/setup`, signal),
  missionDecisions: (id: string, signal?: AbortSignal) => get<DecisionLog>(`/missions/${id}/decisions`, signal),
  missionStatus: (id: string, signal?: AbortSignal) =>
    get<MissionStatus>(`/missions/${id}/state`, signal),
  missionMap: (id: string, signal?: AbortSignal) => get<MapResponse>(`/missions/${id}/map`, signal),
  missionBudget: (id: string, signal?: AbortSignal) => get<MissionBudget>(`/missions/${id}/budget`, signal),
  launchArea: (id: string, signal?: AbortSignal) => get<LaunchAreaView>(`/missions/${id}/launch-area`, signal),
  missionTimeline: (id: string, signal?: AbortSignal) =>
    get<{ mission_id: string; count: number; events: TimelineEntry[] }>(
      `/missions/${id}/timeline?limit=500`,
      signal,
    ),
  createMission: (body: MissionCreate) => send<Mission>("POST", "/missions", body),
  updateMission: (id: string, body: MissionUpdate) => send<Mission>("PATCH", `/missions/${id}`, body),
  assignDrones: (id: string, drone_ids: string[]) =>
    send<MessageResponse>("POST", `/missions/${id}/drones`, { drone_ids }),
  preflight: (id: string) => send<Preflight>("POST", `/missions/${id}/preflight`, {}),
  missionReview: (id: string, signal?: AbortSignal) => get<MissionPlanReview>(`/missions/${id}/review`, signal),
  approveMissionPlan: (id: string, acknowledged_warning_ids: string[], kits: { kits_loaded: string[]; kit_mass_g: number | null }) =>
    send<MissionPlanReview>("POST", `/missions/${id}/review`, { acknowledged_warning_ids, ...kits }),

  startMission: (id: string) =>
    send<{ workflow: WorkflowResult; preflight: Preflight }>("POST", `/missions/${id}/start`, {}, true),
  pauseMission: (id: string) => send<WorkflowResult>("POST", `/missions/${id}/pause`, {}, true),
  resumeMission: (id: string) => send<WorkflowResult>("POST", `/missions/${id}/resume`, {}, true),
  rtlAll: (id: string) => send<WorkflowResult>("POST", `/missions/${id}/rtl-all`, {}, true),
  abortMission: (id: string, reason: string) =>
    send<WorkflowResult>("POST", `/missions/${id}/abort`, { reason }, true),
  completeMission: (id: string) => send<Mission>("POST", `/missions/${id}/complete`, {}),

  /* ---- sectors ------------------------------------------------------------ */

  sectors: (id: string, signal?: AbortSignal) => get<Sector[]>(`/missions/${id}/sectors`, signal),
  sectorCoverage: (id: string, signal?: AbortSignal) =>
    get<SectorCoverage>(`/missions/${id}/sectors/coverage`, signal),
  autoPartition: (id: string, sector_count: number, prefix = "S") =>
    send<Sector[]>("POST", `/missions/${id}/sectors/auto-partition`, { sector_count, prefix }),
  clearSectors: (id: string) => send<MessageResponse>("DELETE", `/missions/${id}/sectors`),
  assignSector: (id: string, sectorId: string, drone_id: string) =>
    send<Sector>("POST", `/missions/${id}/sectors/${sectorId}/assign`, { drone_id }),
  autoAssignSectors: (id: string) => send<MessageResponse>("POST", `/missions/${id}/sectors/auto-assign`),
  releaseSector: (id: string, sectorId: string, reason: string) =>
    send<Sector>(
      "POST",
      `/missions/${id}/sectors/${sectorId}/release?reason=${encodeURIComponent(reason)}`,
    ),
  generateWaypoints: (
    id: string,
    sectorId: string,
    body: { line_spacing_m?: number; horizontal_fov_deg?: number; overlap_fraction?: number; altitude_m?: number; speed_mps?: number },
  ) => send<Waypoint[]>("POST", `/missions/${id}/sectors/${sectorId}/waypoints`, body),
  waypoints: (id: string, sectorId: string, signal?: AbortSignal) =>
    get<Waypoint[]>(`/missions/${id}/sectors/${sectorId}/waypoints`, signal),
  startSector: (id: string, sectorId: string) =>
    send<Record<string, unknown>>("POST", `/missions/${id}/sectors/${sectorId}/start`, {}),
  syncProgress: (id: string) => send<MessageResponse>("POST", `/missions/${id}/sectors/sync-progress`),

  /* ---- geofences ---------------------------------------------------------- */

  geofences: (signal?: AbortSignal) => get<Geofence[]>("/geofences", signal),
  missionGeofences: (id: string, signal?: AbortSignal) =>
    get<GeoJSON.FeatureCollection>(`/geofences/missions/${id}/geojson`, signal),
  createGeofence: (body: {
    name: string;
    fence_type: "INCLUSION" | "EXCLUSION";
    boundary: { points: LatLng[] };
    min_altitude_m?: number | null;
    max_altitude_m?: number | null;
  }) => send<Geofence>("POST", "/geofences", body),
  attachGeofence: (geofenceId: string, missionId: string) =>
    send<MessageResponse>("POST", `/geofences/${geofenceId}/attach/${missionId}`),
  uploadGeofence: (missionId: string) =>
    send<GeofenceUploadResult>("POST", `/geofences/missions/${missionId}/upload`),

  /* ---- aircraft commands. Each returns a command record, never "done". --- */

  droneCommand(
    droneId: string,
    command: "arm" | "disarm" | "land" | "rtl" | "hold",
    body: { mission_id?: string | null; reason?: string } = {},
  ) {
    return send<CommandOutcome>("POST", `/drones/${droneId}/${command}`, body, true);
  },
  takeoff: (droneId: string, altitude_m: number, mission_id?: string | null) =>
    send<CommandOutcome>("POST", `/drones/${droneId}/takeoff`, { altitude_m, mission_id }, true),
  goto: (
    droneId: string,
    body: { latitude: number; longitude: number; absolute_altitude_m: number; mission_id?: string | null },
  ) => send<CommandOutcome>("POST", `/drones/${droneId}/goto`, body, true),

  /* ---- survivors ---------------------------------------------------------- */

  survivors: (missionId?: string | null, signal?: AbortSignal) =>
    get<Survivor[]>(`/survivors?limit=1000${missionId ? `&mission_id=${missionId}` : ""}`, signal),
  survivorSummary: (missionId: string, signal?: AbortSignal) =>
    get<SurvivorSummary>(`/survivors/summary?mission_id=${encodeURIComponent(missionId)}`, signal),
  survivor: (id: string, signal?: AbortSignal) => get<SurvivorDetail>(`/survivors/${id}`, signal),
  /** Stage E5: read-only evidence chain (which detections count and why). */
  survivorEvidence: (id: string, signal?: AbortSignal) =>
    get<SurvivorEvidence>(`/survivors/${id}/evidence`, signal),
  confirmSurvivor: (id: string, notes: string | null) =>
    send<Survivor>("POST", `/survivors/${id}/confirm`, { notes }),
  rejectSurvivor: (id: string, reason: string) =>
    send<Survivor>("POST", `/survivors/${id}/reject`, { reason }),
  markDuplicate: (id: string, primary_survivor_id: string) =>
    send<Survivor>("POST", `/survivors/${id}/duplicate`, { primary_survivor_id }),

  /* ---- deliveries --------------------------------------------------------- */

  deliveries: (missionId?: string | null, signal?: AbortSignal) =>
    get<DeliveryTask[]>(`/deliveries?limit=500${missionId ? `&mission_id=${missionId}` : ""}`, signal),
  deliveryProgress: (missionId: string, signal?: AbortSignal) =>
    get<MissionDeliveries>(`/missions/${missionId}/delivery-progress`, signal),
  delivery: (id: string, signal?: AbortSignal) => get<DeliveryDetail>(`/deliveries/${id}`, signal),
  deliverySafety: (id: string, signal?: AbortSignal) =>
    get<DeliverySafety>(`/deliveries/${id}/safety`, signal),
  dispatcherStatus: (signal?: AbortSignal) => get<DispatcherStatus>("/deliveries/dispatcher/status", signal),
  createDelivery: (body: {
    survivor_id: string;
    drone_id?: string | null;
    payload_type?: string | null;
    payload_mass_g?: number | null;
    dispatch_immediately: boolean;
  }) => send<DeliveryDispatch>("POST", "/deliveries", body, true),
  dispatchDelivery: (id: string) => send<DeliveryDispatch>("POST", `/deliveries/${id}/dispatch`, {}, true),
  /**
   * Opens the release window (AT_TARGET -> DELIVERY_INITIATED) and waits for a
   * confirmation provider. The backend sends NO actuator command; whatever
   * physically releases the payload is outside this call.
   */
  openReleaseWindow: (id: string, confirmation_timeout_s: number) =>
    send<Record<string, unknown>>("POST", `/deliveries/${id}/release`, { confirmation_timeout_s }),
  confirmDelivery: (id: string, confirmed: boolean, detail: string) =>
    send<DeliveryTask>("POST", `/deliveries/${id}/confirm`, { source: "OPERATOR", confirmed, detail }),
  cancelDelivery: (id: string, reason: string) =>
    send<DeliveryTask>("POST", `/deliveries/${id}/cancel`, { reason }),

  /* ---- alerts, events, audit ---------------------------------------------- */

  activeAlerts: (signal?: AbortSignal) => get<ActiveAlert[]>("/alerts/active", signal),
  alerts: (query: string, signal?: AbortSignal) => get<AlertRecord[]>(`/alerts?${query}`, signal),
  acknowledgeAlert: (id: string) => send<MessageResponse>("POST", `/alerts/${id}/acknowledge`),
  events: (query: string, signal?: AbortSignal) => get<EventRecord[]>(`/events?${query}`, signal),
  audit: (query: string, signal?: AbortSignal) => get<AuditEntry[]>(`/audit?${query}`, signal),
};

export interface TimelineEntry {
  occurred_at: string;
  event_type: string;
  severity: string;
  message: string;
  drone_uuid: string | null;
  data: Record<string, unknown>;
}

/**
 * Websocket URL for a channel. It never carries the token: URLs end up in
 * access logs and proxy logs. Send {@link wsAuthFrame} as the first frame.
 */
export function wsUrl(path: string): string {
  const base = import.meta.env.VITE_WS_BASE;
  const origin = base ?? `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}`;
  return `${origin}${path}`;
}

/** The first frame every socket must send; null when signed out. */
export function wsAuthFrame(): string | null {
  const token = getToken();
  return token ? JSON.stringify({ action: "authenticate", token }) : null;
}

/**
 * Types mirrored from the backend's OpenAPI schema (`app/schemas/`).
 *
 * The rule the whole backend is built around shows up here as a type:
 * every measured quantity is `number | null`, and every one of them has a
 * companion `*_status` string. `null` is not "zero" and not "unknown yet" --
 * it means the aircraft has not told us, and the UI must say so.
 */

export type Freshness = "FRESH" | "STALE" | "NO_DATA";

export type ConnectionState =
  | "DISCOVERING"
  | "CONNECTING"
  | "IDENTIFYING"
  | "CONNECTED"
  | "DEGRADED"
  | "DISCONNECTED"
  | "ERROR";

export type DroneRole = "SCOUT" | "DELIVERY";

export type IdentityStatus = "VERIFIED" | "NOT_PROBED" | "UNVERIFIED" | "REJECTED";

export type MissionState =
  | "DRAFT"
  | "READY"
  | "PRECHECK"
  | "ARMING"
  | "TAKEOFF"
  | "SEARCHING"
  | "SURVIVOR_RESPONSE"
  | "DELIVERY"
  | "RTL"
  | "COMPLETED"
  | "PAUSED"
  | "ABORTING"
  | "ABORTED"
  | "PARTIAL_ABORT_FAILURE"
  | "FAILED"
  | "EMERGENCY";

export type SectorState =
  | "UNASSIGNED"
  | "ASSIGNED"
  | "IN_PROGRESS"
  | "COMPLETED"
  | "BLOCKED"
  | "ABORTED";

export type SurvivorState =
  | "DETECTED"
  | "VALIDATING"
  | "CONFIRMED"
  | "PENDING_DELIVERY"
  | "ASSIGNED"
  | "DELIVERY_IN_PROGRESS"
  | "DELIVERED"
  | "DUPLICATE"
  | "REJECTED"
  | "LOST"
  | "CANCELLED";

export type DeliveryState =
  | "PENDING"
  | "ASSIGNED"
  | "ROUTE_PLANNED"
  | "EN_ROUTE"
  | "AT_TARGET"
  | "DELIVERY_INITIATED"
  | "DELIVERED"
  | "RETURNING"
  | "FAILED"
  | "CANCELLED";

export type ComponentStatus = "OK" | "DEGRADED" | "FAILED" | "UNKNOWN";
export type CheckStatus = "PASS" | "WARN" | "FAIL" | "UNKNOWN";
export type AlertSeverity = "INFO" | "WARNING" | "CRITICAL" | "EMERGENCY";
export type OperatorRole = "ADMIN" | "OPERATOR" | "VIEWER";
export type GeofenceStatus = "INSIDE" | "NEAR_BOUNDARY" | "BREACHED" | "UNKNOWN";

/** `GET /drones` card, and the `TELEMETRY_UPDATED` websocket payload. */
export interface DroneCard {
  drone_id: string;
  role: DroneRole;
  connection_state: ConnectionState;
  online: boolean;
  identity_verified: boolean;
  /** REJECTED: a different airframe answered on this endpoint. NOT_PROBED: bench opt-in. */
  identity_status: IdentityStatus;
  identity_reason: string | null;
  battery_percent: number | null;
  battery_status: Freshness;
  battery_voltage_v: number | null;
  latitude: number | null;
  longitude: number | null;
  altitude_relative_m: number | null;
  position_status: Freshness;
  ground_speed_mps: number | null;
  vertical_speed_mps: number | null;
  speed_status: Freshness;
  heading_deg: number | null;
  heading_status: Freshness;
  /**
   * COMPASS: a verified magnetic bearing. NO_COMPASS: the autopilot reports no
   * usable compass, so the heading is a gyro/EKF estimate. UNKNOWN: compass
   * health not reported. Absent (older backend) is treated as UNKNOWN.
   */
  heading_reference?: "COMPASS" | "NO_COMPASS" | "UNKNOWN";
  heading_reference_reason?: string | null;
  flight_mode: string | null;
  flight_mode_status: Freshness;
  armed: boolean | null;
  armed_status: Freshness;
  in_air: boolean | null;
  in_air_status: Freshness;
  landed_state: string | null;
  landed_state_status: Freshness;
  /** The command currently executing on this aircraft, if any. */
  busy_with_command: string | null;
  gps_fix: string | null;
  satellites: number | null;
  gps_status: Freshness;
  geofence_status: GeofenceStatus;
  mission_id: string | null;
  sector_code: string | null;
  delivery_task_id: string | null;
  last_contact_age_s: number | null;
  last_contact_at?: string | null;
  /** Where this aircraft is expected, e.g. serial://COM3:57600. */
  endpoint?: string | null;
  configured_system_id?: number | null;
  /** Heard on the wire. Matching it is not proof of unique hardware; hardware_uid is. */
  observed_system_id?: number | null;
  hardware_uid?: string | null;
  /** MAV_AUTOPILOT name from the heartbeat, e.g. MAV_AUTOPILOT_ARDUPILOTMEGA. */
  autopilot?: string | null;
  firmware_version?: string | null;
  /** USB descriptor serial of the port: evidence of which board, not a MAVLink identity. */
  usb_serial_number?: string | null;
  /** ArduPilot "PreArm: ..." failures seen in the last 90 s, newest first. */
  prearm_failures?: string[];
  /** {COMMAND: reason} refused by a static backend gate (telemetry-only link, not validated on ArduPilot). */
  command_blocks?: Record<string, string>;
  /** "SITL" when this aircraft is an ArduPilot simulator (commands enabled for validation). */
  command_scope?: string | null;
  /** PORT_NOT_FOUND | PORT_BUSY | PORT_OPEN_FAILED | NO_HEARTBEAT | IDENTITY_REJECTED | CONNECT_FAILED */
  link_problem?: string | null;
  last_error?: string | null;
  reconnect_attempts?: number;
}

export interface FleetSummary {
  total: number;
  online: number;
  degraded: number;
  offline: number;
  identity_verified: number;
  armed: number;
  in_air: number;
  with_fresh_position: number;
  by_connection_state: Record<string, number>;
  by_role: Record<string, number>;
  generated_at: string;
}

export interface FleetResponse {
  summary: FleetSummary;
  drones: DroneCard[];
  /** Declared in fleet.yaml but disabled for this session: no link is attempted. */
  not_configured?: NotConfiguredDrone[];
}

export interface NotConfiguredDrone {
  drone_id: string;
  role: DroneRole;
  configured_system_id: number;
  endpoint: string;
  reason: string;
}

export interface Mission {
  id: string;
  name: string;
  description: string | null;
  state: MissionState;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  state_changed_at: string | null;
  search_altitude_m: number | null;
  delivery_altitude_m: number | null;
  max_duration_s: number | null;
  abort_reason: string | null;
  failure_reason: string | null;
}

export interface ActiveAlert {
  alert_id: string | null;
  code: string;
  category: string;
  severity: AlertSeverity;
  message: string;
  drone_id: string | null;
  mission_id: string | null;
  evidence: Record<string, unknown>;
  raised_at: string;
  last_seen_at?: string | null;
  acknowledged_at?: string | null;
}

export interface MissionEvent {
  id?: string;
  mission_id?: string | null;
  drone_uuid?: string | null;
  data?: Record<string, unknown>;
  event_type: string;
  severity?: string;
  message?: string | null;
  drone_id?: string | null;
  occurred_at: string;
  payload?: Record<string, unknown>;
}

export interface ComponentHealth {
  component: string;
  status: ComponentStatus;
  detail: string | null;
  latency_ms: number | null;
  metrics: Record<string, unknown>;
}

export interface SystemHealth {
  status: ComponentStatus;
  checked_at: string;
  uptime_s: number;
  environment: string;
  components: ComponentHealth[];
}

export interface DashboardResponse {
  mission_active: boolean;
  mission: Mission | null;
  drones_online: number;
  drones_total: number;
  survivors_found: number;
  survivors_delivered: number;
  mission_elapsed_s: number | null;
  mission_remaining_s: number | null;
  fleet: DroneCard[];
  active_alerts: ActiveAlert[];
  recent_events: MissionEvent[];
  system_health: SystemHealth;
  /** Absent from backends older than the safety strip; treated as unknown. */
  safety?: SafetyState;
  generated_at: string;
}

/** GET /system/safety-state and DashboardResponse.safety. */
export interface SafetyState {
  /** Configured deployment profile (development, bench, field, production). */
  environment: string;
  drone_connections_enabled: boolean;
  /** Evidence from verified identities: NO AIRCRAFT LINKED, UNVERIFIED, ARDUPILOT SITL, ... */
  aircraft_source: string;
  /** Read from the backend's real execution gate. */
  execution: { state: "DISABLED" | "AVAILABLE"; reason_code: string | null; reason: string };
  fleet: { configured: number; enabled: number; linked: number; identity_verified: number };
  aircraft: { drone_id: string; role: string; enabled: boolean; connection_state: string | null; identity_verified: boolean }[];
  generated_at: string;
}

export interface SurvivorSummary {
  found: number;
  delivered: number;
  pending_delivery: number;
  confirmed: number;
  duplicates: number;
  rejected: number;
  by_state: Record<string, number>;
}

/**
 * Sector coverage. `progress` is `null` unless `progress_status` is
 * `MEASURED`: a sector nobody has flown reports NOT_STARTED, never 0%.
 */
export type ProgressStatus = "NOT_STARTED" | "UNKNOWN" | "MEASURED";

export interface Sector {
  id: string;
  mission_id: string;
  sector_code: string;
  state: SectorState;
  progress: number | null;
  progress_status: ProgressStatus;
  progress_observed_at: string | null;
  priority: number;
  area_m2: number | null;
  route_length_m?: number | null;
  estimated_duration_s?: number | null;
  workload_basis?: string | null;
  assigned_drone_uuid: string | null;
  search_altitude_m: number | null;
  start_time: string | null;
  completion_time: string | null;
  blocked_reason: string | null;
}

/**
 * `GET /missions/{id}/sectors/coverage`.
 *
 * `coverage_fraction` counts only sectors that actually reported progress.
 * `unmeasured_sectors` is how much of the search area is unaccounted for, and
 * must be surfaced rather than folded into the percentage.
 */
export interface SectorCoverage {
  sector_count: number;
  by_state: Record<string, number>;
  by_progress_status: Record<string, number>;
  total_area_m2: number;
  covered_area_m2: number;
  unmeasured_area_m2: number;
  coverage_fraction: number;
  completed: number;
  unmeasured_sectors: number;
}

export interface Survivor {
  id: string;
  mission_id: string;
  survivor_code: string;
  state: SurvivorState;
  state_changed_at: string | null;
  /** Classifier confidence. NOT a position accuracy. */
  best_confidence: number | null;
  /** Position accuracy in metres. NOT a confidence. */
  location_accuracy_m: number | null;
  location_quality?: LocationQuality;
  observation_count: number;
  priority: number;
  first_detected_at: string;
  last_observed_at: string | null;
  confirmed_at: string | null;
  delivered_at: string | null;
  rejection_reason: string | null;
  notes: string | null;
  duplicate_of_id: string | null;
}

export interface DeliveryTask {
  id: string;
  mission_id: string;
  survivor_id: string;
  drone_uuid: string | null;
  task_code: string;
  state: DeliveryState;
  state_changed_at: string | null;
  priority: number;
  planned_distance_m: number | null;
  estimated_duration_s: number | null;
  delivery_altitude_m: number | null;
  payload_type: string | null;
  payload_mass_g: number | null;
  assigned_at: string | null;
  departed_at: string | null;
  arrived_at: string | null;
  delivered_at: string | null;
  completed_at: string | null;
  confirmation_source: string | null;
  confirmation_detail: string | null;
  failure_reason: string | null;
  cancellation_reason: string | null;
  safety_evaluation: Record<string, unknown>;
}

export interface TelemetrySample {
  sampled_at: string;
  latitude: number | null;
  longitude: number | null;
  relative_altitude_m: number | null;
  absolute_altitude_m: number | null;
  ground_speed_mps: number | null;
  vertical_speed_mps: number | null;
  heading_deg: number | null;
  roll_deg: number | null;
  pitch_deg: number | null;
  yaw_deg: number | null;
  battery_percent: number | null;
  battery_voltage_v: number | null;
  battery_current_a: number | null;
  gps_fix_type: number | null;
  satellites: number | null;
  armed: boolean | null;
  in_air: boolean | null;
  flight_mode: string | null;
  freshness: Record<string, unknown>;
}

export interface TelemetryHistory {
  drone_id: string;
  samples: TelemetrySample[];
  count?: number;
}

export interface Camera {
  camera_id: string;
  drone_id: string;
  label: string;
  kind: string;
  protocol: string;
  /** The RTSP source on the companion computer, credentials redacted.
   *  Diagnostic only: never used as a browser playback URL. */
  stream_url: string;
  resolution: string | null;
  framerate: number | null;
  ai_overlay: boolean;
  enabled: boolean;
  attributes: Record<string, unknown>;
  /** Proves the Pi is listening. Does NOT prove frames are flowing. */
  stream_status: { reachable?: boolean | null; checked_at?: string | null; detail?: string | null };
  /** The backend's measured state: TCP probe plus the gateway's status API. */
  video_state?: { state: VideoState; detail: string | null };
  /** The gateway serving this camera and what its status API last reported. */
  gateway?: CameraGateway | null;
  /** How a browser plays this camera. */
  playback: CameraPlayback;
  transport_note: string;
}

export type VideoState = "NOT_CONFIGURED" | "SOURCE_UNREACHABLE" | "CONNECTING" | "LIVE" | "STALE" | "PLAYBACK_ERROR";

export interface CameraGateway {
  gateway_id: string;
  path: string;
  api_url: string;
  webrtc_url: string;
  poll?: string | null;
  polled_at?: string | null;
  api_latency_ms?: number | null;
  online?: boolean | null;
  online_since?: string | null;
  source_type?: string | null;
  video_codec?: string | null;
  width?: number | null;
  height?: number | null;
  inbound_bytes?: number | null;
  bitrate_kbps?: number | null;
  /** When the backend last saw the gateway's inbound byte count grow. */
  last_media_at?: string | null;
  frames_in_error?: number | null;
  readers?: number | null;
  /** Always null: the gateway API does not report frame rate. */
  fps?: number | null;
}

export interface PlaybackSession {
  camera_id: string;
  protocol: PlaybackProtocol;
  url: string;
  auth: "TOKEN" | "NONE";
  token: string | null;
  expires_at: string | null;
}

export interface RecentDetection {
  detection_id: string;
  external_detection_id: string;
  drone_id: string | null;
  /** Only set when the companion computer named the camera. */
  camera_id: string | null;
  survivor_id: string | null;
  accepted: boolean;
  rejection_reason: string | null;
  confidence: number;
  detected_at: string;
  received_at: string;
  age_s: number;
  pixel_x: number | null;
  pixel_y: number | null;
  image_width: number | null;
  image_height: number | null;
  bbox: [number, number, number, number] | null;
  model_name: string | null;
  image_reference: string | null;
}

export type PlaybackProtocol = "WEBRTC" | "HLS" | "MJPEG";

export interface CameraPlayback {
  browser_playable: boolean;
  protocol: PlaybackProtocol | null;
  url: string | null;
  /** TOKEN: open a session first. NONE: legacy endpoint without admission. */
  auth?: "TOKEN" | "NONE" | null;
  session_required?: boolean;
  status: {
    reachable: boolean;
    status: ComponentStatus;
    checked_at: string | null;
    latency_ms?: number | null;
    detail?: string | null;
  } | null;
  detail: string | null;
}

export interface VideoSummary {
  total: number;
  enabled: number;
  reachable: number;
  unreachable: string[];
  checked: number;
}

/* -------------------------------------------------------------------------- */
/* planning                                                                   */
/* -------------------------------------------------------------------------- */

export interface LatLng {
  latitude: number;
  longitude: number;
}

export interface MissionCreate {
  name: string;
  description?: string | null;
  launch_point?: LatLng | null;
  search_area?: { points: LatLng[] } | null;
  search_altitude_m?: number | null;
  delivery_altitude_m?: number | null;
  max_duration_s?: number | null;
  drone_ids?: string[];
}

export type MissionUpdate = Partial<Omit<MissionCreate, "drone_ids">>;

export interface MissionStatus {
  mission_id: string;
  name: string;
  state: MissionState;
  /** Derived by the backend from ``state``; the console never computes it. */
  mode?: OperatingMode;
  state_changed_at: string | null;
  timing: {
    started_at: string | null;
    ended_at: string | null;
    elapsed_s: number | null;
    remaining_s: number | null;
    max_duration_s: number;
    expired: boolean;
  };
  /** Cards for the aircraft assigned to this mission. */
  drones: DroneCard[];
  launch_point: { latitude: number; longitude: number } | null;
  search_altitude_m: number | null;
  delivery_altitude_m: number | null;
  abort_reason: string | null;
  failure_reason: string | null;
}

export interface CheckResult {
  check: string;
  status: CheckStatus;
  drone?: string | null;
  reason?: string | null;
  observed?: unknown;
  acknowledgement_id?: string | null;
}

export interface Preflight {
  ready: boolean;
  mission_id: string;
  generated_at: string;
  failure_count: number;
  warning_count: number;
  unknown_count: number;
  blocking_count: number;
  checks: CheckResult[];
}

export interface MissionPlanReview {
  mission_id: string;
  plan_fingerprint: string;
  preflight_fingerprint: string;
  preflight_passed: boolean;
  operator_approved: boolean;
  execution_authorized: false;
  approved_at: string | null;
  stale_reason: string | null;
  warnings: { id: string; check: string; drone?: string | null; reason?: string | null; observed?: unknown }[];
  checks: CheckResult[];
  /** The kit checklist recorded with the latest approval. */
  kits?: { kit_mass_g: number | null; loaded: { drone_id: string }[] } | null;
  /** The mission's delivery aircraft; `problem` = why it cannot carry a kit. */
  kit_aircraft?: { drone_id: string; payload_capacity_g: number | null; problem: string | null }[];
}

export interface DroneActionResult {
  drone_id: string;
  requested: string;
  state: string;
  acknowledged: boolean;
  verified: boolean;
  detail: string | null;
}

export interface WorkflowResult {
  workflow: string;
  mission_id: string;
  mission_state: MissionState;
  all_succeeded: boolean;
  results: DroneActionResult[];
  started_at: string;
  completed_at: string | null;
  detail: string | null;
}

export interface Waypoint {
  id: string;
  sequence: number;
  latitude: number;
  longitude: number;
  relative_altitude_m: number;
  speed_mps: number | null;
  acceptance_radius_m: number | null;
  action: string;
}

export interface Geofence {
  id: string;
  name: string;
  fence_type: "INCLUSION" | "EXCLUSION";
  min_altitude_m: number | null;
  max_altitude_m: number | null;
}

export interface GeofenceUploadResult {
  mission_id: string;
  polygons: number;
  accepted_by: string[];
  results: { drone_id: string; state: string; acknowledged: boolean; verified: boolean; detail?: string | null }[];
}

export interface MessageResponse {
  message: string;
  detail: Record<string, unknown>;
}

/* -------------------------------------------------------------------------- */
/* aircraft                                                                   */
/* -------------------------------------------------------------------------- */

export interface TimedField<T = unknown> {
  value: T | null;
  timestamp: string | null;
  age_s: number | null;
  status: Freshness;
}

export interface DroneDetail {
  drone_id: string;
  name: string | null;
  role: DroneRole;
  system_id: number;
  component_id: number;
  endpoint: string;
  connection: {
    state: ConnectionState;
    since: string;
    connected_since: string | null;
    disconnected_at: string | null;
    last_contact_at: string | null;
    last_contact_age_s: number | null;
    identity_verified: boolean;
    reconnect_attempts: number;
    last_error: string | null;
  };
  identity: {
    system_id: number;
    component_id: number;
    autopilot: string | null;
    vehicle_type: string | null;
    hardware_uid: string | null;
    firmware_version: string | null;
    firmware_vendor: string | null;
    product_name: string | null;
  } | null;
  telemetry: Record<string, TimedField>;
  last_known_position: Record<string, unknown> | null;
  geofence: Record<string, unknown>;
  assignment: Record<string, unknown>;
  /** Newest last. ``at``: when this GCS received it (backend field). */
  status_texts: { text?: string; severity?: string; at?: string; received_at?: string }[];
  /** BATTERY_STATUS per pack (backend field), each with its own freshness. Absent on older backends. */
  battery_packs?: (TimedField & { battery_id: number })[];
  /** Read-only ArduPilot safety parameter inspection, or null if never read. */
  autopilot_config?: AutopilotConfig | null;
}

export interface DroneHealth {
  drone_id: string;
  connection_state: ConnectionState;
  identity_verified: boolean;
  health: TimedField<Record<string, boolean | null>>;
  gps: TimedField<Record<string, unknown>>;
  battery: TimedField<Record<string, unknown>>;
  telemetry_freshness: Record<string, Freshness>;
  link: Record<string, unknown>;
  active_alerts: ActiveAlert[];
}

export type CommandState =
  | "COMMAND_REQUESTED"
  | "SENT_TO_MAVSDK"
  | "SENT_TO_AUTOPILOT"
  /** Pre-2026-11-25 name of SENT_TO_AUTOPILOT; the backend no longer emits it. */
  | "SENT_TO_PX4"
  | "ACKNOWLEDGED"
  | "STATE_CHANGED"
  | "COMPLETED"
  | "TIMEOUT"
  | "REJECTED"
  | "FAILED"
  | "UNKNOWN";

export interface CommandRecord {
  id: string;
  command_type: string;
  state: CommandState;
  drone_uuid: string;
  mission_id: string | null;
  operator_id: string | null;
  requested_at: string;
  sent_at: string | null;
  acknowledged_at: string | null;
  completed_at: string | null;
  verified: boolean;
  failure_reason: string | null;
  acknowledgement: Record<string, unknown>;
  verification: Record<string, unknown>;
}

/** Response from a command endpoint. `success` only when compliance was observed. */
export interface CommandOutcome {
  command_id: string | null;
  command_type: string;
  drone_id: string;
  state: string;
  acknowledged: boolean;
  verified: boolean;
  success: boolean;
  result_code: string;
  detail: string | null;
  idempotent_replay: boolean;
  preconditions: Record<string, unknown>[];
  verification: Record<string, unknown>;
  requested_at: string;
  completed_at: string | null;
}

export interface RegistryEntry {
  id: string;
  drone_id: string;
  name: string | null;
  role: DroneRole;
  system_id: number;
  component_id: number;
  connection_endpoint: string;
  hardware_uid: string | null;
  autopilot_type: string | null;
  vehicle_type: string | null;
  firmware_version: string | null;
  product_name: string | null;
  payload_capacity_g?: number | null;
  enabled?: boolean;
}

/* -------------------------------------------------------------------------- */
/* survivors and deliveries                                                   */
/* -------------------------------------------------------------------------- */

export interface DetectionRecord {
  id: string;
  external_detection_id: string;
  drone_id: string | null;
  source: string;
  detected_at: string;
  received_at: string;
  confidence: number;
  estimated_accuracy_m: number | null;
  geolocation_method: string | null;
  accepted: boolean;
  rejection_reason: string | null;
  is_duplicate_of_existing: boolean;
  duplicate_distance_m: number | null;
  model_name: string | null;
  model_version: string | null;
  image_reference: string | null;
  pixel_x: number | null;
  pixel_y: number | null;
  image_width: number | null;
  image_height: number | null;
  camera_metadata: Record<string, unknown>;
  /** Companion message v1 (null for older sources). */
  tracking_id?: string | null;
  /** The companion's own label -- never a survivor decision. */
  detection_status?: "PERSON_DETECTED" | "POSSIBLE_SURVIVOR" | "UNCERTAIN" | null;
  camera_id?: string | null;
  /** Held in the companion's offline buffer before it reached the GCS. */
  buffered?: boolean;
  bbox?: [number, number, number, number] | null;
  location_quality?: LocationQuality;
}

export type LocationQuality = "VALID" | "APPROXIMATE" | "UNCERTAIN" | "UNAVAILABLE";

/* -- scout availability and sector reassignment ------------------------------ */
export type Availability =
  | "AVAILABLE" | "DEGRADED" | "SUSPECTED_FAILURE" | "UNAVAILABLE"
  | "REASSIGNMENT_PENDING" | "REASSIGNED" | "RECOVERED";

export interface ScoutEvidence {
  drone_id: string;
  connected: boolean;
  degraded_link: boolean;
  contact_age_s: number | null;
  identity_verified: boolean;
  in_air: boolean | null;
  flight_mode: string | null;
  battery_pct: number | null;
  has_unfinished_work: boolean;
}

export interface ScoutAvailability {
  drone_id: string;
  state: Availability;
  reason: string;
  since: string;
  /** When the GCS last evaluated this scout; old -> the view is stale. */
  evaluated_at: string | null;
  evidence: ScoutEvidence | null;
  history: { at: string; from: Availability; to: Availability; reason: string }[];
}

export interface ReassignmentCheck {
  code: string;
  status: "PASS" | "WARN" | "FAIL" | "BLOCKED";
  reason: string;
  observed: unknown;
}

export interface RemainingSectorWork {
  sector_id: string;
  sector_code: string;
  total_waypoints: number;
  confirmed_waypoints: number;
  resume_index: number;
  remaining: unknown[];
  uncertain_leg: [number, number] | null;
  progress_trusted: boolean;
  completed_length_m: number;
  remaining_length_m: number;
  notes: string[];
}

export type ProposalState =
  | "BLOCKED" | "PROPOSED" | "APPROVED" | "EXECUTING" | "AWAITING_HANDOVER"
  | "HANDOVER_CONFIRMED" | "FAILED" | "REJECTED" | "INTERRUPTED" | "SUPERSEDED";

export interface ReassignmentProposal {
  id: string;
  mission_id: string;
  failed_drone_id: string;
  replacement_drone_id: string | null;
  trigger: string;
  state: ProposalState;
  created_at: string;
  sectors: RemainingSectorWork[];
  plan: unknown[];
  checks: ReassignmentCheck[];
  candidates: Record<string, ReassignmentCheck[]>;
  added_distance_m: number | null;
  added_time_s: number | null;
  decision: string;
  decided_by: string | null;
  decided_at: string | null;
  completed_at: string | null;
  detail: string | null;
  audit: { at: string; action: string; [k: string]: unknown }[];
}

export interface SurvivorDetail extends Survivor {
  latitude: number;
  longitude: number;
  detections: DetectionRecord[];
  delivery_tasks: DeliveryTask[];
  /** Independent sightings, by the backend's confirmation rule (null on an older backend). */
  independent_sightings?: number | null;
  sightings_required?: number | null;
  independent_gap_s?: number | null;
}

/* ---- Stage E5: survivor evidence chain (read-only) --------------------- */
export interface EvidenceDetection {
  detection_id: string;
  external_detection_id: string;
  drone_id: string | null;
  detected_at: string;
  confidence: number;
  estimated_accuracy_m: number | null;
  track: string | null;
  /** COUNTED or NOT_COUNTED; `code` and `reason` say why. */
  status: "COUNTED" | "NOT_COUNTED";
  code: string;
  reason: string;
  sighting: number | null;
}

export interface EvidenceRelook {
  task_id: string;
  state: string;
  retries: number;
  assigned_drone_id: string | null;
  dispatch_state: string | null;
  blocked_reason: string | null;
  seen_by: string[];
  flown_at: string | null;
  attempts: { attempt: number; outcome: string | null; ended_at: string | null }[];
}

/** One flight of an orchestrated kit delivery; `outcome` null = under way. */
export interface DeliveryAttempt {
  number: number;
  drone_id: string | null;
  task_code: string | null;
  assigned_at: string | null;
  ended_at: string | null;
  outcome: string | null;
  kit_used: boolean;
  release_state: string | null;
  release_accepted_at: string | null;
  aircraft_to_drop_point_m: number | null;
  aircraft_to_estimate_m: number | null;
  estimate_accuracy_m: number | null;
}

export interface DeliveryProgress {
  task_id: string;
  survivor_id: string | null;
  survivor_code: string | null;
  state: string;
  stage: string;
  drone_id: string | null;
  dispatch_state: string | null;
  blocked_reason: string | null;
  kits_used: number;
  attempts: DeliveryAttempt[];
  last_decision: { at: string; kind: string | null; outcome: string | null; code: string | null; reason: string } | null;
}

export interface MissionDeliveries {
  mission_id: string;
  orchestrator_live: boolean;
  kits: { kit_mass_g: number | null; recorded_at: string | null; aircraft: { drone_id: string; kit: "ABOARD" | "USED" }[] };
  deliveries: DeliveryProgress[];
}

export interface EvidenceTimelineEntry {
  at: string;
  event_type: string;
  subject: string | null;
  message: string;
  from_state: string | null;
  to_state: string | null;
  reason: string | null;
  confirmation_source: string | null;
  operator_id: string | null;
  drone_id: string | null;
  evidence: Record<string, unknown>;
  decision_kind: string | null;
  code: string | null;
}

export interface SurvivorEvidence {
  version: string;
  survivor_id: string;
  survivor_code: string;
  state: string;
  location_accuracy_m: number | null;
  policy: {
    confirmation_policy_version: string;
    relook_policy_version: string;
    sightings_required: number;
    independent_gap_s: number;
    min_track_frames: number;
    max_accuracy_m: number;
    single_detection_confirmation: boolean;
    relook_max_attempts: number | null;
  };
  verdict: {
    counted_sightings: number;
    sightings_required: number;
    missing: string[];
    confirmation: {
      at: string;
      /** DETECTION_EVIDENCE, or OPERATOR (an administrator correction, never evidence). */
      source: string | null;
      operator_id: string | null;
      reason: string | null;
    } | null;
  };
  sightings: { index: number; drone_id: string | null; track: string; first_detected_at: string; detection_ids: string[] }[];
  detections: EvidenceDetection[];
  relooks: EvidenceRelook[];
  /** Stage F6; absent from an older backend. */
  deliveries?: DeliveryProgress[];
  merged_into: { survivor_id: string; survivor_code: string } | null;
  merged_from: { survivor_id: string; survivor_code: string }[];
  refused_nearby: { detection_id: string; external_detection_id: string; drone_id: string | null; detected_at: string; distance_m: number; rejection_reason: string | null }[];
  timeline: EvidenceTimelineEntry[];
  timeline_truncated: boolean;
}

export interface DeliveryEvent {
  id: string;
  occurred_at: string;
  event_type: string;
  from_state: string | null;
  to_state: string | null;
  message: string | null;
  automatic: boolean;
  evidence: Record<string, unknown>;
}

export interface DeliveryDetail extends DeliveryTask {
  drone_id: string | null;
  survivor_code: string | null;
  target: { latitude: number; longitude: number } | null;
  events: DeliveryEvent[];
}

export interface DeliverySafety {
  drone_id: string;
  safe: boolean;
  distance_m: number | null;
  estimated_duration_s: number | null;
  estimated_battery_cost_pct: number | null;
  battery_after_pct: number | null;
  checks: { name?: string; check?: string; status: CheckStatus; detail?: string | null; reason?: string | null; observed?: unknown }[];
}

export interface DeliveryDispatch {
  task_code: string;
  drone_id: string | null;
  dispatched: boolean;
  target?: { latitude: number; longitude: number } | null;
  command?: Record<string, unknown> | null;
  safety?: Record<string, unknown> | null;
  detail: string | null;
}

export interface DispatcherStatus {
  auto_dispatch_enabled: boolean;
  delivery_aircraft: { drone_id: string; connection_state: string; battery_percent: number | null; current_task: string | null }[];
  available: string[];
  generated_at: string;
  recent_decisions: Record<string, unknown>[];
}

/* -------------------------------------------------------------------------- */
/* history and administration                                                 */
/* -------------------------------------------------------------------------- */

export interface AlertRecord {
  id: string;
  mission_id: string | null;
  drone_uuid: string | null;
  category: string;
  severity: AlertSeverity;
  code: string;
  message: string;
  raised_at: string;
  cleared_at: string | null;
  active: boolean;
  acknowledged_at: string | null;
  evidence: Record<string, unknown>;
}

export interface EventRecord {
  id: string;
  mission_id: string | null;
  drone_uuid: string | null;
  survivor_id: string | null;
  delivery_task_id: string | null;
  occurred_at: string;
  event_type: string;
  severity: AlertSeverity;
  message: string;
  data: Record<string, unknown>;
}

export interface AuditEntry {
  id: string;
  occurred_at: string;
  operator_username: string | null;
  operator_role: string | null;
  mission_id: string | null;
  drone_uuid: string | null;
  command_id: string | null;
  action: string;
  request_id: string | null;
  result: string;
  acknowledgement: string | null;
  failure_reason: string | null;
  detail: Record<string, unknown>;
}

export interface OperatorRecord extends Operator {
  last_login_at?: string | null;
}

export interface Operator {
  id: string;
  username: string;
  role: OperatorRole;
  full_name?: string | null;
  is_active?: boolean;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_at: string;
  operator: Operator;
}

/** `GET /missions/{id}/map` -- GeoJSON FeatureCollections, ready for MapLibre. */
export interface MapResponse {
  mission_id: string;
  generated_at: string;
  launch_point: GeoJSON.Feature | null;
  search_area: GeoJSON.Feature | null;
  geofences: GeoJSON.FeatureCollection;
  sectors: GeoJSON.FeatureCollection;
  survivors: GeoJSON.FeatureCollection;
  delivery_routes: GeoJSON.FeatureCollection;
  drones: GeoJSON.FeatureCollection & { stale_drones?: StaleDrone[] };
  trails: GeoJSON.FeatureCollection;
}

/** An aircraft with no fresh position. Drawn only as an explicitly labelled last-known point. */
export interface StaleDrone {
  drone_id: string;
  role: DroneRole;
  connection_state: ConnectionState;
  position_status: Freshness;
  last_known_position: {
    latitude: number;
    longitude: number;
    relative_altitude_m: number | null;
    at: string;
  } | null;
  last_contact_at: string | null;
}

/** Websocket frame envelope. `sequence` is monotonic across all events. */
export interface WsFrame<T = unknown> {
  type: string;
  sequence: number;
  occurred_at: string;
  drone_id?: string | null;
  mission_id?: string | null;
  survivor_id?: string | null;
  delivery_task_id?: string | null;
  payload: T;
}

export interface CalibrationState {
  calibrated: boolean;
  calibrated_on?: string | null;
  calibrated_by?: string | null;
  airframe?: string | null;
  method?: string | null;
  sample_count?: number;
  delivery_dispatch_enabled?: boolean;
  allow_uncalibrated_delivery?: boolean;
  warning?: string | null;
  notes?: string | null;
  [key: string]: unknown;
}

export interface DeliveryCalibration {
  calibrated: boolean;
  delivery_dispatch_enabled: boolean;
  allow_uncalibrated_delivery: boolean;
  state: CalibrationState;
}

export interface SafetyCheckResult {
  name: string;
  status: CheckStatus;
  detail?: string | null;
  observed?: unknown;
}

export type ConfigStatus = "MISSING" | "DISABLED" | "MISMATCH" | "NOT_VALIDATED" | "MATCHES" | "INFO";

export interface AutopilotConfigItem {
  group: string;
  param: string;
  /** null = the autopilot did not return this parameter. */
  value: number | null;
  read: boolean;
  required: boolean;
  status: ConfigStatus;
  meaning: string;
}

export interface AutopilotConfig {
  read_at: string;
  items: AutopilotConfigItem[];
  counts: Partial<Record<ConfigStatus, number>>;
  /** Parameters that block launch: disabled, mismatched, or required but unread. */
  blocking: string[];
  note: string;
}

/* -------------------------------------------------------------------------- */
/* mission setup (Stage C part 1)                                             */
/* -------------------------------------------------------------------------- */

export type OperatingMode = "SETUP" | "EXECUTION" | "DEBRIEF";

export interface ImportIssue {
  code: string;
  message: string;
}

export interface BoundaryImportResult {
  valid: boolean;
  applied: boolean;
  filename: string;
  size_bytes: number;
  sha256: string;
  format: string | null;
  boundary: { latitude: number; longitude: number }[] | null;
  launch_point: { latitude: number; longitude: number } | null;
  area_m2: number | null;
  crs: Record<string, string>;
  planning_crs: string | null;
  errors: ImportIssue[];
  warnings: ImportIssue[];
  imported_at: string | null;
}

export interface AutoPlanResult {
  mission_id: string;
  geometry: { status: "VALID" | "INVALID" | "MISSING" | "UNKNOWN"; area_m2: number | null };
  planning: {
    status: "PLANNED" | "PARTIAL" | "FAILED";
    scouts: string[];
    sectors: { sector_code: string; area_m2: number; route_length_m: number | null; estimated_duration_s: number | null; drone_id: string | null }[];
    allocation_basis: string | null;
    total_route_length_m: number | null;
    estimated_search_duration_s: number | null;
    issues: ImportIssue[];
  };
  readiness: { status: string; detail: string };
  execution_authorization: { status: string; detail: string };
}

export interface MissionSetup {
  mission_id: string;
  state: MissionState;
  mode: OperatingMode;
  permitted_actions: string[];
  operator_inputs: { interventions: number; safety_actions: number; by_category: Record<string, number>; source: string };
  boundary: {
    present: boolean;
    imported_file: { filename: string; format: string; sha256: string; area_m2: number; imported_at: string; warning_count: number } | null;
  };
  plan: { sector_count: number; routed_sector_count: number; assigned_sector_count: number };
  preflight: { ran_at: string; ready: boolean; blocking_count: number } | null;
  execution_authorization: "UNAVAILABLE";
}

export interface Decision {
  event_id: string;
  mission_id: string | null;
  occurred_at: string;
  provenance: string | null;
  kind: string;
  outcome: string;
  reason: string;
  drone_id: string | null;
  sector_code: string | null;
  /** Orchestrator task this decision concerns (Stage D). Optional: older records lack it. */
  task_id?: string | null;
  survivor_id: string | null;
  delivery_task_id: string | null;
  evidence: Record<string, unknown>;
  confidence: number | null;
  uncertainty_m: number | null;
}

export interface DecisionLog {
  mission_id: string;
  decisions: Decision[];
  not_yet_implemented: string[];
}

// -- Stage 2: mission time and battery budget (GET /missions/{id}/budget) ------
/** Where a figure comes from. UNKNOWN: no supportable figure (never guessed). */
export type BudgetBasis = "MEASURED" | "CALCULATED" | "CONFIGURED" | "UNKNOWN";
export type DeadlineStatus = "ON_TRACK" | "AT_RISK" | "DEADLINE_EXCEEDED" | "UNKNOWN";
export type BatteryModelState =
  | "CALIBRATED" | "UNCALIBRATED" | "INSUFFICIENT_DATA" | "STALE_TELEMETRY" | "UNSUPPORTED_CONFIGURATION";

export interface BudgetItem {
  key: string;
  label: string;
  basis: BudgetBasis;
  seconds: number | null;
  detail: string;
  required: boolean;
}

export interface AircraftBudget {
  drone_id: string;
  role: string | null;
  battery_percent: number | null;
  battery_telemetry: string;
  battery_model: BatteryModelState;
  battery_model_reason: string;
  endurance: string;
  endurance_reason: string;
  workload: { search: number; delivery: number; relook: number };
  task_s: number | null;
  task_basis: BudgetBasis;
  task_detail: string;
  return: BudgetItem;
  return_feasibility: string;
  return_feasibility_reason: string;
  payload: {
    status: string; capacity_g: number | null; kit_mass_g: number | null;
    kit_loaded: boolean; kit_available: boolean; multi_kit: string | null;
  };
  sitl: boolean;
}

export interface MissionBudget {
  mission_id: string;
  generated_at: string;
  evidence: "SITL" | "LIVE";
  elapsed_s: number | null;
  limit_s: number;
  bonus_target_s: number;
  remaining_s: number | null;
  consumed_fraction: number | null;
  known_remaining_s: number;
  estimated_completion_s: number | null;
  estimate_supported: boolean;
  missing: string[];
  deadline: DeadlineStatus;
  bonus: DeadlineStatus;
  flying: boolean;
  launch_delay_s: number;
  launch_waiting_events: number;
  items: BudgetItem[];
  progress: {
    sectors_total: number; sectors_completed: number; survivors_found: number;
    deliveries_waiting: number; delivered: number;
  };
  aircraft: AircraftBudget[];
  kits: {
    recorded: boolean; kit_mass_g: number | null; loaded: string[]; available: string[];
    spent: string[]; survivors_waiting: number; shortfall: number; per_sortie: number;
    multi_drop: string; reload_after_start: string;
  };
}

// -- Stage 1A: the shared launch area (GET /missions/{id}/launch-area) --------
export type LaunchAreaState = "AVAILABLE" | "RESERVED" | "OCCUPIED" | "CLEARANCE_PENDING" | "BLOCKED" | "UNKNOWN";

export interface LaunchAreaEvent {
  at: string;
  transition: string;
  drone_id: string | null;
  message: string;
  mission_id: string | null;
  [extra: string]: unknown;
}

export interface LaunchAreaView {
  state: LaunchAreaState;
  holder: { drone_id: string; phase: string; purpose: string; age_s: number; reason: string | null } | null;
  queue: { drone_id: string; purpose: string; position: number; waiting_s: number; reason: string | null }[];
  blockers: { drone_id: string; state: string; reason: string }[];
  landing: string[];
  geometry: { horizontal_m: number; vertical_m: number; status: string };
  clearance_rule: string;
  landing_sequencing: string;
  history: LaunchAreaEvent[];
}

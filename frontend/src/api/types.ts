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
  last_seen_at: string;
}

export interface MissionEvent {
  id?: string;
  mission_id?: string | null;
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
  generated_at: string;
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
  /** The player connects here directly. Video is never proxied by the backend. */
  stream_url: string;
  resolution: string | null;
  framerate: number | null;
  ai_overlay: boolean;
  enabled: boolean;
  attributes: Record<string, unknown>;
  /** Proves the Pi is listening. Does NOT prove frames are flowing. */
  stream_status: { reachable?: boolean | null; checked_at?: string | null; detail?: string | null };
  /** The endpoint a browser can actually decode, if a gateway provides one. */
  playback: CameraPlayback;
  transport_note: string;
}

export type PlaybackProtocol = "WEBRTC" | "HLS" | "MJPEG";

export interface CameraPlayback {
  browser_playable: boolean;
  protocol: PlaybackProtocol | null;
  url: string | null;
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
}

export interface Preflight {
  ready: boolean;
  mission_id: string;
  generated_at: string;
  failure_count: number;
  warning_count: number;
  checks: CheckResult[];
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
  status_texts: { text?: string; severity?: string; received_at?: string }[];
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
}

export interface SurvivorDetail extends Survivor {
  latitude: number;
  longitude: number;
  detections: DetectionRecord[];
  delivery_tasks: DeliveryTask[];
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
  notes?: string | null;
  [key: string]: unknown;
}

export interface SafetyCheckResult {
  name: string;
  status: CheckStatus;
  detail?: string | null;
  observed?: unknown;
}

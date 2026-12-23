"""Configuration for the NIDAR RescueSwarm GCS backend.

Nothing about the physical fleet is hard-coded here. Drone identity,
connection endpoints and every safety threshold are supplied through a fleet
configuration file and/or environment variables so the same binary can be
pointed at a different set of physical aircraft without a code change.
"""

from __future__ import annotations

import os
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.energy import EnergyModelConfig, load_energy_model


class DroneRole(StrEnum):
    """Operational role of a physical airframe."""

    SCOUT = "SCOUT"
    DELIVERY = "DELIVERY"
    RELAY = "RELAY"
    UNKNOWN = "UNKNOWN"


class DroneConfig(BaseModel):
    """Configuration for one *physical* aircraft.

    ``system_id`` is the MAVLink system id the airframe is expected to
    transmit. It is used to *verify* identity against the heartbeat actually
    observed on the wire -- it is never assumed.
    """

    model_config = {"extra": "forbid"}

    drone_id: str = Field(..., min_length=1, max_length=32)
    name: str | None = None
    role: DroneRole = DroneRole.UNKNOWN

    # MAVLink identity that this endpoint is expected to carry.
    system_id: int = Field(..., ge=1, le=255)
    component_id: int = Field(default=1, ge=1, le=255)

    # e.g. "udpin://0.0.0.0:14541", "serial:///dev/ttyUSB0:57600", "tcpin://:5760"
    connection_endpoint: str = Field(..., min_length=3)

    # Optional dedicated endpoint used only by the passive identity probe.
    # When None the probe listens on ``connection_endpoint`` and releases the
    # socket before MAVSDK binds it.
    identity_endpoint: str | None = None

    # Hardware UID (AUTOPILOT_VERSION uid/uid2) that this drone_id must
    # match. When set, a mismatch is a hard identity failure.
    expected_hardware_uid: str | None = None

    # Autopilot firmware this airframe is expected to run, checked against the
    # heartbeat. The RescueSwarm fleet is ArduPilot-only. "PX4" remains a
    # valid value only so a mis-flashed board can be described and rejected;
    # None accepts any vehicle autopilot (the observed one is still shown).
    autopilot: Literal["ARDUPILOT", "PX4"] | None = "ARDUPILOT"

    # Which link implementation talks to this aircraft. Exactly one per
    # aircraft, so there is never a second path to the same flight controller.
    #   pymavlink -- ArduPilot over serial (the fleet's link). Telemetry only
    #                until each command is validated on ArduPilot.
    #   mavsdk    -- MAVSDK + mavsdk_server. Built for PX4, not validated on
    #                ArduPilot, and blocked by Smart App Control on the ground
    #                station. Kept for reference until the migration retires it.
    link: Literal["mavsdk", "pymavlink"] = "pymavlink"

    # Where mavsdk_server for this drone should listen (gRPC). Distinct per
    # drone; one server instance per airframe keeps routing unambiguous.
    mavsdk_server_port: int = Field(default=0, ge=0, le=65535)
    mavsdk_server_address: str | None = None

    # Whether this link may carry commands (arm, mode changes, missions ...).
    #   disabled -- telemetry only. The default, and the only value allowed for
    #               a real aircraft until each command is validated on it.
    #   sitl     -- ArduPilot SITL (a simulated vehicle on this computer).
    #               Allowed only for a loopback tcpout:// or udpin:// endpoint,
    #               so a serial port or radio can never receive commands.
    commands: Literal["disabled", "sitl"] = "disabled"

    # Payload capability, used by the delivery feasibility checks.
    payload_capacity_g: int | None = Field(default=None, ge=0)

    enabled: bool = True

    @field_validator("drone_id")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()

    @model_validator(mode="after")
    def _pymavlink_is_for_ardupilot(self) -> DroneConfig:
        if self.link == "pymavlink" and self.autopilot != "ARDUPILOT":
            raise ValueError(
                f"{self.drone_id}: link: pymavlink is the ArduPilot link; set autopilot: ARDUPILOT"
            )
        return self

    @model_validator(mode="after")
    def _commands_only_to_a_local_simulator(self) -> DroneConfig:
        if self.commands == "disabled":
            return self
        if self.link != "pymavlink":
            raise ValueError(f"{self.drone_id}: commands: sitl requires link: pymavlink")
        if not is_loopback_simulator_endpoint(self.connection_endpoint):
            raise ValueError(
                f"{self.drone_id}: commands: sitl is allowed only for a loopback simulator "
                "endpoint (tcpout://127.0.0.1:PORT or udpin://127.0.0.1:PORT), got "
                f"{self.connection_endpoint!r}. Real aircraft stay telemetry-only."
            )
        return self


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def is_loopback_simulator_endpoint(endpoint: str) -> bool:
    """True only for a network endpoint on this computer (never serial/radio)."""
    match = re.match(r"^(tcpout|udpin)://(?P<host>\[[^\]]+\]|[^:/]+):(?P<port>\d+)/?$",
                     endpoint.strip(), re.IGNORECASE)
    return bool(match) and match.group("host").lower() in _LOOPBACK_HOSTS


class FleetConfig(BaseModel):
    model_config = {"extra": "forbid"}

    drones: list[DroneConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> FleetConfig:
        ids = [d.drone_id for d in self.drones]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate drone_id in fleet configuration")
        sysids = [(d.system_id, d.component_id) for d in self.drones]
        if len(sysids) != len(set(sysids)):
            raise ValueError("duplicate (system_id, component_id) in fleet configuration")
        endpoints = [_endpoint_key(d.connection_endpoint) for d in self.drones]
        if len(endpoints) != len(set(endpoints)):
            raise ValueError(
                "duplicate connection_endpoint in fleet configuration (two aircraft "
                "cannot share one port; COM3 and com3 are the same port)"
            )
        ports = [d.mavsdk_server_port for d in self.drones if d.mavsdk_server_port]
        if len(ports) != len(set(ports)):
            raise ValueError("duplicate mavsdk_server_port in fleet configuration")
        return self

    def by_id(self, drone_id: str) -> DroneConfig | None:
        for d in self.drones:
            if d.drone_id == drone_id.upper():
                return d
        return None


SITL_FLEET_ENDPOINTS = {
    "D1": (1, DroneRole.SCOUT, "tcpout://127.0.0.1:5760"),
    "D2": (2, DroneRole.SCOUT, "tcpout://127.0.0.1:5770"),
    "D3": (3, DroneRole.DELIVERY, "tcpout://127.0.0.1:5780"),
}

#: The approved simulated fleets. Same aircraft and endpoints; "delivery" has
#: one scout and two delivery aircraft (for a second kit).
SITL_FLEET_PROFILES = {
    "search": SITL_FLEET_ENDPOINTS,
    "delivery": {**SITL_FLEET_ENDPOINTS,
                 "D2": (2, DroneRole.DELIVERY, "tcpout://127.0.0.1:5770")},
}


def sitl_profile_for(roles: dict[str, str]) -> dict[str, tuple[int, DroneRole, str]]:
    """The approved profile with exactly these roles. If there is none, the
    first one, against which the caller's own checks then fail."""
    for profile in SITL_FLEET_PROFILES.values():
        if roles == {drone_id: str(role) for drone_id, (_, role, _) in profile.items()}:
            return profile
    return SITL_FLEET_ENDPOINTS


def validate_sitl_fleet(fleet: FleetConfig) -> None:
    """Require one of the approved, three-vehicle local ArduPilot SITL profiles."""
    if len(fleet.drones) != len(SITL_FLEET_ENDPOINTS) or any(
        not d.enabled for d in fleet.drones
    ):
        raise ValueError("SITL requires exactly D1, D2 and D3 enabled")
    by_id = {d.drone_id: d for d in fleet.drones}
    if set(by_id) != set(SITL_FLEET_ENDPOINTS):
        raise ValueError("SITL requires exactly D1, D2 and D3 enabled")
    profile = sitl_profile_for({d: str(drone.role) for d, drone in by_id.items()})
    for drone_id, (system_id, role, endpoint) in profile.items():
        drone = by_id[drone_id]
        if (drone.system_id != system_id or drone.role != role or drone.component_id != 1
                or drone.autopilot != "ARDUPILOT" or drone.link != "pymavlink"
                or drone.commands != "sitl"
                or drone.connection_endpoint.rstrip("/").lower() != endpoint):
            raise ValueError(
                f"{drone_id} does not match the approved SITL identity and endpoint "
                f"(system {system_id}, {role}, {endpoint})"
            )


class TelemetryFreshnessConfig(BaseModel):
    """Per-stream age limits, in seconds.

    A value older than ``*_fresh_s`` is reported STALE; older than
    ``*_stale_s`` the field drops back to NO_DATA. These limits are the only
    thing standing between the operator and a value that looks live but is not.
    """

    model_config = {"extra": "forbid"}

    position_fresh_s: float = 2.0
    position_stale_s: float = 10.0
    battery_fresh_s: float = 5.0
    battery_stale_s: float = 30.0
    gps_fresh_s: float = 5.0
    gps_stale_s: float = 30.0
    attitude_fresh_s: float = 2.0
    attitude_stale_s: float = 10.0
    velocity_fresh_s: float = 2.0
    velocity_stale_s: float = 10.0
    flight_mode_fresh_s: float = 5.0
    flight_mode_stale_s: float = 30.0
    health_fresh_s: float = 10.0
    health_stale_s: float = 60.0
    default_fresh_s: float = 5.0
    default_stale_s: float = 30.0


class ConnectionConfig(BaseModel):
    model_config = {"extra": "forbid"}

    # Open a pymavlink transport for inbound telemetry only. Suppresses every
    # outbound MAVLink message, including telemetry and parameter requests.
    receive_only: bool = False

    # Required only for commands:sitl links. The launcher writes this manifest;
    # the adapter verifies process/socket consistency. These runtime values
    # are expected values only: this application does not independently verify
    # artifact provenance or prove the image loaded by Windows. No built-in
    # SITL executable/hash default is provided.
    sitl_manifest_file: str | None = None
    sitl_executable_path: str | None = None
    sitl_executable_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")

    # A drone is DEGRADED after this long without a heartbeat, DISCONNECTED
    # after ``heartbeat_lost_s``.
    heartbeat_degraded_s: float = 3.0
    heartbeat_lost_s: float = 10.0

    connect_timeout_s: float = 30.0
    identity_probe_timeout_s: float = 15.0
    reconnect_initial_delay_s: float = 1.0
    reconnect_max_delay_s: float = 30.0
    reconnect_backoff_factor: float = 2.0

    # Require the passive pymavlink probe to confirm system_id before MAVSDK
    # is allowed to attach. Strongly recommended for multi-drone operation.
    require_identity_probe: bool = True
    # If the probe cannot run (e.g. endpoint type unsupported), refuse to
    # connect rather than guessing which airframe is on the other end.
    fail_closed_on_identity: bool = True

    # Path to the mavsdk_server binary. When None the mavsdk python package
    # bundled binary is used.
    mavsdk_server_bin: str | None = None

    # MAVLink identity this GCS presents on the network.
    gcs_system_id: int = Field(default=245, ge=1, le=255)
    gcs_component_id: int = Field(default=190, ge=1, le=255)


class TelemetryRatesConfig(BaseModel):
    """Requested telemetry stream rates, in Hz.

    ArduPilot grants these on a best-effort basis and the available bandwidth on a
    telemetry radio is limited, so keep them modest for a real RF link.
    A rate of 0 means "leave the autopilot default alone".
    """

    model_config = {"extra": "forbid"}

    position_hz: float = 4.0
    velocity_hz: float = 2.0
    attitude_hz: float = 2.0
    battery_hz: float = 1.0
    gps_info_hz: float = 1.0
    health_hz: float = 1.0
    landed_state_hz: float = 1.0
    home_hz: float = 0.2
    # Setting rates can fail on links that do not support the command; that is
    # logged and tolerated rather than treated as a connection failure.
    tolerate_rate_failures: bool = True


class SafetyThresholds(BaseModel):
    """Mission-supervisor thresholds.

    These are advisory: ArduPilot failsafes remain authoritative for the aircraft.
    These drive GCS alerts and mission gating only.
    """

    model_config = {"extra": "forbid"}

    battery_warning_pct: float = 40.0
    battery_critical_pct: float = 25.0
    battery_emergency_pct: float = 15.0
    battery_min_for_takeoff_pct: float = 50.0
    battery_min_for_delivery_pct: float = 45.0
    # Reserve that must remain after a delivery round trip.
    battery_reserve_pct: float = 25.0
    # Conservative consumption estimate used by delivery feasibility.
    battery_pct_per_km: float = 4.0
    battery_pct_per_minute_hover: float = 1.2

    min_satellites: int = 8
    min_gps_fix_type: int = 3  # 3 = 3D fix

    geofence_warning_margin_m: float = 25.0

    mission_max_duration_s: int = 1800
    mission_warning_remaining_s: int = 300

    max_delivery_distance_m: float = 3000.0
    delivery_cruise_speed_mps: float = 8.0
    delivery_hover_time_s: float = 45.0
    # Delivery dispatch will not proceed on an uncalibrated energy model.
    # Set true ONLY for bench work where no aircraft can actually launch;
    # it converts the blocking calibration check into a warning.
    allow_uncalibrated_delivery: bool = False

    # Telemetry considered too old for any command to be authorised.
    command_requires_telemetry_age_s: float = 5.0


class SurvivorConfig(BaseModel):
    model_config = {"extra": "forbid"}

    min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)
    auto_confirm_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    # Two detections within this radius are duplicate *candidates*.
    duplicate_radius_m: float = 25.0
    # ...and within this time window.
    duplicate_window_s: float = 900.0
    # Corroborating observations needed for automatic confirmation when the
    # single-shot confidence is below ``auto_confirm_confidence``.
    corroborations_for_confirm: int = 2
    # Detections whose reported position accuracy is worse than this are kept
    # but never auto-confirmed.
    max_auto_confirm_accuracy_m: float = 30.0
    max_detection_age_s: float = 120.0
    # A single detection, however confident, confirms a survivor only when
    # this is switched on. Off by default: a "person" from the classifier is
    # not yet a confirmed survivor (docs/SURVIVOR_DETECTION_IMPLEMENTATION.md).
    auto_confirm_single_detection: bool = False
    # Sightings by the same aircraft count as independent corroboration only
    # when at least this far apart (a revisit, not consecutive frames).
    independent_observation_gap_s: float = Field(default=30.0, gt=0)
    # Events buffered on the companion during a link outage are accepted up
    # to this age -- only with the vehicle pose recorded at capture time.
    max_buffered_detection_age_s: float = Field(default=1800.0, gt=0)
    # The GCS projects a pixel with its *live* telemetry only when the
    # detection is at most this old; older ones need the pose at capture.
    max_pose_skew_s: float = Field(default=2.0, gt=0)
    # Stage E1: a companion track seen in fewer frames than this is flicker
    # and is refused. Keep it equal to the companion's tracker.min_hits.
    min_track_frames: int = Field(default=3, ge=1)
    # Stage E4: automatic re-look of an unconfirmed survivor
    # (app/services/relook.py). Attempts per survivor, then LOST; each task is
    # bounded in time; after the pattern is flown, a short wait for the report.
    relook_max_attempts: int = Field(default=2, ge=0)
    relook_timeout_s: float = Field(default=900.0, gt=0)
    relook_grace_s: float = Field(default=30.0, ge=0)
    # A companion whose clock is wrong (no NTP/GPS time in the field) would have
    # every detection refused as "from the future" or "too old". When sent_at
    # differs from the GCS clock by more than this, timestamps are corrected by
    # that offset (network latency is far smaller) and the correction recorded.
    clock_skew_correction_s: float = Field(default=5.0, gt=0)
    # Location quality bands (VALID <= max_auto_confirm_accuracy_m).
    approximate_accuracy_m: float = Field(default=75.0, gt=0)
    # Evidence images posted by companion computers.
    evidence_dir: str = "data/evidence"
    max_evidence_bytes: int = Field(default=5_000_000, gt=0)


class DeliveryFlightConfig(BaseModel):
    """Stage F: the shape of an orchestrated delivery flight.

    The plan flies to a point above the survivor at the mission's delivery
    (transit) altitude, descends to ``drop_height_m`` and holds there for
    ``hold_s`` -- the only window in which the GCS may release (F3) -- then
    climbs back to transit altitude and returns to launch. If no release is
    sent in the window (link lost, a check failed), the aircraft carries on
    and comes home: it never hovers indefinitely over a person.
    """

    drop_height_m: float = Field(default=10.0, ge=3.0, le=60.0)
    hold_s: float = Field(default=60.0, ge=10.0, le=600.0)
    approach_speed_mps: float = Field(default=2.0, gt=0.0, le=10.0)
    #: Acceptance radius of the drop point (ArduPilot WP radius for that item).
    drop_acceptance_radius_m: float = Field(default=1.0, gt=0.0, le=10.0)
    #: AT_TARGET only within this horizontal distance and height band.
    arrival_radius_m: float = Field(default=5.0, gt=0.0, le=30.0)
    arrival_height_tolerance_m: float = Field(default=2.0, gt=0.0, le=10.0)
    #: F3, the release: only this close to the drop point (and in the height
    #: band above), this still, and with this much of the hold left.
    release_radius_m: float = Field(default=3.0, gt=0.0, le=30.0)
    release_max_ground_speed_mps: float = Field(default=0.5, gt=0.0, le=3.0)
    release_max_vertical_speed_mps: float = Field(default=0.5, gt=0.0, le=3.0)
    release_margin_s: float = Field(default=15.0, ge=0.0, le=600.0)
    #: Attempts per flight. Only a release that was refused or never sent is
    #: tried again; one with an unknown outcome never is.
    release_max_attempts: int = Field(default=3, ge=1, le=10)
    #: F4: how long to wait for a position received after the acceptance.
    release_evidence_wait_s: float = Field(default=3.0, ge=0.0, le=10.0)
    #: F5, recovery. Flights one survivor may get, over all aircraft.
    max_flights_per_survivor: int = Field(default=3, ge=1, le=10)
    #: Kits that may be used on one survivor: a second one follows a release
    #: that was commanded but could not be shown to be a delivery.
    max_kits_per_survivor: int = Field(default=2, ge=1, le=5)
    #: A delivery flight still open this long after it was seen flying is
    #: reported to the operator (never given away: it may still be flying).
    overdue_after_s: float = Field(default=900.0, ge=60.0, le=7200.0)
    #: Separation from every other aircraft (``app.services.separation``): a
    #: delivery is sent only if its whole flight stays this far apart from
    #: theirs, horizontally or vertically. If it would not at the mission's
    #: delivery altitude, higher ones are tried in steps of the vertical
    #: separation; if none is clear, it waits.
    vertical_separation_m: float = Field(default=5.0, ge=3.0, le=50.0)
    horizontal_separation_m: float = Field(default=10.0, ge=5.0, le=200.0)
    max_altitude_steps: int = Field(default=4, ge=0, le=20)

    @model_validator(mode="after")
    def _release_inside_the_hold(self) -> DeliveryFlightConfig:
        if self.release_radius_m > self.arrival_radius_m:
            raise ValueError("release_radius_m must not exceed arrival_radius_m")
        if self.release_margin_s >= self.hold_s:
            raise ValueError("release_margin_s must be shorter than hold_s")
        return self


class LaunchAreaConfig(BaseModel):
    """Stage 1A: taking turns in the one shared launch area.

    Timing only. No distance or height lives here: "cleared" means TAKEOFF
    verified at its commanded height (approved 2026-12-22), and "above the
    launch area" uses the delivery separation settings, which are UNVALIDATED.
    Neither value below ever frees the area; they only stop *waiting*.
    """

    model_config = {"extra": "forbid"}

    #: How long Start waits for the area between launches before it stops
    #: launching the rest (those already up keep flying; nothing is freed).
    start_wait_s: float = Field(default=120.0, gt=0, le=900)
    #: A queued request not repeated for this long leaves the queue. The
    #: orchestrator repeats its requests every pass. Fairness only.
    request_ttl_s: float = Field(default=5.0, gt=0, le=60)
    #: How often a waiting Start looks at the area again.
    poll_s: float = Field(default=0.2, gt=0, le=5)


class ReassignmentConfig(BaseModel):
    """Automatic scout-availability assessment and sector reassignment.

    Timing values only. Battery thresholds come from ``safety`` and the
    calibrated energy model -- nothing here invents a battery, altitude or
    fence value (docs/AUTOMATIC_SECTOR_REASSIGNMENT.md).
    """

    model_config = {"extra": "forbid"}

    enabled: bool = True
    #: Evaluation period of the availability monitor.
    interval_s: float = Field(default=1.0, gt=0)
    #: No telemetry for this long: SUSPECTED_FAILURE (a dropped packet or two
    #: never gets here -- telemetry arrives several times a second).
    suspect_after_s: float = Field(default=5.0, gt=0)
    #: No telemetry for this long: UNAVAILABLE (confirmed loss).
    unavailable_after_s: float = Field(default=20.0, gt=0)
    #: An autopilot failsafe mode, unexpected landing or critical battery must
    #: persist this long before the scout is confirmed unavailable.
    confirm_condition_s: float = Field(default=3.0, ge=0)
    #: A returning scout must be healthy this long before it is RECOVERED.
    recovery_stable_s: float = Field(default=10.0, gt=0)
    #: Stage D4 auto-rejoin: a RECOVERED scout that stays healthy for another
    #: ``recovery_stable_s`` becomes AVAILABLE for NEW work (still judged by
    #: D2). Its previous work is never given back automatically. False keeps
    #: the operator's accept_recovery as the only way back.
    auto_rejoin: bool = True
    #: autonomous      -- (default, Stage D3) the system approves a proposal
    #:                    whose every check PASSes; a WARN blocks it by policy
    #:                    instead of waiting for an operator. Approval never
    #:                    bypasses the execution gate, which still refuses
    #:                    every aircraft action in this build.
    #: autonomous_sitl -- a fully-passing proposal is executed automatically,
    #:                    but only when the replacement is an ArduPilot SITL
    #:                    vehicle.
    #: propose        -- every reassignment waits for operator approval.
    mode: Literal["autonomous", "autonomous_sitl", "propose"] = "autonomous"
    #: After the new plan is started, how long telemetry has to show the
    #: replacement flying it before ownership changes.
    handover_timeout_s: float = Field(default=60.0, gt=0)
    #: Remediation R-3 (W-4): a lost scout last seen landing, returning or
    #: under a GCS failsafe is only *expected* to leave. Its airspace counts
    #: as clear once the time that needs has passed since its last contact,
    #: at these deliberately slow rates plus the margin. Observed on the
    #: ground clears at once; an unknown altitude or home never clears.
    clearance_descent_mps: float = Field(default=0.5, gt=0)
    clearance_return_mps: float = Field(default=3.0, gt=0)
    clearance_margin_s: float = Field(default=30.0, ge=0)
    #: Used when FS_GCS_TIMEOUT was not read from the aircraft.
    clearance_fs_gcs_timeout_s: float = Field(default=5.0, ge=0)


class CommandConfig(BaseModel):
    model_config = {"extra": "forbid"}

    default_timeout_s: float = 15.0
    arm_timeout_s: float = 15.0
    takeoff_timeout_s: float = 60.0
    land_timeout_s: float = 180.0
    rtl_timeout_s: float = 30.0
    mission_upload_timeout_s: float = 120.0
    # How long a completed idempotency key stays reserved.
    idempotency_ttl_s: float = 600.0
    # Poll interval when verifying that the aircraft actually changed state.
    verification_poll_s: float = 0.5
    # How long to wait for observable state change after an acknowledgement.
    verification_timeout_s: float = 20.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app_name: str = "NIDAR RescueSwarm GCS"
    environment: Literal["development", "bench", "field", "production"] = "development"
    debug: bool = False
    api_prefix: str = "/api/v1"

    # --- persistence -----------------------------------------------------
    database_url: str = "postgresql+asyncpg://gcs:gcs@localhost:5432/nidar_gcs"
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_echo: bool = False

    # --- security --------------------------------------------------------
    secret_key: str = Field(default="CHANGE-ME-IN-PRODUCTION", min_length=8)
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 720
    # Shared secrets presented by companion computers when posting detections,
    # keyed by drone_id.
    companion_api_keys: dict[str, str] = Field(default_factory=dict)
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    rate_limit_commands_per_minute: int = 60
    # Failed sign-ins tolerated per (source address, username) and per source
    # address within the window before further attempts get 429. Keyed on the
    # pair rather than the username alone so that a hostile device cannot lock
    # the mission operator out of their own station by guessing at their name.
    login_failures_per_account: int = Field(default=10, ge=1)
    login_failures_per_source: int = Field(default=30, ge=1)
    login_failure_window_s: float = Field(default=300.0, gt=0)
    # Peers allowed to report the real client address in X-Forwarded-For.
    # Empty (the default) means the header is ignored: the console is served
    # by this process directly, so any such header came from the client itself
    # and would let it forge the address written to the audit log.
    trusted_proxies: list[str] = Field(default_factory=list)
    # A WebSocket must present its token in the first frame within this time.
    websocket_auth_timeout_s: float = Field(default=5.0, gt=0, le=60)
    # How often an open WebSocket re-checks that its account is still active,
    # so a deactivated operator stops receiving live aircraft data promptly
    # rather than when the token finally expires.
    websocket_session_recheck_s: float = Field(default=15.0, gt=0, le=300)

    # --- fleet -----------------------------------------------------------
    fleet_config_file: str = "config/fleet.yaml"
    camera_config_file: str = "config/cameras.yaml"
    # --- video gateways (MediaMTX on each companion computer) ------------
    # How long a browser playback token stays valid for starting a session.
    # An established WebRTC session is not cut when its token expires.
    video_playback_token_ttl_s: float = Field(default=60.0, gt=0, le=600)
    # Credentials the backend presents to each gateway's status API. The
    # gateway's auth hook sends them back here to be checked, so they never
    # live in the gateway config. Empty = only the Pi itself may use its API.
    video_gateway_api_user: str = ""
    video_gateway_api_password: str = ""
    # Gateway status poll interval, and how long inbound media may stop
    # before a camera is STALE.
    video_gateway_poll_s: float = Field(default=2.0, ge=0.5, le=30)
    video_media_stale_s: float = Field(default=5.0, ge=1, le=60)
    # Measured energy characteristics of the delivery airframe. A missing
    # file means UNCALIBRATED, which blocks delivery dispatch.
    energy_model_file: str = "config/energy_model.yaml"

    # --- operator console (served locally; never from a CDN) --------------
    # Pre-downloaded basemap tiles, laid out as {z}/{x}/{y}.jpg. Mounted at
    # /tiles only when the directory exists, so a station with no cached
    # imagery behaves exactly as before. The console degrades to a coordinate
    # grid rather than failing.
    tile_dir: str = "tiles"
    # Built frontend (`npm run build` in frontend/). Served at /console when
    # present so the ground station needs no second web server.
    console_dist_dir: str = "frontend/dist"

    # Which physical mechanism attests that a payload was actually released.
    # OPERATOR is the safe default: it requires a human to say so rather than
    # assuming a release that no sensor observed. Change it to
    # PAYLOAD_MECHANISM or SENSOR once that hardware reports in.
    delivery_confirmation_source: Literal[
        "PAYLOAD_MECHANISM", "COMPANION_COMPUTER", "OPERATOR", "SENSOR"
    ] = "OPERATOR"
    delivery_confirmation_timeout_s: float = 120.0
    # Automatic dispatch of a delivery aircraft on survivor confirmation.
    # Off by default: launching an aircraft is an operator decision.
    auto_dispatch_deliveries: bool = False

    # --- runtime tunables ------------------------------------------------
    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    telemetry_rates: TelemetryRatesConfig = Field(default_factory=TelemetryRatesConfig)
    freshness: TelemetryFreshnessConfig = Field(default_factory=TelemetryFreshnessConfig)
    safety: SafetyThresholds = Field(default_factory=SafetyThresholds)
    survivor: SurvivorConfig = Field(default_factory=SurvivorConfig)
    command: CommandConfig = Field(default_factory=CommandConfig)
    reassignment: ReassignmentConfig = Field(default_factory=ReassignmentConfig)
    delivery_flight: DeliveryFlightConfig = Field(default_factory=DeliveryFlightConfig)
    launch_area: LaunchAreaConfig = Field(default_factory=LaunchAreaConfig)

    # --- engines ---------------------------------------------------------
    safety_engine_interval_s: float = 1.0
    fleet_broadcast_interval_s: float = 1.0
    telemetry_persist_interval_s: float = 1.0
    telemetry_persist_min_distance_m: float = 2.0
    system_health_interval_s: float = 5.0

    # Start the drone connection manager on application startup. Disabled in
    # unit tests; never disabled in the field.
    enable_drone_connections: bool = True
    enable_safety_engine: bool = True

    log_level: str = "INFO"
    log_json: bool = True
    log_dir: str = "logs"

    @model_validator(mode="after")
    def _identity_probe_required_in_the_field(self) -> Settings:
        """Without the probe, any aircraft answering on D3's endpoint becomes D3.

        Disabling it is a bench convenience. With real aircraft on a shared
        network it is how a delivery command reaches a scout, so it is refused
        outright rather than left to a warning nobody reads.
        """
        if self.environment in ("field", "production") and not (
            self.connection.require_identity_probe and self.connection.fail_closed_on_identity
        ):
            raise ValueError(
                f"ENVIRONMENT={self.environment} requires CONNECTION__REQUIRE_IDENTITY_PROBE=true "
                "and CONNECTION__FAIL_CLOSED_ON_IDENTITY=true"
            )
        return self

    @model_validator(mode="after")
    def _no_development_secrets_near_aircraft(self) -> Settings:
        """Refuse to start next to real aircraft with placeholder secrets.

        The secret key signs operator sessions and camera playback tokens; the
        companion keys authenticate detections and delivery confirmations.
        A default or placeholder value there means anyone who has read this
        repository can command or deceive the GCS. Development is exempt.
        """
        if self.environment == "development":
            return self
        problems: list[str] = []
        if self.secret_key == "CHANGE-ME-IN-PRODUCTION" or len(self.secret_key) < 32:
            problems.append("SECRET_KEY must be set to a random value of at least 32 characters")
        weak = sorted(
            drone for drone, key in self.companion_api_keys.items()
            if "REPLACE" in key.upper() or len(key) < 24
        )
        if weak:
            problems.append(
                f"COMPANION_API_KEYS for {', '.join(weak)} are placeholders or too short"
            )
        if "REPLACE" in self.video_gateway_api_password.upper():
            problems.append("VIDEO_GATEWAY_API_PASSWORD is still the placeholder")
        if problems:
            raise ValueError(
                f"ENVIRONMENT={self.environment} refused: " + "; ".join(problems)
            )
        return self

    def load_energy_model(self) -> EnergyModelConfig:
        """Load the delivery energy model.

        Defaults to an explicitly uncalibrated model when the file is absent,
        which is the honest state of an airframe nobody has measured yet.
        """
        return load_energy_model(self.energy_model_file)

    def load_fleet(self) -> FleetConfig:
        """Load the fleet definition from file, then apply env overrides.

        ``DRONE_<ID>_CONNECTION`` overrides the endpoint for a drone already
        declared in the fleet file. The file remains the single place where
        identity (role, system id, hardware uid) is declared, so an env var
        can never silently re-point a *role* at the wrong airframe.
        """
        path = Path(self.fleet_config_file)
        raw: dict[str, Any] = {"drones": []}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"{path} must contain a mapping at the top level")
            raw = loaded
        fleet = FleetConfig.model_validate(raw)
        env = self._fleet_overrides()
        for drone in fleet.drones:
            override = env.get(f"DRONE_{drone.drone_id}_CONNECTION")
            if override:
                drone.connection_endpoint = override.strip()
            uid = env.get(f"DRONE_{drone.drone_id}_HARDWARE_UID")
            if uid:
                drone.expected_hardware_uid = uid.strip()
            enabled = env.get(f"DRONE_{drone.drone_id}_ENABLED")
            if enabled is not None and enabled.strip() != "":
                drone.enabled = _parse_bool(f"DRONE_{drone.drone_id}_ENABLED", enabled)
        # Re-check uniqueness *after* overrides: an env var must not be able to
        # put two aircraft on one COM port -- or point a command-enabled
        # simulator entry at a real aircraft (the DroneConfig check re-runs).
        fleet = FleetConfig.model_validate({"drones": [d.model_dump() for d in fleet.drones]})
        simulated = [d.drone_id for d in fleet.drones if d.commands == "sitl" and d.enabled]
        if simulated and self.environment in ("field", "production"):
            raise ValueError(
                f"ENVIRONMENT={self.environment} refused: {', '.join(simulated)} "
                "configured with commands: sitl (simulator only)"
            )
        if simulated:
            validate_sitl_fleet(fleet)
        return fleet

    def _fleet_overrides(self) -> dict[str, str]:
        """DRONE_* values from the .env file, overridden by the process environment.

        pydantic-settings only maps declared fields, so per-aircraft keys in
        .env would otherwise be silently ignored.
        """
        values: dict[str, str] = {}
        env_file = self.model_config.get("env_file")
        if isinstance(env_file, str) and Path(env_file).is_file():
            from dotenv import dotenv_values

            values.update(
                {k: v for k, v in dotenv_values(env_file).items()
                 if v is not None and k.startswith("DRONE_")}
            )
        values.update({k: v for k, v in os.environ.items() if k.startswith("DRONE_")})
        return values


def _parse_bool(name: str, value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be true or false, got {value!r}")


def _endpoint_key(endpoint: str) -> str:
    """Endpoints that address the same physical port compare equal."""
    match = re.match(r"^serial://(?P<dev>[^:]+|/[^:]*)", endpoint.strip(), re.IGNORECASE)
    if match:
        device = match.group("dev")
        return "serial:" + (device.upper() if device.upper().startswith("COM") else device)
    return endpoint.strip()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


@lru_cache(maxsize=1)
def get_fleet_config() -> FleetConfig:
    return get_settings().load_fleet()


@lru_cache(maxsize=1)
def get_energy_model() -> EnergyModelConfig:
    return get_settings().load_energy_model()


def reset_settings_cache() -> None:
    """Test hook -- never called from request handling."""
    get_settings.cache_clear()
    get_fleet_config.cache_clear()
    get_energy_model.cache_clear()

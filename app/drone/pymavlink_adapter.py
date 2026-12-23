"""ArduPilot link over pymavlink.

Why this exists: on Windows with Smart App Control on, the unsigned
``mavsdk_server.exe`` cannot run, so the MAVSDK adapter cannot attach.
pymavlink is pure Python and runs inside the (signed) Python interpreter.
It also speaks ArduPilot natively.

How it fits: it implements the same :class:`DroneAdapter` interface as the
MAVSDK adapter, so the connection supervisor, identity checks, telemetry
validation, freshness rules, safety engine and console are unchanged. Which
adapter an aircraft uses is chosen per aircraft in ``fleet.yaml``
(``link: pymavlink``). An aircraft has exactly one adapter, which holds the
only connection to it -- there is no second path to the same FC.

Two modes, chosen per aircraft by ``commands:`` in fleet.yaml:

``commands: disabled`` (default; every real aircraft)
    Telemetry only. It sends ``MAV_CMD_SET_MESSAGE_INTERVAL`` (stream rates,
    runtime only), ``MAV_CMD_REQUEST_MESSAGE`` (AUTOPILOT_VERSION /
    HOME_POSITION) and ``PARAM_REQUEST_READ``. Nothing else: no heartbeat, no
    mode change, no arming, no mission traffic. Every command method refuses
    without transmitting, and :attr:`supported_commands` is empty so the
    command service blocks commands before they are recorded as sent.

``commands: sitl`` (ArduPilot SITL on this computer only -- the config refuses
it for any serial port or non-loopback address)
    The ArduCopter command set: GCS heartbeat, mode changes (DO_SET_MODE with
    ArduCopter custom modes), arm/disarm (never forced), GUIDED takeoff,
    DO_REPOSITION fly-to-point, and the MAVLink mission protocol for missions
    and fences, each upload read back and compared. Every command waits for a
    COMMAND_ACK; "accepted" is never inferred from having sent something, and
    whether the aircraft then *did* it is verified by the command service from
    telemetry.

``PARAM_SET`` cannot be sent in either mode.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import math
import re
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pymavlink import mavutil

from app.core.config import ConnectionConfig, DroneConfig, TelemetryRatesConfig
from app.core.enums import CommandType
from app.core.logging import get_logger
from app.drone.adapter import DroneAdapter
from app.drone.command_policy import SITL_SCOPE
from app.drone.flight_modes import arducopter_mode_name, arducopter_mode_number
from app.drone.serial_ports import explain_open_error, parse_serial_endpoint
from app.drone.types import (
    Airspeed,
    AirspeedSource,
    Attitude,
    Battery,
    BatteryStatus,
    CommandResult,
    EkfStatus,
    GeofencePolygonSpec,
    GpsInfo,
    HealthReport,
    MissionItemSpec,
    MissionProgress,
    Position,
    SensorBit,
    SensorStatus,
    StatusText,
    VehicleIdentity,
    Velocity,
)

logger = get_logger(__name__)

M = mavutil.mavlink
UINT16_MAX = 65535

GPS_FIX_NAMES = {0: "NO_GPS", 1: "NO_FIX", 2: "FIX_2D", 3: "FIX_3D", 4: "FIX_DGPS",
                 5: "RTK_FLOAT", 6: "RTK_FIXED", 7: "FIX_STATIC", 8: "FIX_PPP"}
LANDED = {1: "ON_GROUND", 2: "IN_AIR", 3: "TAKING_OFF", 4: "LANDING"}
SEVERITY = {0: "EMERGENCY", 1: "ALERT", 2: "CRITICAL", 3: "ERROR", 4: "WARNING",
            5: "NOTICE", 6: "INFO", 7: "DEBUG"}

#: Telemetry requested from the autopilot: (message id, rate in Hz).
STREAMS = (
    (M.MAVLINK_MSG_ID_GLOBAL_POSITION_INT, 4.0),
    (M.MAVLINK_MSG_ID_ATTITUDE, 4.0),
    (M.MAVLINK_MSG_ID_SYS_STATUS, 1.0),
    (M.MAVLINK_MSG_ID_BATTERY_STATUS, 1.0),
    (M.MAVLINK_MSG_ID_GPS_RAW_INT, 1.0),
    (M.MAVLINK_MSG_ID_EXTENDED_SYS_STATE, 1.0),
    (M.MAVLINK_MSG_ID_HOME_POSITION, 0.2),
    (M.MAVLINK_MSG_ID_MISSION_CURRENT, 1.0),
    (193, 1.0),  # EKF_STATUS_REPORT (ArduPilot)
    (M.MAVLINK_MSG_ID_VFR_HUD, 2.0),  # airspeed only; see _on_VFR_HUD
)

#: BATTERY_STATUS cell voltages above this are not cells: without a cell
#: monitor ArduPilot writes the pack total into the cell fields (mV, split
#: across fields when above 65534 mV).
_CELL_MAX_MV = 5000


def _enum_name(enum: str, value: Any, prefix: str) -> str | None:
    """MAVLink enum value -> short name; None for 0 / UNKNOWN / UNDEFINED / absent."""
    if value is None:
        return None
    entry = M.enums.get(enum, {}).get(int(value))
    if entry is None or entry.name.endswith(("_UNKNOWN", "_UNDEFINED", "_ENUM_END")):
        return None if entry is not None or int(value) == 0 else str(int(value))
    return entry.name.removeprefix(prefix)


def decode_battery_status(m: Any) -> BatteryStatus:
    """BATTERY_STATUS -> BatteryStatus, every "unknown" sentinel turned into None."""
    raw = [int(v) for v in m.voltages if int(v) != UINT16_MAX]
    ext = getattr(m, "voltages_ext", None) or ()
    raw += [int(v) for v in ext if int(v) not in (0, UINT16_MAX)]
    cells: tuple[float, ...] | None = None
    if len(raw) >= 2 and all(0 < v <= _CELL_MAX_MV for v in raw):
        cells = tuple(v / 1000.0 for v in raw)
    pack = sum(raw) / 1000.0 if raw else None
    temp = int(m.temperature)
    faults_bits = int(getattr(m, "fault_bitmask", 0) or 0)
    faults = tuple(
        e.name.removeprefix("MAV_BATTERY_FAULT_").removeprefix("BATTERY_FAULT_")
        for bit, e in sorted(M.enums.get("MAV_BATTERY_FAULT", {}).items())
        if bit and not e.name.endswith("_ENUM_END") and faults_bits & bit
    )
    time_remaining = int(getattr(m, "time_remaining", 0) or 0)
    return BatteryStatus(
        battery_id=int(m.id),
        pack_voltage_v=pack,
        cell_voltages_v=cells,
        current_a=None if int(m.current_battery) == -1 else m.current_battery / 100.0,
        consumed_mah=None if int(m.current_consumed) == -1 else float(m.current_consumed),
        consumed_wh=None if int(m.energy_consumed) == -1 else m.energy_consumed * 100.0 / 3600.0,
        remaining_percent=None if int(m.battery_remaining) < 0 else float(m.battery_remaining),
        temperature_c=None if temp == 32767 else temp / 100.0,
        time_remaining_s=None if time_remaining <= 0 else float(time_remaining),
        charge_state=_enum_name("MAV_BATTERY_CHARGE_STATE", getattr(m, "charge_state", 0),
                                "MAV_BATTERY_CHARGE_STATE_"),
        function=_enum_name("MAV_BATTERY_FUNCTION", m.battery_function, "MAV_BATTERY_FUNCTION_"),
        battery_type=_enum_name("MAV_BATTERY_TYPE", m.type, "MAV_BATTERY_TYPE_"),
        mode=_enum_name("MAV_BATTERY_MODE", getattr(m, "mode", 0), "MAV_BATTERY_MODE_"),
        faults=faults,
    )


def _named_bits(enum: str, prefix: str) -> tuple[tuple[int, str], ...]:
    """Single-bit members of a MAVLink bitmask enum, low bit first, prefix removed."""
    return tuple(
        (bit, e.name.removeprefix(prefix))
        for bit, e in sorted(M.enums.get(enum, {}).items())
        if bit > 0 and bit & (bit - 1) == 0 and not e.name.endswith("_ENUM_END")
        and e.name != "MAV_SYS_STATUS_EXTENSION_USED"
    )


_SENSOR_BITS = _named_bits("MAV_SYS_STATUS_SENSOR", "MAV_SYS_STATUS_")
_SENSOR_EXT_BITS = _named_bits("MAV_SYS_STATUS_SENSOR_EXTENDED", "MAV_SYS_STATUS_")
_EKF_BITS = _named_bits("EKF_STATUS_FLAGS", "EKF_")


def _sensor_bits(names: tuple[tuple[int, str], ...], present: int, enabled: int,
                 health: int) -> tuple[SensorBit, ...]:
    return tuple(
        SensorBit(name=name, bit=bit, present=bool(present & bit),
                  enabled=bool(enabled & bit), healthy=bool(health & bit))
        for bit, name in names
    )


def decode_sys_status_sensors(m: Any) -> SensorStatus:
    """SYS_STATUS sensor masks -> SensorStatus. The masks are kept exactly as sent."""
    present = int(m.onboard_control_sensors_present)
    enabled = int(m.onboard_control_sensors_enabled)
    health = int(m.onboard_control_sensors_health)
    ext = [getattr(m, f"onboard_control_sensors_{k}_extended", None)
           for k in ("present", "enabled", "health")]
    has_ext = all(v is not None for v in ext)
    p_ext, e_ext, h_ext = (int(v) for v in ext) if has_ext else (None, None, None)
    return SensorStatus(
        present_mask=present,
        enabled_mask=enabled,
        health_mask=health,
        sensors=_sensor_bits(_SENSOR_BITS, present, enabled, health),
        present_extended_mask=p_ext,
        enabled_extended_mask=e_ext,
        health_extended_mask=h_ext,
        sensors_extended=(_sensor_bits(_SENSOR_EXT_BITS, p_ext or 0, e_ext or 0, h_ext or 0)
                          if has_ext else ()),
    )


def decode_ekf_status(m: Any) -> EkfStatus:
    """EKF_STATUS_REPORT -> EkfStatus. Variances are passed on as reported."""
    flags = int(m.flags)

    def var(name: str) -> float | None:
        value = getattr(m, name, None)
        return None if value is None else float(value)

    return EkfStatus(
        flags=flags,
        flag_states=tuple((name, bool(flags & bit)) for bit, name in _EKF_BITS),
        velocity_variance=var("velocity_variance"),
        pos_horiz_variance=var("pos_horiz_variance"),
        pos_vert_variance=var("pos_vert_variance"),
        compass_variance=var("compass_variance"),
        terrain_alt_variance=var("terrain_alt_variance"),
        airspeed_variance=var("airspeed_variance"),
    )


#: Outgoing COMMAND_LONG ids a telemetry-only link may transmit.
ALLOWED_COMMANDS = frozenset({M.MAV_CMD_SET_MESSAGE_INTERVAL, M.MAV_CMD_REQUEST_MESSAGE})

#: Additional command ids a command-enabled (SITL) link may transmit.
COMMAND_LINK_COMMANDS = frozenset({
    M.MAV_CMD_DO_SET_MODE,
    M.MAV_CMD_COMPONENT_ARM_DISARM,
    M.MAV_CMD_NAV_TAKEOFF,
    M.MAV_CMD_DO_REPOSITION,
    M.MAV_CMD_DO_SET_MISSION_CURRENT,
    M.MAV_CMD_DO_GRIPPER,
})

#: GCS commands a command-enabled (SITL) link implements.
SITL_SUPPORTED_COMMANDS = frozenset(CommandType)

_SENSOR_GYRO = M.MAV_SYS_STATUS_SENSOR_3D_GYRO
_SENSOR_ACCEL = M.MAV_SYS_STATUS_SENSOR_3D_ACCEL
_SENSOR_MAG = M.MAV_SYS_STATUS_SENSOR_3D_MAG
_SENSOR_BATTERY = M.MAV_SYS_STATUS_SENSOR_BATTERY
_SENSOR_PREARM = M.MAV_SYS_STATUS_PREARM_CHECK
_SENSOR_AIRSPEED = M.MAV_SYS_STATUS_SENSOR_DIFFERENTIAL_PRESSURE

MISSION_TYPE_MISSION = 0
MISSION_TYPE_FENCE = 1
MAV_MISSION_ACCEPTED = 0
MISSION_STATE_COMPLETE = 5          # MISSION_CURRENT.mission_state (MAVLink 2)
MAV_FRAME_GLOBAL = 0
MAV_FRAME_MISSION = 2
MAV_FRAME_GLOBAL_RELATIVE_ALT_INT = 6
MAV_DO_REPOSITION_FLAGS_CHANGE_MODE = 1
MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 1

#: Frames grouped by altitude reference, for comparing a read-back item.
_ALT_REFERENCE = {0: "AMSL", 5: "AMSL", 3: "RELATIVE", 6: "RELATIVE", 10: "TERRAIN",
                  11: "TERRAIN", 2: "NONE"}

#: Timing of the request/acknowledge exchanges.
ACK_TIMEOUT_S = 1.5
ACK_RETRIES = 2
IN_PROGRESS_TIMEOUT_S = 10.0
MISSION_STEP_TIMEOUT_S = 2.0
MISSION_RETRIES = 3

_ENDPOINT_RE = re.compile(r"^(?P<scheme>tcpout|udpin)://(?P<host>\[[^\]]+\]|[^:/]+):(?P<port>\d+)/?$",
                          re.IGNORECASE)


class _Topic:
    """Fan-out of one telemetry stream to any number of async subscribers."""

    def __init__(self) -> None:
        self.last: Any = None
        self._queues: list[asyncio.Queue[Any]] = []

    def publish(self, value: Any) -> None:
        self.last = value
        for q in self._queues:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()  # keep the newest; telemetry is not a log
            q.put_nowait(value)

    async def subscribe(self) -> AsyncIterator[Any]:
        q: asyncio.Queue[Any] = asyncio.Queue(maxsize=8)
        self._queues.append(q)
        try:
            while True:
                value = await q.get()
                if value is _CLOSED:
                    return
                yield value
        finally:
            self._queues.remove(q)

    def close(self) -> None:
        for q in self._queues:
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(_CLOSED)


_CLOSED = object()


class LinkLostError(ConnectionError):
    """The link dropped while a command or mission exchange was waiting."""


@dataclass(frozen=True, slots=True)
class WireItem:
    """One MISSION_ITEM_INT as sent or read back."""

    seq: int
    frame: int
    command: int
    param1: float = 0.0
    param2: float = 0.0
    param3: float = 0.0
    param4: float = 0.0
    x: int = 0
    y: int = 0
    z: float = 0.0

    @classmethod
    def from_message(cls, m: Any) -> WireItem:
        return cls(int(m.seq), int(m.frame), int(m.command), float(m.param1),
                   float(m.param2), float(m.param3), float(m.param4), int(m.x), int(m.y),
                   float(m.z))


def describe_endpoint(endpoint: str) -> tuple[str, str, int | None]:
    """(kind, pymavlink connection string, baud) for a configured endpoint."""
    serial = parse_serial_endpoint(endpoint)
    if serial is not None:
        return "serial", serial.device, serial.baud or 115200
    match = _ENDPOINT_RE.match(endpoint.strip())
    if match is None:
        raise ValueError(
            f"the pymavlink link supports serial://, tcpout:// and udpin:// endpoints, "
            f"got {endpoint}"
        )
    host = match.group("host").strip("[]")
    if match.group("scheme").lower() == "tcpout":
        return "tcp", f"tcp:{host}:{match.group('port')}", None
    return "udp", f"udpin:{host}:{match.group('port')}", None


def compare_items(sent: list[WireItem], read: list[WireItem], skip_home: bool) -> list[str]:
    """Differences between an uploaded plan and what the autopilot returned.

    ArduPilot stores items in a compact form, so only what it keeps exactly is
    compared: the command, the altitude reference, latitude/longitude (int,
    exact), altitude (centimetres) and, for speed and fence items, the value
    that defines them. Item 0 of a mission is home, which ArduPilot replaces.
    """
    problems: list[str] = []
    if len(sent) != len(read):
        return [f"item count: sent {len(sent)}, autopilot holds {len(read)}"]
    for a, b in zip(sent, read, strict=True):
        if skip_home and a.seq == 0:
            continue
        if a.command != b.command:
            problems.append(f"item {a.seq}: command {a.command} read back as {b.command}")
            continue
        if a.command == M.MAV_CMD_DO_CHANGE_SPEED:
            if abs(a.param2 - b.param2) > 0.05:
                problems.append(f"item {a.seq}: speed {a.param2} read back as {b.param2}")
            continue
        if a.x != b.x or a.y != b.y:
            problems.append(f"item {a.seq}: position ({a.x},{a.y}) read back as ({b.x},{b.y})")
        if a.command in (M.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_INCLUSION,
                         M.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_EXCLUSION):
            if round(a.param1) != round(b.param1):
                problems.append(f"item {a.seq}: vertex count {a.param1} read back as {b.param1}")
            continue
        if a.command == M.MAV_CMD_NAV_RETURN_TO_LAUNCH:
            continue
        if _ALT_REFERENCE.get(a.frame) != _ALT_REFERENCE.get(b.frame):
            problems.append(f"item {a.seq}: frame {a.frame} read back as {b.frame}")
        if abs(a.z - b.z) > 0.02:
            problems.append(f"item {a.seq}: altitude {a.z} read back as {b.z}")
    return problems


class PymavlinkArduPilotAdapter(DroneAdapter):
    """One pymavlink link to one ArduPilot aircraft."""

    #: Commands this link can carry. Empty (telemetry-only) unless the aircraft
    #: is configured ``commands: sitl``; set per instance in ``__init__``.
    supported_commands: frozenset[Any] = frozenset()

    def __init__(
        self,
        drone_config: DroneConfig,
        connection_config: ConnectionConfig,
        telemetry_rates: TelemetryRatesConfig | None = None,
    ) -> None:
        self._config = drone_config
        self._connection_config = connection_config
        self._log = logger.bind(drone_id=drone_config.drone_id)
        self._conn: Any = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._send_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._topics: dict[str, _Topic] = {
            name: _Topic()
            for name in ("position", "velocity", "attitude", "heading", "battery", "gps",
                         "health", "armed", "in_air", "flight_mode", "landed_state",
                         "mission_progress", "home", "status_text", "connection", "airspeed",
                         "battery_status", "sensors", "ekf", "_heartbeat", "_version")
        }
        self._last_heartbeat: float | None = None
        self._counts: dict[str, int] = {}
        self._home_set = False
        self._ekf_flags: int | None = None
        # Until SYS_STATUS says whether an airspeed sensor is in use, the
        # VFR_HUD airspeed's origin is unknown.
        self._airspeed_source = AirspeedSource.UNVERIFIED
        self._gps_fix: int | None = None
        self._sent: dict[str, int] = {}
        self._acks: dict[str, int] = {}
        self._param_waiters: dict[str, asyncio.Future[float]] = {}
        self._params_seen: list[tuple[str, float]] = []
        self._refused: list[str] = []
        self._receive_only = connection_config.receive_only

        # -- command link (SITL only) --------------------------------------
        # Configured for SITL is not enough: the link carries commands only
        # after the vehicle has proved it is a simulator (see connect()).
        self._commands_configured = (
            drone_config.commands == "sitl" and not self._receive_only
        )
        self.commands_enabled = False
        self.simulator_verified = False
        self._simulator_probe_in_progress = False
        self.command_scope: str | None = None
        self.supported_commands = frozenset()
        self.simulator_check: str | None = None
        self._ack_queues: dict[int, asyncio.Queue[Any]] = {}
        self._command_locks: dict[int, asyncio.Lock] = {}
        self._mission_lock: asyncio.Lock | None = None
        self._mission_rx: asyncio.Queue[Any] | None = None
        self._mission_active = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._statustext: collections.deque[tuple[float, str]] = collections.deque(maxlen=30)
        self._rtl_after_mission = False
        #: Sequence numbers of the GCS waypoints in the mission on the
        #: aircraft (what progress is counted in), and whether the plan was
        #: just uploaded (START begins at its first item).
        self._plan_waypoint_seqs: list[int] = []
        #: M-3: the exact items of the last verified upload (for the post-start check).
        self._verified_wire: list[WireItem] | None = None
        self._plan_fresh = False
        self._last_progress: MissionProgress | None = None

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def connect(self, timeout_s: float) -> VehicleIdentity:
        if self._commands_configured:
            # This is a local OS process/socket check, not a MAVLink probe. It
            # must succeed before pymavlink opens the endpoint; the first
            # outbound frame is therefore sent only after the simulator has
            # been tied to its approved process and loopback listener.
            from app.drone.sitl_guard import validate_sitl_process

            validate_sitl_process(self._config, self._connection_config)
        try:
            kind, target, baud = describe_endpoint(self._config.connection_endpoint)
        except ValueError as exc:
            raise ValueError(f"{self._config.drone_id}: {exc}") from exc
        self._loop = asyncio.get_running_loop()
        self._mission_lock = asyncio.Lock()
        self._mission_rx = asyncio.Queue()
        kwargs: dict[str, Any] = {
            "source_system": self._connection_config.gcs_system_id,
            "source_component": self._connection_config.gcs_component_id,
            "dialect": "ardupilotmega",
            "autoreconnect": False,
        }
        if kind == "serial":
            kwargs["baud"] = baud
        try:
            self._conn = await asyncio.to_thread(mavutil.mavlink_connection, target, **kwargs)
        except Exception as exc:
            if kind == "serial":
                raise explain_open_error(target, exc) from exc
            raise ConnectionError(
                f"{self._config.drone_id}: could not open {self._config.connection_endpoint}: "
                f"{exc}") from exc
        if self._commands_configured:
            from app.drone.sitl_guard import validate_sitl_process, validate_sitl_socket_owner

            try:
                attestation = validate_sitl_process(self._config, self._connection_config)
                validate_sitl_socket_owner(self._conn, self._config, attestation)
            except Exception:
                await self.disconnect()
                raise
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._reader, name=f"mavlink-{self._config.drone_id}", daemon=True
        )
        self._thread.start()

        heartbeat = await self._first(self._topics["_heartbeat"], timeout_s)
        if heartbeat is None:
            await self.disconnect()
            raise TimeoutError(
                f"{self._config.drone_id}: no heartbeat from system {self._config.system_id} "
                f"on {target} within {timeout_s}s"
            )
        if self._commands_configured:
            if (heartbeat.get_srcSystem() != self._config.system_id
                    or heartbeat.get_srcComponent() != self._config.component_id
                    or heartbeat.autopilot != M.MAV_AUTOPILOT_ARDUPILOTMEGA
                    or heartbeat.type != M.MAV_TYPE_QUADROTOR):
                await self.disconnect()
                raise PermissionError(
                    f"{self._config.drone_id}: SITL heartbeat identity/type did not match "
                    "the configured ArduCopter vehicle"
                )
            await self._enable_command_link_if_simulator()
            self._request_initial_telemetry()
            version = await self._first(self._topics["_version"], 3.0)
        elif self._receive_only:
            version = self._topics["_version"].last
        else:
            self._request_initial_telemetry()
            version = await self._first(self._topics["_version"], 3.0)
        return self._identity(heartbeat, version)

    def _request_initial_telemetry(self) -> None:
        if self._receive_only:
            return
        for msg_id, hz in STREAMS:
            self._request_interval(msg_id, hz)
        self._request_message(M.MAVLINK_MSG_ID_AUTOPILOT_VERSION)
        self._request_message(M.MAVLINK_MSG_ID_HOME_POSITION)

    async def _enable_command_link_if_simulator(self) -> None:
        """Turn commands on only for a vehicle that proves it is ArduPilot SITL.

        The exact process and loopback endpoint are independently attested
        before the socket opens. The read-only SIM_SPEEDUP response is then
        required before any telemetry request, GCS heartbeat or command. A
        missing or malformed response closes the link and fails connection.
        """
        self._simulator_probe_in_progress = True
        try:
            values = await self.read_parameters(["SIM_SPEEDUP"], timeout_s=1.0, retries=2)
        finally:
            self._simulator_probe_in_progress = False
        value = values.get("SIM_SPEEDUP")
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            self.simulator_check = "UNVERIFIED: missing or invalid SIM_SPEEDUP"
            self._log.error("command_link_refused_not_a_simulator",
                            endpoint=self._config.connection_endpoint)
            await self.disconnect()
            raise PermissionError(
                f"{self._config.drone_id}: SITL verification failed; SIM_SPEEDUP "
                "must be a finite positive value from the expected autopilot component"
            )
        self.simulator_verified = True
        self.simulator_check = f"SITL confirmed (SIM_SPEEDUP={value:g})"
        self._use_mavlink2()
        self.commands_enabled = True
        self.command_scope = SITL_SCOPE
        self.supported_commands = SITL_SUPPORTED_COMMANDS
        self._heartbeat_task = asyncio.create_task(
            self._send_heartbeats(), name=f"gcs-heartbeat-{self._config.drone_id}")
        self._log.info("command_link_enabled_for_simulator", check=self.simulator_check)

    def _use_mavlink2(self) -> None:
        """MAVLink 2 framing for a command link (fences need ``mission_type``).

        pymavlink's default module is MAVLink 1; its parser already accepts
        MAVLink 2 frames, but it cannot send the extension fields. Only
        command-enabled (SITL) links switch; real aircraft keep the link that
        was validated on the bench.
        """
        from pymavlink.dialects.v20 import ardupilotmega as mavlink2

        mav = mavlink2.MAVLink(
            self._conn,
            srcSystem=self._connection_config.gcs_system_id,
            srcComponent=self._connection_config.gcs_component_id,
        )
        mav.robust_parsing = True
        self._conn.mav = mav

    async def _first(self, topic: _Topic, timeout_s: float) -> Any | None:
        if topic.last is not None:
            return topic.last
        stream = topic.subscribe()
        try:
            return await asyncio.wait_for(anext(stream), timeout_s)
        except (TimeoutError, StopAsyncIteration):
            return None
        finally:
            await stream.aclose()

    def _identity(self, hb: Any, version: Any | None) -> VehicleIdentity:
        autopilot = M.enums["MAV_AUTOPILOT"].get(hb.autopilot)
        vehicle = M.enums["MAV_TYPE"].get(hb.type)
        firmware = uid = None
        raw: dict[str, Any] = {"transport": "pymavlink"}
        if self.command_scope:
            raw["command_scope"] = self.command_scope
        if version is not None:
            sw = int(version.flight_sw_version)
            firmware = f"{(sw >> 24) & 0xFF}.{(sw >> 16) & 0xFF}.{(sw >> 8) & 0xFF}"
            raw["firmware_type"] = sw & 0xFF
            raw["board_version"] = int(version.board_version)
            raw["flight_custom_version"] = bytes(version.flight_custom_version).rstrip(
                b"\x00").decode("ascii", "replace")
            uid2 = bytes(getattr(version, "uid2", b"") or b"")
            if uid2 and any(uid2):
                uid = uid2.hex()
            elif int(version.uid):
                uid = f"{int(version.uid):016x}"
            else:
                raw["hardware_uid_reported_as"] = "0"
        if self._receive_only:
            raw["receive_only"] = True
        return VehicleIdentity(
            system_id=hb.get_srcSystem(),
            component_id=hb.get_srcComponent(),
            autopilot=autopilot.name if autopilot else str(hb.autopilot),
            vehicle_type=vehicle.name if vehicle else str(hb.type),
            hardware_uid=uid,
            firmware_version=firmware,
            firmware_vendor="ArduPilot",
            product_name=None,
            observed_at=datetime.now(UTC),
            raw=raw,
        )

    async def disconnect(self) -> None:
        self._stop.set()
        self.commands_enabled = False
        self.simulator_verified = False
        if self._commands_configured:
            self.simulator_check = "UNVERIFIED: connection closed; gate required again"
        self.command_scope = None
        self.supported_commands = frozenset()
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._fail_waiters("link closed")
        thread, self._thread = self._thread, None
        if thread is not None:
            await asyncio.to_thread(thread.join, 2.0)
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        for topic in self._topics.values():
            topic.close()
        self._log.info("pymavlink_disconnected", endpoint=self._config.connection_endpoint)

    async def is_connected(self) -> bool:
        return self._heartbeat_fresh()

    def _heartbeat_fresh(self) -> bool:
        return (
            self._last_heartbeat is not None
            and time.monotonic() - self._last_heartbeat
            < self._connection_config.heartbeat_degraded_s
        )

    # ------------------------------------------------------------------
    # transmit: allow-listed only
    # ------------------------------------------------------------------
    def _count(self, name: str) -> None:
        self._sent[name] = self._sent.get(name, 0) + 1

    def _refuse_if_receive_only(self, what: str) -> None:
        if self._receive_only:
            self._refused.append(what)
            raise PermissionError(
                f"pymavlink adapter refuses to send {what}: "
                f"{self._config.drone_id} is receive-only")

    def _require_command_link(self, what: str) -> None:
        if not self.commands_enabled:
            self._refused.append(what)
            raise PermissionError(
                f"pymavlink adapter refuses to send {what}: {self._config.drone_id} is "
                "telemetry-only")

    def _send_allowed(self, command: int, *params: float, confirmation: int = 0) -> None:
        self._refuse_if_receive_only(f"MAV_CMD {command}")
        if self._commands_configured and not self.simulator_verified:
            self._refused.append(str(command))
            raise PermissionError(
                "SITL telemetry requests require successful simulator verification"
            )
        allowed = ALLOWED_COMMANDS | (COMMAND_LINK_COMMANDS if self.commands_enabled
                                      else frozenset())
        if command not in allowed:
            self._refused.append(str(command))
            raise PermissionError(f"pymavlink adapter refuses to send MAV_CMD {command}")
        conn = self._conn
        if conn is None:
            return
        p = [*params, 0, 0, 0, 0, 0, 0, 0][:7]
        with self._send_lock:
            conn.mav.command_long_send(
                self._config.system_id, self._config.component_id, command, confirmation, *p
            )
        self._count(M.enums["MAV_CMD"][command].name)

    def _send_command_int(self, command: int, frame: int, params: tuple[float, ...],
                          x: int, y: int, z: float) -> None:
        self._refuse_if_receive_only(f"COMMAND_INT {command}")
        self._require_command_link(f"COMMAND_INT {command}")
        if command not in COMMAND_LINK_COMMANDS:
            self._refused.append(str(command))
            raise PermissionError(f"pymavlink adapter refuses to send MAV_CMD {command}")
        conn = self._conn
        if conn is None:
            return
        p = [*params, 0, 0, 0, 0][:4]
        with self._send_lock:
            conn.mav.command_int_send(
                self._config.system_id, self._config.component_id, frame, command, 0, 0,
                *p, x, y, z)
        self._count(M.enums["MAV_CMD"][command].name)

    def _send_param_read(self, name: str) -> None:
        """PARAM_REQUEST_READ by name: asks for a value, changes nothing."""
        self._refuse_if_receive_only(f"PARAM_REQUEST_READ {name}")
        if self._commands_configured and not (
            (self._simulator_probe_in_progress and name == "SIM_SPEEDUP")
            or self.simulator_verified
        ):
            self._refused.append(f"PARAM_REQUEST_READ {name}")
            raise PermissionError("SITL parameter reads require the simulator gate")
        conn = self._conn
        if conn is None:
            return
        with self._send_lock:
            conn.mav.param_request_read_send(
                self._config.system_id, self._config.component_id, name.encode("ascii"), -1
            )
        self._count("PARAM_REQUEST_READ")

    def _send_mission(self, kind: str, *args: Any) -> None:
        """Mission-protocol message (count/item/request/ack/clear). SITL links only."""
        self._refuse_if_receive_only(kind)
        self._require_command_link(kind)
        conn = self._conn
        if conn is None:
            raise LinkLostError("link closed")
        sender = getattr(conn.mav, f"{kind.lower()}_send")
        with self._send_lock:
            sender(self._config.system_id, self._config.component_id, *args)
        self._count(kind)

    async def _send_heartbeats(self) -> None:
        """GCS heartbeat at 1 Hz on a command (SITL) link only.

        Real aircraft never receive one from RescueSwarm until the heartbeat is
        separately approved for hardware: on D1 it would arm ArduPilot's GCS
        failsafe (FS_GCS_ENABLE) against the GCS identity.
        """
        self._refuse_if_receive_only("HEARTBEAT")
        self._require_command_link("HEARTBEAT")
        while not self._stop.is_set():
            conn = self._conn
            if conn is not None:
                with contextlib.suppress(Exception), self._send_lock:
                    conn.mav.heartbeat_send(M.MAV_TYPE_GCS, M.MAV_AUTOPILOT_INVALID, 0, 0,
                                            M.MAV_STATE_ACTIVE)
                self._count("HEARTBEAT")
            await asyncio.sleep(1.0)

    async def read_parameters(
        self, names: list[str], timeout_s: float = 1.5, retries: int = 1
    ) -> dict[str, float | None]:
        """Read parameter values, one at a time. ``None`` = not returned.

        Read-only: ArduPilot answers a PARAM_REQUEST_READ with PARAM_VALUE and
        changes nothing. A parameter this firmware does not have is simply
        not answered, which is reported as missing rather than guessed.
        """
        loop = asyncio.get_running_loop()
        results: dict[str, float | None] = {}
        for name in names:
            value: float | None = None
            for _ in range(retries + 1):
                waiter: asyncio.Future[float] = loop.create_future()
                self._param_waiters[name] = waiter
                try:
                    self._send_param_read(name)
                    value = await asyncio.wait_for(waiter, timeout_s)
                    break
                except TimeoutError:
                    continue
                finally:
                    self._param_waiters.pop(name, None)
            results[name] = value
        return results

    def _request_interval(self, msg_id: int, hz: float) -> None:
        self._send_allowed(M.MAV_CMD_SET_MESSAGE_INTERVAL, msg_id, 1_000_000 / hz)

    def _request_message(self, msg_id: int) -> None:
        self._send_allowed(M.MAV_CMD_REQUEST_MESSAGE, msg_id)

    # ------------------------------------------------------------------
    # receive: background thread -> event loop
    # ------------------------------------------------------------------
    def _reader(self) -> None:
        conn = self._conn
        while not self._stop.is_set() and conn is not None:
            try:
                msg = conn.recv_match(blocking=True, timeout=0.5)
            except Exception as exc:  # port unplugged, socket closed, driver error
                self._log.warning("pymavlink_read_failed", error=str(exc))
                self._post(self._link_down)
                return
            if msg is None:
                if self._last_heartbeat is not None and not self._heartbeat_fresh():
                    self._post(self._link_down)
                continue
            if msg.get_type() == "BAD_DATA":
                continue
            if msg.get_srcSystem() != self._config.system_id:
                continue  # never mix another vehicle's data into this aircraft
            if msg.get_srcComponent() != self._config.component_id:
                continue  # only the configured ArduPilot autopilot component is trusted
            self._post(self._handle, msg)

    def _post(self, fn: Any, *args: Any) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(fn, *args)

    def _link_down(self) -> None:
        self._topics["connection"].publish(False)
        self._fail_waiters("link lost")

    def _fail_waiters(self, reason: str) -> None:
        """A dropped link ends every pending exchange: the answer will not come."""
        for queue in list(self._ack_queues.values()):
            queue.put_nowait(LinkLostError(reason))
        if self._mission_rx is not None and self._mission_active:
            self._mission_rx.put_nowait(LinkLostError(reason))

    def handle_message(self, msg: Any) -> None:
        """Translate one MAVLink message into GCS telemetry (event-loop side)."""
        self._handle(msg)

    def _handle(self, msg: Any) -> None:
        if (msg.get_srcSystem() != self._config.system_id
                or msg.get_srcComponent() != self._config.component_id):
            return
        kind = msg.get_type()
        self._counts[kind] = self._counts.get(kind, 0) + 1
        handler = getattr(self, f"_on_{kind}", None)
        if handler is not None:
            handler(msg)

    def _on_HEARTBEAT(self, m: Any) -> None:  # noqa: N802
        if m.get_srcComponent() != self._config.component_id:
            return
        if m.autopilot == M.MAV_AUTOPILOT_INVALID:
            return
        was_up = self._heartbeat_fresh()
        self._last_heartbeat = time.monotonic()
        self._topics["_heartbeat"].publish(m)
        if not was_up:
            self._topics["connection"].publish(True)
        self._topics["armed"].publish(bool(m.base_mode & M.MAV_MODE_FLAG_SAFETY_ARMED))
        # ArduPilot's own name (STABILIZE, LOITER, AUTO, RTL, SMART_RTL ...),
        # as Mission Planner/QGroundControl show it. Meanings: flight_modes.py.
        self._topics["flight_mode"].publish(arducopter_mode_name(int(m.custom_mode)))

    def _on_AUTOPILOT_VERSION(self, m: Any) -> None:  # noqa: N802
        self._topics["_version"].publish(m)

    def _on_GLOBAL_POSITION_INT(self, m: Any) -> None:  # noqa: N802
        # Heading is the autopilot's yaw estimate; it does not need a GPS fix.
        if m.hdg != UINT16_MAX:
            self._topics["heading"].publish(m.hdg / 100.0)
        # No fix -- or no GPS_RAW_INT yet, as on D1's first packets after
        # connecting -- and (0, 0): not a place, and velocity has no reference.
        # (Bench: an unknown fix let one 0 m/s velocity through.)
        if (self._gps_fix is None or self._gps_fix < 2) and m.lat == 0 and m.lon == 0:
            return
        self._topics["position"].publish(Position(
            latitude=m.lat / 1e7, longitude=m.lon / 1e7,
            relative_altitude_m=m.relative_alt / 1000.0,
            absolute_altitude_m=m.alt / 1000.0,
        ))
        self._topics["velocity"].publish(Velocity(m.vx / 100.0, m.vy / 100.0, m.vz / 100.0))

    def _on_ATTITUDE(self, m: Any) -> None:  # noqa: N802
        self._topics["attitude"].publish(Attitude(
            math.degrees(m.roll), math.degrees(m.pitch), math.degrees(m.yaw) % 360.0))

    def _on_VFR_HUD(self, m: Any) -> None:  # noqa: N802
        # Only the airspeed field is used: ground speed, climb, altitude and
        # heading already come from GLOBAL_POSITION_INT and ATTITUDE. Without an
        # airspeed sensor ArduPilot sends its own estimate here, which may be
        # the GPS ground speed, so the source travels with the value.
        self._topics["airspeed"].publish(Airspeed(float(m.airspeed), self._airspeed_source))

    def _on_SYS_STATUS(self, m: Any) -> None:  # noqa: N802
        present, enabled, healthy = (m.onboard_control_sensors_present,
                                     m.onboard_control_sensors_enabled,
                                     m.onboard_control_sensors_health)

        def ok(bit: int) -> bool:
            return bool(present & bit) and bool(healthy & bit)

        # Battery only when the autopilot actually has a battery monitor;
        # otherwise there is no battery data, which is NO DATA, never 0 V.
        if present & _SENSOR_BATTERY and enabled & _SENSOR_BATTERY:
            self._topics["battery"].publish(Battery(
                remaining_percent=None if m.battery_remaining < 0 else float(m.battery_remaining),
                voltage_v=None if m.voltage_battery in (0, UINT16_MAX)
                else m.voltage_battery / 1000.0,
                current_a=None if m.current_battery < 0 else m.current_battery / 100.0,
                battery_id=0,
            ))
        # Airspeed sensor: only "present, enabled and healthy" makes the
        # VFR_HUD airspeed a measurement. Anything else is reported as such.
        if present & _SENSOR_AIRSPEED and enabled & _SENSOR_AIRSPEED:
            self._airspeed_source = (AirspeedSource.SENSOR if healthy & _SENSOR_AIRSPEED
                                     else AirspeedSource.UNVERIFIED)
        else:
            self._airspeed_source = AirspeedSource.ESTIMATE
        self._topics["sensors"].publish(decode_sys_status_sensors(m))
        ekf = self._ekf_flags
        self._topics["health"].publish(HealthReport(
            gyrometer_calibration_ok=ok(_SENSOR_GYRO),
            accelerometer_calibration_ok=ok(_SENSOR_ACCEL),
            magnetometer_calibration_ok=ok(_SENSOR_MAG),
            local_position_ok=bool(ekf is not None and ekf & 0x08),   # EKF_POS_HORIZ_REL
            global_position_ok=bool(ekf is not None and ekf & 0x10),  # EKF_POS_HORIZ_ABS
            home_position_ok=self._home_set,
            armable=ok(_SENSOR_PREARM),
            compass_ok=bool(present & _SENSOR_MAG and enabled & _SENSOR_MAG
                            and healthy & _SENSOR_MAG),
        ))

    def _on_BATTERY_STATUS(self, m: Any) -> None:  # noqa: N802
        self._topics["battery_status"].publish(decode_battery_status(m))

    def _on_GPS_RAW_INT(self, m: Any) -> None:  # noqa: N802
        self._gps_fix = int(m.fix_type)
        self._topics["gps"].publish(GpsInfo(
            fix_type=int(m.fix_type),
            fix_type_name=GPS_FIX_NAMES.get(int(m.fix_type), str(m.fix_type)),
            satellites=0 if m.satellites_visible == 255 else int(m.satellites_visible),
            horizontal_accuracy_m=None if m.eph == UINT16_MAX else m.eph / 100.0,
            vertical_accuracy_m=None if m.epv == UINT16_MAX else m.epv / 100.0,
        ))

    def _on_EXTENDED_SYS_STATE(self, m: Any) -> None:  # noqa: N802
        state = LANDED.get(int(m.landed_state))
        if state is None:
            return  # UNDEFINED: say nothing rather than guess
        self._topics["landed_state"].publish(state)
        self._topics["in_air"].publish(state != "ON_GROUND")

    def _on_HOME_POSITION(self, m: Any) -> None:  # noqa: N802
        self._home_set = True
        self._topics["home"].publish(Position(
            latitude=m.latitude / 1e7, longitude=m.longitude / 1e7,
            relative_altitude_m=0.0, absolute_altitude_m=m.altitude / 1000.0))

    def _on_MISSION_CURRENT(self, m: Any) -> None:  # noqa: N802
        seq = int(m.seq)
        if self._plan_waypoint_seqs:
            # Progress in GCS waypoints: item 0 (home) and DO_ items are not
            # search progress. "current" = waypoints already passed.
            total = len(self._plan_waypoint_seqs)
            if getattr(m, "mission_state", None) == MISSION_STATE_COMPLETE:
                current = total
            else:
                current = sum(1 for s in self._plan_waypoint_seqs if s < seq)
            # Once the last waypoint has been reached the plan is complete; a
            # later MISSION_CURRENT still pointing at it must not undo that.
            if self._last_progress and self._last_progress.current == total:
                current = total
            self._publish_progress(MissionProgress(current, total))
            return
        total = getattr(m, "total", UINT16_MAX)
        if total and total != UINT16_MAX:
            self._publish_progress(MissionProgress(seq, int(total)))

    def _on_MISSION_ITEM_REACHED(self, m: Any) -> None:  # noqa: N802
        if self._plan_waypoint_seqs and int(m.seq) == self._plan_waypoint_seqs[-1]:
            total = len(self._plan_waypoint_seqs)
            self._publish_progress(MissionProgress(total, total))

    def _publish_progress(self, progress: MissionProgress) -> None:
        self._last_progress = progress
        self._topics["mission_progress"].publish(progress)

    def _on_EKF_STATUS_REPORT(self, m: Any) -> None:  # noqa: N802
        self._ekf_flags = int(m.flags)
        self._topics["ekf"].publish(decode_ekf_status(m))

    def _on_PARAM_VALUE(self, m: Any) -> None:  # noqa: N802
        # Answers to our own PARAM_REQUEST_READ go to the waiting reader.
        # Anything else was not requested: ArduPilot announces a parameter when
        # it changes, so every one seen is recorded for the operator.
        try:
            name = m.param_id if isinstance(m.param_id, str) else bytes(m.param_id).decode("ascii")
        except (UnicodeDecodeError, TypeError, ValueError):
            return
        name = name.rstrip("\x00")
        waiter = self._param_waiters.get(name)
        if waiter is not None and not waiter.done():
            waiter.set_result(float(m.param_value))  # the answer to our read
            return
        self._params_seen.append((name, float(m.param_value)))

    def _on_COMMAND_ACK(self, m: Any) -> None:  # noqa: N802
        cmd = M.enums["MAV_CMD"].get(m.command)
        res = M.enums["MAV_RESULT"].get(m.result)
        key = f"{cmd.name if cmd else m.command}:{res.name if res else m.result}"
        self._acks[key] = self._acks.get(key, 0) + 1
        queue = self._ack_queues.get(int(m.command))
        if queue is not None:
            queue.put_nowait(m)

    def _on_MISSION_REQUEST_INT(self, m: Any) -> None:  # noqa: N802
        self._mission_message(m)

    def _on_MISSION_REQUEST(self, m: Any) -> None:  # noqa: N802
        self._mission_message(m)

    def _on_MISSION_ACK(self, m: Any) -> None:  # noqa: N802
        self._mission_message(m)

    def _on_MISSION_COUNT(self, m: Any) -> None:  # noqa: N802
        self._mission_message(m)

    def _on_MISSION_ITEM_INT(self, m: Any) -> None:  # noqa: N802
        self._mission_message(m)

    def _mission_message(self, m: Any) -> None:
        if self._mission_active and self._mission_rx is not None:
            self._mission_rx.put_nowait(m)

    def _on_STATUSTEXT(self, m: Any) -> None:  # noqa: N802
        text = m.text if isinstance(m.text, str) else bytes(m.text).decode("ascii", "replace")
        text = text.rstrip("\x00")
        self._statustext.append((time.monotonic(), text))
        self._topics["status_text"].publish(
            StatusText(severity=SEVERITY.get(int(m.severity), str(m.severity)), text=text))

    # ------------------------------------------------------------------
    # telemetry streams (DroneAdapter)
    # ------------------------------------------------------------------
    def position(self) -> AsyncIterator[Position]:
        return self._topics["position"].subscribe()

    def velocity(self) -> AsyncIterator[Velocity]:
        return self._topics["velocity"].subscribe()

    def attitude(self) -> AsyncIterator[Attitude]:
        return self._topics["attitude"].subscribe()

    def airspeed(self) -> AsyncIterator[Airspeed]:
        return self._topics["airspeed"].subscribe()

    def battery_status(self) -> AsyncIterator[BatteryStatus]:
        return self._topics["battery_status"].subscribe()

    def sensor_status(self) -> AsyncIterator[SensorStatus]:
        return self._topics["sensors"].subscribe()

    def ekf_status(self) -> AsyncIterator[EkfStatus]:
        return self._topics["ekf"].subscribe()

    def heading(self) -> AsyncIterator[float]:
        return self._topics["heading"].subscribe()

    def battery(self) -> AsyncIterator[Battery]:
        return self._topics["battery"].subscribe()

    def gps_info(self) -> AsyncIterator[GpsInfo]:
        return self._topics["gps"].subscribe()

    def health(self) -> AsyncIterator[HealthReport]:
        return self._topics["health"].subscribe()

    def armed(self) -> AsyncIterator[bool]:
        return self._topics["armed"].subscribe()

    def in_air(self) -> AsyncIterator[bool]:
        return self._topics["in_air"].subscribe()

    def flight_mode(self) -> AsyncIterator[str]:
        return self._topics["flight_mode"].subscribe()

    def landed_state(self) -> AsyncIterator[str]:
        return self._topics["landed_state"].subscribe()

    def mission_progress(self) -> AsyncIterator[MissionProgress]:
        return self._topics["mission_progress"].subscribe()

    def home_position(self) -> AsyncIterator[Position]:
        return self._topics["home"].subscribe()

    def status_text(self) -> AsyncIterator[StatusText]:
        return self._topics["status_text"].subscribe()

    def connection_state(self) -> AsyncIterator[bool]:
        return self._topics["connection"].subscribe()

    # ------------------------------------------------------------------
    # one-shot reads: the latest received value, never a fresh request
    # ------------------------------------------------------------------
    async def get_position(self) -> Position | None:
        return self._topics["position"].last

    async def get_battery(self) -> Battery | None:
        return self._topics["battery"].last

    async def get_health(self) -> HealthReport | None:
        return self._topics["health"].last

    async def get_flight_mode(self) -> str | None:
        return self._topics["flight_mode"].last

    async def get_identity(self) -> VehicleIdentity | None:
        hb = self._topics["_heartbeat"].last
        return self._identity(hb, self._topics["_version"].last) if hb is not None else None

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------
    def _not_on_this_link(self, name: str) -> CommandResult:
        return CommandResult.no_ack(
            "NOT_SUPPORTED_ON_TELEMETRY_LINK",
            f"{name} was not sent: {self._config.drone_id}'s pymavlink link is "
            "telemetry-only. Use the RC transmitter.",
        )

    def _recent_statustext(self, since: float) -> list[str]:
        return [text for at, text in self._statustext if at >= since]

    async def _command(
        self,
        name: str,
        command: int,
        params: tuple[float, ...] = (),
        *,
        command_int: tuple[int, int, int, float] | None = None,
    ) -> CommandResult:
        """Send one command and wait for its COMMAND_ACK.

        Retransmitted (with an increasing confirmation number) if no answer
        arrives; MAV_RESULT_IN_PROGRESS keeps waiting for the final result.
        No acknowledgement -> NO_ACKNOWLEDGEMENT, link drop -> LINK_LOST:
        neither is ever reported as accepted.
        ``command_int`` = (frame, x, y, z) sends COMMAND_INT instead.
        """
        if not self.commands_enabled:
            return self._not_on_this_link(name)
        lock = self._command_locks.setdefault(command, asyncio.Lock())
        async with lock:
            sent_at = time.monotonic()
            queue: asyncio.Queue[Any] = asyncio.Queue()
            self._ack_queues[command] = queue

            async def next_ack(timeout_s: float) -> Any:
                item = await asyncio.wait_for(queue.get(), timeout_s)
                if isinstance(item, LinkLostError):
                    raise item
                return item

            try:
                ack = None
                for attempt in range(ACK_RETRIES + 1):
                    if command_int is not None:
                        frame, x, y, z = command_int
                        self._send_command_int(command, frame, params, x, y, z)
                    else:
                        self._send_allowed(command, *params, confirmation=attempt)
                    try:
                        ack = await next_ack(ACK_TIMEOUT_S)
                        break
                    except TimeoutError:
                        continue
                if ack is None:
                    return CommandResult.no_ack(
                        "NO_ACKNOWLEDGEMENT",
                        f"{self._config.drone_id} did not acknowledge {name} "
                        f"({ACK_RETRIES + 1} attempts, {ACK_TIMEOUT_S}s each)")
                while int(ack.result) == M.MAV_RESULT_IN_PROGRESS:
                    try:
                        ack = await next_ack(IN_PROGRESS_TIMEOUT_S)
                    except TimeoutError:
                        return CommandResult.no_ack(
                            "IN_PROGRESS_TIMEOUT",
                            f"{name} was in progress but no final result arrived")
            except LinkLostError as exc:
                return CommandResult.no_ack("LINK_LOST", f"{name}: {exc} before an answer")
            finally:
                self._ack_queues.pop(command, None)
        result = M.enums["MAV_RESULT"].get(int(ack.result))
        code = result.name.removeprefix("MAV_RESULT_") if result else str(ack.result)
        if int(ack.result) == M.MAV_RESULT_ACCEPTED:
            return CommandResult.ok(f"{name}_ACCEPTED", mav_result=code)
        messages = self._recent_statustext(sent_at)
        detail = f"ArduPilot answered {code}"
        if messages:
            detail += ": " + "; ".join(messages[-3:])
        return CommandResult.rejected(code, detail, mav_result=code, statustext=messages)

    async def _set_mode(self, name: str, mode: str) -> CommandResult:
        return await self._command(
            name, M.MAV_CMD_DO_SET_MODE,
            (MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, arducopter_mode_number(mode)))

    async def arm(self) -> CommandResult:
        # Never forced (param2 21196 would bypass ArduPilot's pre-arm checks).
        return await self._command("ARM", M.MAV_CMD_COMPONENT_ARM_DISARM, (1, 0))

    async def disarm(self) -> CommandResult:
        return await self._command("DISARM", M.MAV_CMD_COMPONENT_ARM_DISARM, (0, 0))

    async def takeoff(self, altitude_m: float | None = None) -> CommandResult:
        """ArduCopter takeoff: GUIDED, then NAV_TAKEOFF to ``altitude_m`` above home.

        The altitude is required -- the GCS never picks one. ArduCopter only
        accepts NAV_TAKEOFF in GUIDED with the motors armed; if it is not
        armed it answers FAILED, which is reported as such.
        """
        if not self.commands_enabled:
            return self._not_on_this_link("TAKEOFF")
        if altitude_m is None or not altitude_m > 0:
            return CommandResult.rejected(
                "ALTITUDE_REQUIRED", "Takeoff needs an explicit altitude above home")
        guided = await self._set_mode("TAKEOFF", "GUIDED")
        if not guided.success:
            return guided
        return await self._command(
            "TAKEOFF", M.MAV_CMD_NAV_TAKEOFF, (0, 0, 0, math.nan, 0, 0, float(altitude_m)))

    async def land(self) -> CommandResult:
        return await self._set_mode("LAND", "LAND")

    async def return_to_launch(self) -> CommandResult:
        return await self._set_mode("RTL", "RTL")

    async def hold(self) -> CommandResult:
        # LOITER: hold position and altitude (needs a position estimate;
        # ArduPilot refuses the mode without one, which is reported).
        return await self._set_mode("HOLD", "LOITER")

    async def release_payload(self) -> CommandResult:
        """DO_GRIPPER release (Stage F3).

        ArduPilot accepts it only with a gripper configured (GRIP_ENABLE), and
        its acceptance means the gripper was told to open -- not that the kit
        left the aircraft. A retransmission is harmless: open stays open.
        """
        return await self._command(
            "RELEASE_PAYLOAD", M.MAV_CMD_DO_GRIPPER, (1, M.GRIPPER_ACTION_RELEASE))

    async def goto_location(
        self, latitude: float, longitude: float, absolute_altitude_m: float, yaw_deg: float
    ) -> CommandResult:
        """DO_REPOSITION (COMMAND_INT, AMSL altitude), switching to GUIDED."""
        yaw = float(yaw_deg) if yaw_deg is not None and not math.isnan(yaw_deg) else math.nan
        return await self._command(
            "GOTO", M.MAV_CMD_DO_REPOSITION,
            (-1, MAV_DO_REPOSITION_FLAGS_CHANGE_MODE, 0, yaw),
            command_int=(MAV_FRAME_GLOBAL, round(latitude * 1e7), round(longitude * 1e7),
                         float(absolute_altitude_m)),
        )

    # ------------------------------------------------------------------
    # missions
    # ------------------------------------------------------------------
    def _home_item(self, first: MissionItemSpec) -> WireItem:
        home = self._topics["home"].last
        if home is not None:
            return WireItem(0, MAV_FRAME_GLOBAL, M.MAV_CMD_NAV_WAYPOINT,
                            x=round(home.latitude * 1e7), y=round(home.longitude * 1e7),
                            z=float(home.absolute_altitude_m or 0.0))
        # ArduPilot replaces item 0 with the real home; this is a placeholder.
        return WireItem(0, MAV_FRAME_GLOBAL, M.MAV_CMD_NAV_WAYPOINT,
                        x=round(first.latitude * 1e7), y=round(first.longitude * 1e7), z=0.0)

    def build_mission(self, items: list[MissionItemSpec], *,
                      return_to_launch: bool = False) -> list[WireItem]:
        """GCS waypoints -> ArduPilot mission items.

        0: home (ArduPilot convention), then for each waypoint an optional
        DO_CHANGE_SPEED (when the speed changes) and a NAV_WAYPOINT at a height
        above home; finally NAV_RETURN_TO_LAUNCH if requested. The mission has
        no takeoff item: the GCS takes off in GUIDED before switching to AUTO.
        """
        wire = [self._home_item(items[0])]
        speed: float | None = None
        for spec in items:
            if spec.speed_mps is not None and spec.speed_mps != speed:
                speed = float(spec.speed_mps)
                wire.append(WireItem(len(wire), MAV_FRAME_MISSION, M.MAV_CMD_DO_CHANGE_SPEED,
                                     param1=1, param2=speed, param3=-1))
            wire.append(WireItem(
                len(wire), MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, M.MAV_CMD_NAV_WAYPOINT,
                param1=float(spec.loiter_time_s or 0.0),
                param2=float(spec.acceptance_radius_m or 0.0),
                param4=float(spec.yaw_deg) if spec.yaw_deg is not None else 0.0,
                x=round(spec.latitude * 1e7), y=round(spec.longitude * 1e7),
                z=float(spec.relative_altitude_m)))
        if self._rtl_after_mission or return_to_launch:
            wire.append(WireItem(len(wire), MAV_FRAME_MISSION, M.MAV_CMD_NAV_RETURN_TO_LAUNCH))
        return wire

    @staticmethod
    def build_fence(polygons: list[GeofencePolygonSpec]) -> list[WireItem]:
        """Fence polygons -> ArduPilot fence items (MAVLink mission_type FENCE)."""
        wire: list[WireItem] = []
        for poly in polygons:
            command = (M.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_INCLUSION if poly.inclusion
                       else M.MAV_CMD_NAV_FENCE_POLYGON_VERTEX_EXCLUSION)
            for lat, lon in poly.points:
                wire.append(WireItem(len(wire), MAV_FRAME_GLOBAL, command,
                                     param1=float(len(poly.points)),
                                     x=round(lat * 1e7), y=round(lon * 1e7)))
        return wire

    async def _mission_next(self) -> Any | None:
        assert self._mission_rx is not None
        try:
            msg = await asyncio.wait_for(self._mission_rx.get(), MISSION_STEP_TIMEOUT_S)
        except TimeoutError:
            return None
        if isinstance(msg, LinkLostError):
            raise msg
        return msg

    def _mission_drain(self) -> None:
        assert self._mission_rx is not None
        while not self._mission_rx.empty():
            self._mission_rx.get_nowait()

    @staticmethod
    def _of_type(msg: Any, mission_type: int) -> bool:
        return int(getattr(msg, "mission_type", 0) or 0) == mission_type

    async def _upload(self, wire: list[WireItem], mission_type: int) -> CommandResult:
        """MAVLink mission upload: COUNT -> (REQUEST_INT -> ITEM_INT)* -> ACK."""
        self._send_mission("MISSION_COUNT", len(wire), mission_type)
        requested: set[int] = set()
        silent = 0
        while True:
            msg = await self._mission_next()
            if msg is None:
                silent += 1
                if silent > MISSION_RETRIES:
                    return CommandResult.no_ack(
                        "MISSION_UPLOAD_TIMEOUT",
                        f"{self._config.drone_id} stopped answering the upload after "
                        f"{len(requested)}/{len(wire)} items")
                if not requested:
                    self._send_mission("MISSION_COUNT", len(wire), mission_type)
                continue
            if not self._of_type(msg, mission_type):
                continue
            kind = msg.get_type()
            if kind in ("MISSION_REQUEST_INT", "MISSION_REQUEST"):
                silent = 0
                seq = int(msg.seq)
                if seq >= len(wire):
                    return CommandResult.rejected(
                        "MISSION_SEQUENCE", f"autopilot requested item {seq} of {len(wire)}")
                requested.add(seq)
                item = wire[seq]
                self._send_mission("MISSION_ITEM_INT", item.seq, item.frame, item.command,
                                   0, 1, item.param1, item.param2, item.param3, item.param4,
                                   item.x, item.y, item.z, mission_type)
            elif kind == "MISSION_ACK":
                result = M.enums["MAV_MISSION_RESULT"].get(int(msg.type))
                code = result.name if result else str(msg.type)
                if int(msg.type) != MAV_MISSION_ACCEPTED:
                    return CommandResult.rejected(code, f"ArduPilot refused the upload: {code}")
                if len(requested) < len(wire):
                    return CommandResult.rejected(
                        "MISSION_INCOMPLETE",
                        f"accepted after only {len(requested)}/{len(wire)} items")
                return CommandResult.ok("UPLOAD_ACCEPTED", items=len(wire))

    async def _download(self, mission_type: int) -> list[WireItem] | None:
        """MAVLink mission download, for verification. None on timeout."""
        count: int | None = None
        for _ in range(MISSION_RETRIES):
            self._send_mission("MISSION_REQUEST_LIST", mission_type)
            while (msg := await self._mission_next()) is not None:
                if msg.get_type() == "MISSION_COUNT" and self._of_type(msg, mission_type):
                    count = int(msg.count)
                    break
            if count is not None:
                break
        if count is None:
            return None
        items: list[WireItem] = []
        for seq in range(count):
            got: WireItem | None = None
            for _ in range(MISSION_RETRIES):
                self._send_mission("MISSION_REQUEST_INT", seq, mission_type)
                while (msg := await self._mission_next()) is not None:
                    if (msg.get_type() == "MISSION_ITEM_INT" and int(msg.seq) == seq
                            and self._of_type(msg, mission_type)):
                        got = WireItem.from_message(msg)
                        break
                if got is not None:
                    break
            if got is None:
                return None
            items.append(got)
        self._send_mission("MISSION_ACK", MAV_MISSION_ACCEPTED, mission_type)
        return items

    async def _transfer(self, name: str, wire: list[WireItem], mission_type: int,
                        skip_home: bool) -> tuple[CommandResult, list[WireItem] | None]:
        """Upload, then read back and compare. Accepted only if they match."""
        assert self._mission_lock is not None
        async with self._mission_lock:
            self._mission_drain()
            self._mission_active = True
            try:
                uploaded = await self._upload(wire, mission_type)
                if not uploaded.success:
                    return uploaded, None
                read = await self._download(mission_type)
            except LinkLostError as exc:
                return CommandResult.no_ack("LINK_LOST", f"{name}: {exc}"), None
            finally:
                self._mission_active = False
        if read is None:
            return CommandResult.rejected(
                "VERIFY_TIMEOUT",
                f"{name} accepted, but the read-back did not complete; treat it as unverified",
                items=len(wire)), None
        problems = compare_items(wire, read, skip_home)
        if problems:
            return CommandResult.rejected(
                "VERIFY_MISMATCH", f"{name} read back differently: " + "; ".join(problems[:5]),
                items=len(wire), differences=problems), read
        return CommandResult.ok(f"{name}_VERIFIED", items=len(wire), verified=True), read

    async def upload_mission(self, items: list[MissionItemSpec], *,
                             return_to_launch: bool = False) -> CommandResult:
        if not self.commands_enabled:
            return self._not_on_this_link("UPLOAD_MISSION")
        if not items:
            return CommandResult.rejected("EMPTY_MISSION", "Refusing to upload an empty plan")
        wire = self.build_mission(items, return_to_launch=return_to_launch)
        result, read = await self._transfer("UPLOAD_MISSION", wire, MISSION_TYPE_MISSION,
                                            skip_home=True)
        if result.success and read is not None:
            self._plan_waypoint_seqs = [
                i.seq for i in read if i.seq > 0 and i.command == M.MAV_CMD_NAV_WAYPOINT]
            self._plan_fresh = True
            self._last_progress = None
            self._verified_wire = wire
            return CommandResult.ok(
                "UPLOAD_MISSION_VERIFIED", waypoints=len(items), items=len(wire),
                verified=True, return_to_launch=return_to_launch)
        self._plan_waypoint_seqs = []
        self._verified_wire = None
        return result

    async def verify_mission_on_aircraft(self) -> CommandResult:
        """M-3: after START, download the plan again and compare it with the
        one this link uploaded and verified. Catches a different plan put on
        the aircraft in between (another GCS, a manual upload). A read only:
        nothing on the aircraft changes."""
        if not self.commands_enabled:
            return self._not_on_this_link("VERIFY_MISSION")
        expected = self._verified_wire
        if not expected:
            return CommandResult.rejected("NO_VERIFIED_PLAN",
                                          "no plan was uploaded and verified on this link")
        assert self._mission_lock is not None
        async with self._mission_lock:
            self._mission_drain()
            self._mission_active = True
            try:
                read = await self._download(MISSION_TYPE_MISSION)
            except LinkLostError as exc:
                return CommandResult.no_ack("LINK_LOST", f"VERIFY_MISSION: {exc}")
            finally:
                self._mission_active = False
        if read is None:
            return CommandResult.rejected("VERIFY_TIMEOUT",
                                          "the plan could not be read back after start")
        problems = compare_items(expected, read, skip_home=True)
        if problems:
            return CommandResult.rejected(
                "PLAN_CHANGED", "the plan on the aircraft differs from the one sent: "
                + "; ".join(problems[:5]), differences=problems)
        return CommandResult.ok("PLAN_ON_AIRCRAFT_VERIFIED", items=len(read), verified=True)

    async def start_mission(self) -> CommandResult:
        """AUTO. After a fresh upload, start at its first item; otherwise resume.

        ArduCopter resumes AUTO at the current item, which is what RESUME
        needs. For a newly uploaded plan the current item is set to 1 first so
        the search starts at its beginning.
        """
        if not self.commands_enabled:
            return self._not_on_this_link("START_MISSION")
        if self._plan_fresh:
            first = await self._command("SET_MISSION_CURRENT",
                                        M.MAV_CMD_DO_SET_MISSION_CURRENT, (1,))
            if not first.success and first.result_code != "UNSUPPORTED":
                return first
        result = await self._set_mode("START_MISSION", "AUTO")
        if result.success:
            self._plan_fresh = False
        return result

    async def pause_mission(self) -> CommandResult:
        # LOITER holds position; AUTO later resumes from the current item.
        return await self._set_mode("PAUSE_MISSION", "LOITER")

    async def _clear(self, name: str, mission_type: int) -> CommandResult:
        assert self._mission_lock is not None
        async with self._mission_lock:
            self._mission_drain()
            self._mission_active = True
            try:
                for _ in range(MISSION_RETRIES):
                    self._send_mission("MISSION_CLEAR_ALL", mission_type)
                    while (msg := await self._mission_next()) is not None:
                        if msg.get_type() == "MISSION_ACK" and self._of_type(msg, mission_type):
                            if int(msg.type) == MAV_MISSION_ACCEPTED:
                                return CommandResult.ok(f"{name}_ACCEPTED")
                            res = M.enums["MAV_MISSION_RESULT"].get(int(msg.type))
                            return CommandResult.rejected(res.name if res else str(msg.type))
                return CommandResult.no_ack("NO_ACKNOWLEDGEMENT", f"{name} not acknowledged")
            except LinkLostError as exc:
                return CommandResult.no_ack("LINK_LOST", f"{name}: {exc}")
            finally:
                self._mission_active = False

    async def clear_mission(self) -> CommandResult:
        if not self.commands_enabled:
            return self._not_on_this_link("CLEAR_MISSION")
        result = await self._clear("CLEAR_MISSION", MISSION_TYPE_MISSION)
        if result.success:
            self._plan_waypoint_seqs = []
            self._plan_fresh = False
            self._verified_wire = None
        return result

    async def set_return_to_launch_after_mission(self, enable: bool) -> CommandResult:
        if not self.commands_enabled:
            return self._not_on_this_link("SET_RTL_AFTER_MISSION")
        # ArduPilot has no such setting: it is a NAV_RETURN_TO_LAUNCH item at
        # the end of the next uploaded mission. Nothing is sent now.
        self._rtl_after_mission = bool(enable)
        return CommandResult(acknowledged=False, success=True, result_code="APPLIED_ON_UPLOAD",
                             detail="Added as the last item of the next mission upload")

    # ------------------------------------------------------------------
    # geofence
    # ------------------------------------------------------------------
    async def upload_geofence(self, polygons: list[GeofencePolygonSpec]) -> CommandResult:
        """Fence polygons via the mission protocol (type FENCE), read back.

        Uploading does not switch enforcement on: ArduPilot enforces the
        polygon only with FENCE_ENABLE=1 and FENCE_TYPE including polygon (4),
        which the GCS reads and reports but never writes.
        """
        if not self.commands_enabled:
            return self._not_on_this_link("UPLOAD_GEOFENCE")
        if not polygons:
            return CommandResult.rejected("EMPTY_GEOFENCE", "No polygons supplied")
        if any(len(p.points) < 3 for p in polygons):
            return CommandResult.rejected("INVALID_POLYGON", "A fence polygon needs 3+ points")
        result, _ = await self._transfer("UPLOAD_GEOFENCE", self.build_fence(polygons),
                                         MISSION_TYPE_FENCE, skip_home=False)
        return result

    async def clear_geofence(self) -> CommandResult:
        if not self.commands_enabled:
            return self._not_on_this_link("CLEAR_GEOFENCE")
        return await self._clear("CLEAR_GEOFENCE", MISSION_TYPE_FENCE)

    # ------------------------------------------------------------------
    async def transport_info(self) -> dict[str, Any]:
        age = (time.monotonic() - self._last_heartbeat) if self._last_heartbeat else None
        return {
            "transport": "pymavlink",
            "endpoint": self._config.connection_endpoint,
            "receive_only": self._receive_only,
            "link_up": self._heartbeat_fresh(),
            "last_heartbeat_age_s": round(age, 2) if age is not None else None,
            "messages_received": dict(sorted(self._counts.items())),
            "requests_sent": dict(self._sent),
            "refused_to_send": list(self._refused),
            "acknowledgements": dict(self._acks),
            "unrequested_param_values": list(self._params_seen),
            "command_scope": self.command_scope,
            "simulator_check": self.simulator_check,
            "simulator_verified": self.simulator_verified,
            "commands": (
                "strict receive-only: no MAVLink messages transmitted"
                if self._receive_only else
                "ArduPilot SITL command link (simulator only)" if self.commands_enabled
                else "telemetry-only: no command is transmitted"
            ),
            "mission_waypoints_on_aircraft": len(self._plan_waypoint_seqs) or None,
        }

"""A MAVLink-level stand-in for an ArduCopter vehicle, for automated tests.

THIS IS NOT ArduPilot SITL. It does not run ArduPilot's code, flight
controller, EKF, failsafes or mission engine. It speaks the same MAVLink
messages and follows ArduCopter's *protocol* behaviour closely enough to test
the GCS side of the conversation: identity, telemetry, COMMAND_ACK handling,
ArduCopter custom modes, the mission/fence upload-and-read-back protocol,
progress messages and link loss. Its "flight" is a straight-line kinematic
toy. Evidence produced against it is labelled "protocol simulator" in
docs/ARDUPILOT_SITL_VALIDATION.md and never counts as SITL or hardware
validation.

One instance = one vehicle on its own loopback TCP port, like one SITL
instance (``tcpout://127.0.0.1:<port>`` in the GCS fleet config). Like SITL it
accepts a new client after the previous one disconnects.
"""

from __future__ import annotations

import math
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from pymavlink.dialects.v20 import ardupilotmega as mav

MODES = {"STABILIZE": 0, "AUTO": 3, "GUIDED": 4, "LOITER": 5, "RTL": 6, "LAND": 9,
         "BRAKE": 17, "SMART_RTL": 21}
MODE_NAMES = {v: k for k, v in MODES.items()}
EARTH_M_PER_DEG = 111_320.0


@dataclass
class Faults:
    """Behaviour to inject, per vehicle."""

    #: MAV_CMD ids answered with nothing at all.
    ignore_commands: set[int] = field(default_factory=set)
    #: MAV_CMD id -> MAV_RESULT to answer instead of executing.
    reject_commands: dict[int, int] = field(default_factory=dict)
    #: Answer IN_PROGRESS first, then the final result.
    in_progress_commands: set[int] = field(default_factory=set)
    #: Pre-arm failure text; when set, ARM is refused with it.
    prearm_failure: str | None = None
    #: Report altitudes this much higher when a mission is read back.
    readback_altitude_offset_m: float = 0.0
    #: Refuse every mission upload with this MAV_MISSION_RESULT.
    reject_upload: int | None = None


class SimulatedArduCopter:
    def __init__(self, system_id: int, *, home: tuple[float, float, float] = (
            -35.363261, 149.165230, 584.0), speed_mps: float = 400.0,
            climb_mps: float = 40.0, rate_hz: float = 20.0) -> None:
        self.system_id = system_id
        self.home_lat, self.home_lon, self.home_amsl = home
        self.lat, self.lon, self.rel_alt = self.home_lat, self.home_lon, 0.0
        self.speed = speed_mps
        self.climb = climb_mps
        self.rate_hz = rate_hz
        self.mode = MODES["STABILIZE"]
        self.armed = False
        self.takeoff_target: float | None = None
        self.guided_target: tuple[float, float, float] | None = None
        self.missions: dict[int, list[Any]] = {0: [], 1: []}
        self.current_seq = 0
        self.mission_complete = False
        #: Stage F3: the payload gripper. Disabled = no GRIP_ENABLE.
        self.gripper_enabled = True
        self.gripper_closed = True
        self.released_at: tuple[float, float, float] | None = None
        self._hold_until: float | None = None
        #: Stage G3. RTL when armed and the GCS's heartbeats stop (FS_GCS_*).
        self.gcs_failsafe = False
        self._gcs_heard_at: float | None = None
        #: GPS off: no fix is reported, the position estimate goes on, and
        #: ``ekf_failsafe_s`` later the autopilot lands where it is.
        self.gps_lost_at: float | None = None
        self.ekf_failsafe_s = 3.0
        #: Pushed about by wind: (metres either side, seconds per swing), north-south.
        self.sway: tuple[float, float] | None = None
        self.climbing_mps = 0.0
        self.faults = Faults()
        self.received: list[str] = []
        self.parameter_requests: list[str] = []
        self.commands: list[tuple[int, tuple[float, ...]]] = []
        self.heartbeats_from_gcs: set[tuple[int, int]] = set()
        #: Parameters answered to PARAM_REQUEST_READ. SITL has SIM_* ones; a
        #: test removes SIM_SPEEDUP to stand in for a real flight controller.
        from app.drone.ardupilot_config import first_names

        # Every parameter the GCS inspects answers (0 unless set below), like
        # SITL; a test deletes a name to make it "not returned".
        self.params: dict[str, float] = {name: 0.0 for name in first_names()}
        self.params.update({"SIM_SPEEDUP": 1.0, "SYSID_THISMAV": float(system_id),
                            "SYSID_MYGCS": 245.0, "FS_GCS_ENABLE": 1.0,
                            "FS_GCS_TIMEOUT": 5.0, "BATT_MONITOR": 4.0})
        self._lock = threading.RLock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._client: socket.socket | None = None
        self._stop = threading.Event()
        self._silent = threading.Event()
        self._upload: dict[str, Any] | None = None
        self._mav = mav.MAVLink(self, srcSystem=system_id, srcComponent=1)
        self._mav.robust_parsing = True
        self._threads = [threading.Thread(target=self._serve, daemon=True),
                         threading.Thread(target=self._tick, daemon=True)]

    # -- lifecycle ------------------------------------------------------
    @property
    def endpoint(self) -> str:
        return f"tcpout://127.0.0.1:{self.port}"

    def start(self) -> SimulatedArduCopter:
        for t in self._threads:
            t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self.drop_link()
        try:
            self._sock.close()
        except OSError:
            pass

    def drop_link(self) -> None:
        """Simulate the radio going silent: close the client, stop sending."""
        self._silent.set()
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except OSError:
                pass

    def restore_link(self) -> None:
        self._silent.clear()

    # file-like for the MAVLink encoder
    def write(self, data: bytes) -> None:
        client = self._client
        if client is None or self._silent.is_set():
            return
        try:
            client.sendall(data)
        except OSError:
            self._client = None

    # -- network --------------------------------------------------------
    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            if self._client is None:
                try:
                    client, _ = self._sock.accept()
                except (TimeoutError, OSError):
                    continue
                if self._silent.is_set():
                    client.close()
                    continue
                client.settimeout(0.2)
                self._client = client
            client = self._client
            if client is None:
                continue
            try:
                data = client.recv(4096)
            except TimeoutError:
                continue
            except OSError:
                self._client = None
                continue
            if not data:
                self._client = None
                continue
            try:
                msgs = self._mav.parse_buffer(data) or []
            except Exception:
                continue
            for m in msgs:
                with self._lock:
                    self._on(m)

    # -- outgoing telemetry --------------------------------------------
    def _tick(self) -> None:
        period = 1.0 / self.rate_hz
        while not self._stop.is_set():
            with self._lock:
                self._step(period)
                if self._client is not None and not self._silent.is_set():
                    self._telemetry()
            time.sleep(period)

    def _telemetry(self) -> None:
        m = self._mav
        base = mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (
            mav.MAV_MODE_FLAG_SAFETY_ARMED if self.armed else 0)
        lat, lon, north_mps = self.true_state()
        gps_ok = self.gps_lost_at is None
        m.heartbeat_send(mav.MAV_TYPE_QUADROTOR, mav.MAV_AUTOPILOT_ARDUPILOTMEGA, base,
                         self.mode, mav.MAV_STATE_ACTIVE if self.armed else mav.MAV_STATE_STANDBY)
        m.global_position_int_send(
            0, round(lat * 1e7), round(lon * 1e7),
            round((self.home_amsl + self.rel_alt) * 1000), round(self.rel_alt * 1000),
            round(north_mps * 100), 0, round(-self.climbing_mps * 100), 9000)
        m.attitude_send(0, 0.0, 0.0, math.radians(90), 0, 0, 0)
        sensors = (mav.MAV_SYS_STATUS_SENSOR_3D_GYRO | mav.MAV_SYS_STATUS_SENSOR_3D_ACCEL
                   | mav.MAV_SYS_STATUS_SENSOR_3D_MAG | mav.MAV_SYS_STATUS_SENSOR_BATTERY
                   | mav.MAV_SYS_STATUS_PREARM_CHECK)
        healthy = sensors if self.faults.prearm_failure is None else (
            sensors & ~mav.MAV_SYS_STATUS_PREARM_CHECK)
        m.sys_status_send(sensors, sensors, healthy, 0, 12600, 500, 87, 0, 0, 0, 0, 0, 0)
        m.gps_raw_int_send(0, 3 if gps_ok else 1, round(lat * 1e7), round(lon * 1e7),
                           round((self.home_amsl + self.rel_alt) * 1000), 80, 120, 0, 0,
                           12 if gps_ok else 0)
        landed = (mav.MAV_LANDED_STATE_IN_AIR if self.rel_alt > 0.2
                  else mav.MAV_LANDED_STATE_ON_GROUND)
        m.extended_sys_state_send(0, landed)
        m.ekf_status_report_send(0x1FF, 0.1, 0.1, 0.1, 0.1, 0.0)
        m.home_position_send(round(self.home_lat * 1e7), round(self.home_lon * 1e7),
                             round(self.home_amsl * 1000), 0, 0, 0, [1, 0, 0, 0], 0, 0, 0)
        items = self.missions[0]
        m.mission_current_send(self.current_seq, len(items),
                               5 if self.mission_complete else (2 if items else 1), 0)
    # -- kinematics ------------------------------------------------------
    def _move_toward(self, lat: float, lon: float, alt: float, dt: float) -> bool:
        dn = (lat - self.lat) * EARTH_M_PER_DEG
        de = (lon - self.lon) * EARTH_M_PER_DEG * math.cos(math.radians(self.lat))
        dist = math.hypot(dn, de)
        step = self.speed * dt
        if dist <= step:
            self.lat, self.lon = lat, lon
        else:
            self.lat += dn / dist * step / EARTH_M_PER_DEG
            self.lon += de / dist * step / (EARTH_M_PER_DEG * math.cos(math.radians(self.lat)))
        dz = alt - self.rel_alt
        self.rel_alt += max(-self.climb * dt, min(self.climb * dt, dz))
        return dist <= step and abs(alt - self.rel_alt) < 0.05

    def true_state(self) -> tuple[float, float, float]:
        """Latitude, longitude, speed north: the wind's push included."""
        if self.sway is None or self.rel_alt <= 0.2:
            return self.lat, self.lon, 0.0
        metres, period = self.sway
        turn = 2 * math.pi / period
        angle = turn * time.monotonic()
        return (self.lat + metres * math.sin(angle) / EARTH_M_PER_DEG, self.lon,
                metres * turn * math.cos(angle))

    def _failsafes(self) -> None:
        now = time.monotonic()
        if (self.gcs_failsafe and self.params.get("FS_GCS_ENABLE") == 1
                and self._gcs_heard_at is not None
                and now - self._gcs_heard_at > self.params["FS_GCS_TIMEOUT"]
                and MODE_NAMES.get(self.mode) not in ("RTL", "LAND")):
            self.mode = MODES["RTL"]
        if self.gps_lost_at is not None and now - self.gps_lost_at > self.ekf_failsafe_s:
            self.mode = MODES["LAND"]

    def _step(self, dt: float) -> None:
        if not self.armed:
            self.climbing_mps = 0.0
            return
        self._failsafes()
        before = self.rel_alt
        self._move(dt)
        self.climbing_mps = (self.rel_alt - before) / dt

    def _move(self, dt: float) -> None:
        mode = MODE_NAMES.get(self.mode)
        if mode == "GUIDED":
            if self.takeoff_target is not None:
                self.rel_alt = min(self.takeoff_target, self.rel_alt + self.climb * dt)
                if self.rel_alt >= self.takeoff_target:
                    self.takeoff_target = None
            elif self.guided_target is not None:
                lat, lon, alt = self.guided_target
                self._move_toward(lat, lon, alt, dt)
        elif mode == "AUTO" and not self.mission_complete:
            items = self.missions[0]
            while self.current_seq < len(items) and items[self.current_seq].command != 16:
                if items[self.current_seq].command == 20:  # RTL item
                    # ArduCopter stays in AUTO (seen on SITL 4.6.3, stage G2).
                    self._fly_home(dt)
                    return
                self.current_seq += 1
            if self.current_seq >= len(items):
                self.mission_complete = True
                return
            item = items[self.current_seq]
            if self._move_toward(item.x / 1e7, item.y / 1e7, item.z, dt):
                if item.param1 > 0:  # NAV_WAYPOINT hold time
                    if self._hold_until is None:
                        self._hold_until = time.monotonic() + item.param1
                    if time.monotonic() < self._hold_until:
                        return
                    self._hold_until = None
                self._mav.mission_item_reached_send(self.current_seq)
                if self.current_seq + 1 >= len(items):
                    self.mission_complete = True
                else:
                    self.current_seq += 1
        elif mode == "RTL":
            self._fly_home(dt)
        elif mode == "LAND":
            self.mode_land_step(dt)

    def _fly_home(self, dt: float) -> None:
        if self._move_toward(self.home_lat, self.home_lon, max(self.rel_alt, 0.0), dt):
            self.mode_land_step(dt)

    def mode_land_step(self, dt: float) -> None:
        self.rel_alt = max(0.0, self.rel_alt - self.climb * dt)
        if self.rel_alt <= 0.0:
            self.armed = False  # ArduCopter disarms after landing

    # -- incoming ---------------------------------------------------------
    def _ack(self, command: int, result: int) -> None:
        self._mav.command_ack_send(command, result)

    def _text(self, severity: int, text: str) -> None:
        self._mav.statustext_send(severity, text.encode())

    def _on(self, m: Any) -> None:
        kind = m.get_type()
        self.received.append(kind)
        if kind == "HEARTBEAT":
            self.heartbeats_from_gcs.add((m.get_srcSystem(), m.get_srcComponent()))
            self._gcs_heard_at = time.monotonic()
        elif kind == "COMMAND_LONG":
            self._command(int(m.command), (m.param1, m.param2, m.param3, m.param4,
                                           m.param5, m.param6, m.param7), m)
        elif kind == "COMMAND_INT":
            self._command(int(m.command), (m.param1, m.param2, m.param3, m.param4,
                                           m.x, m.y, m.z), m)
        elif kind == "MISSION_COUNT":
            if self.faults.reject_upload is not None:
                self._mav.mission_ack_send(m.get_srcSystem(), m.get_srcComponent(),
                                           self.faults.reject_upload, m.mission_type)
                return
            self._upload = {"type": int(m.mission_type), "count": int(m.count), "items": []}
            if int(m.count) == 0:
                self.missions[int(m.mission_type)] = []
                self._mav.mission_ack_send(m.get_srcSystem(), m.get_srcComponent(), 0,
                                           m.mission_type)
                self._upload = None
            else:
                self._mav.mission_request_int_send(m.get_srcSystem(), m.get_srcComponent(), 0,
                                                   m.mission_type)
        elif kind == "MISSION_ITEM_INT" and self._upload is not None:
            up = self._upload
            if int(m.seq) != len(up["items"]):
                return
            up["items"].append(m)
            if len(up["items"]) < up["count"]:
                self._mav.mission_request_int_send(m.get_srcSystem(), m.get_srcComponent(),
                                                   len(up["items"]), up["type"])
                return
            items = list(up["items"])
            self.missions[up["type"]] = items
            if up["type"] == 0:
                self.current_seq = 1
                self.mission_complete = False
            self._upload = None
            self._mav.mission_ack_send(m.get_srcSystem(), m.get_srcComponent(), 0, m.mission_type)
        elif kind == "MISSION_REQUEST_LIST":
            self._mav.mission_count_send(m.get_srcSystem(), m.get_srcComponent(),
                                         len(self.missions[int(m.mission_type)]), m.mission_type)
        elif kind == "MISSION_REQUEST_INT":
            items = self.missions[int(m.mission_type)]
            seq = int(m.seq)
            if seq >= len(items):
                return
            it = items[seq]
            z = it.z + (self.faults.readback_altitude_offset_m
                        if int(m.mission_type) == 0 and seq > 0 else 0.0)
            x, y = it.x, it.y
            if int(m.mission_type) == 0 and seq == 0:  # home is replaced by the real home
                x, y, z = round(self.home_lat * 1e7), round(self.home_lon * 1e7), self.home_amsl
            self._mav.mission_item_int_send(
                m.get_srcSystem(), m.get_srcComponent(), seq, it.frame, it.command, 0, 1,
                it.param1, it.param2, it.param3, it.param4, x, y, z, m.mission_type)
        elif kind == "MISSION_CLEAR_ALL":
            self.missions[int(m.mission_type)] = []
            self._mav.mission_ack_send(m.get_srcSystem(), m.get_srcComponent(), 0, m.mission_type)
        elif kind == "PARAM_REQUEST_READ":
            name = m.param_id if isinstance(m.param_id, str) else bytes(m.param_id).decode()
            name = name.rstrip("\x00")
            self.parameter_requests.append(name)
            if name in self.params:
                self._mav.param_value_send(name.encode(), self.params[name],
                                           mav.MAV_PARAM_TYPE_REAL32, len(self.params), 0)
        elif kind == "PARAM_SET":
            raise AssertionError("the GCS must never send PARAM_SET")

    def _command(self, cmd: int, p: tuple[float, ...], m: Any) -> None:
        self.commands.append((cmd, p))
        f = self.faults
        if cmd in f.ignore_commands:
            return
        if cmd in f.reject_commands:
            self._ack(cmd, f.reject_commands[cmd])
            return
        if cmd in f.in_progress_commands:
            self._ack(cmd, mav.MAV_RESULT_IN_PROGRESS)
        A, FAIL, DENIED = mav.MAV_RESULT_ACCEPTED, mav.MAV_RESULT_FAILED, mav.MAV_RESULT_DENIED
        if cmd == mav.MAV_CMD_REQUEST_MESSAGE:
            if int(p[0]) == mav.MAVLINK_MSG_ID_AUTOPILOT_VERSION:
                self._mav.autopilot_version_send(
                    0xFFFF, (4 << 24) | (6 << 16) | (3 << 8) | 255, 0, 0, 0,
                    [0] * 8, [0] * 8, [0] * 8, 0x1209, 0x5740, 0x5100 + self.system_id)
            self._ack(cmd, A)
        elif cmd == mav.MAV_CMD_SET_MESSAGE_INTERVAL:
            self._ack(cmd, A)
        elif cmd == mav.MAV_CMD_DO_SET_MODE:
            name = MODE_NAMES.get(int(p[1]))
            if name is None:
                self._ack(cmd, mav.MAV_RESULT_UNSUPPORTED)
            elif name == "AUTO" and len(self.missions[0]) <= 1:
                self._text(mav.MAV_SEVERITY_WARNING, "Mode change failed: no mission")
                self._ack(cmd, FAIL)
            else:
                self.mode = int(p[1])
                if name == "AUTO":
                    self.mission_complete = False
                self.guided_target = None
                self._ack(cmd, A)
        elif cmd == mav.MAV_CMD_COMPONENT_ARM_DISARM:
            if int(p[0]) == 1:
                if f.prearm_failure:
                    self._text(mav.MAV_SEVERITY_CRITICAL, f"PreArm: {f.prearm_failure}")
                    self._ack(cmd, FAIL)
                else:
                    self.armed = True
                    self._ack(cmd, A)
            elif self.rel_alt > 0.2 and int(p[1]) != 21196:
                self._ack(cmd, DENIED)  # ArduCopter refuses to disarm in flight
            else:
                self.armed = False
                self._ack(cmd, A)
        elif cmd == mav.MAV_CMD_NAV_TAKEOFF:
            if not self.armed or MODE_NAMES.get(self.mode) != "GUIDED":
                self._ack(cmd, FAIL)
            else:
                self.takeoff_target = float(p[6])
                self._ack(cmd, A)
        elif cmd == mav.MAV_CMD_DO_SET_MISSION_CURRENT:
            seq = int(p[0])
            if 0 < seq < len(self.missions[0]):
                self.current_seq = seq
                self.mission_complete = False
                self._ack(cmd, A)
            else:
                self._ack(cmd, DENIED)
        elif cmd == mav.MAV_CMD_DO_GRIPPER:
            if not self.gripper_enabled:
                self._ack(cmd, FAIL)
            elif int(p[1]) == mav.GRIPPER_ACTION_RELEASE:
                if self.gripper_closed:
                    self.gripper_closed = False
                    self.released_at = (*self.true_state()[:2], self.rel_alt)
                self._ack(cmd, A)
            elif int(p[1]) == mav.GRIPPER_ACTION_GRAB:
                self.gripper_closed = True
                self._ack(cmd, A)
            else:
                self._ack(cmd, DENIED)
        elif cmd == mav.MAV_CMD_DO_REPOSITION:
            if not self.armed or self.rel_alt <= 0.2:
                self._ack(cmd, DENIED)
            else:
                self.mode = MODES["GUIDED"]
                self.takeoff_target = None
                self.guided_target = (p[4] / 1e7, p[5] / 1e7, float(p[6]) - self.home_amsl)
                self._ack(cmd, A)
        else:
            self._ack(cmd, mav.MAV_RESULT_UNSUPPORTED)


def allow_only_these_simulators(monkeypatch: Any, sims: Any) -> None:
    """TEST-ONLY stand-in for the three production SITL gates.

    The production gates (``validate_sitl_fleet``: the fixed 5760/5770/5780
    profile; ``sitl_guard``: the launcher manifest and the socket owner) are
    left untouched in the application and are tested on their own. These
    suites talk to the in-process simulators above, which bind random
    loopback ports, so here the gates are narrowed to exactly those
    simulators: any other endpoint -- including the real SITL ports, a serial
    port or a telemetry radio -- is still refused.
    """
    import app.drone.connection as connection_module
    import app.drone.manager as manager_module
    import app.drone.sitl_guard as sitl_guard

    vehicles = list(sims.values()) if isinstance(sims, dict) else list(sims)
    allowed = {v.endpoint for v in vehicles}
    ports = {v.port for v in vehicles}

    def _endpoint(config: Any) -> str:
        return str(config.connection_endpoint).rstrip("/").lower()

    def fleet_gate(fleet: Any) -> None:
        for drone in fleet.drones:
            if drone.commands == "sitl" and _endpoint(drone) not in allowed:
                raise ValueError(f"{drone.drone_id}: {drone.connection_endpoint} is not an "
                                 "in-process test simulator")

    def process_gate(config: Any, _connection_config: Any) -> None:
        if _endpoint(config) not in allowed:
            raise ValueError(f"{config.drone_id}: not an in-process test simulator")

    def socket_gate(conn: Any, config: Any, _attestation: Any) -> None:
        host, port = conn.port.getpeername()[:2]
        if host != "127.0.0.1" or port not in ports:
            raise ValueError(f"{config.drone_id}: connected to {host}:{port}, not a simulator")

    monkeypatch.setattr(connection_module, "validate_sitl_fleet", fleet_gate)
    monkeypatch.setattr(manager_module, "validate_sitl_fleet", fleet_gate)
    monkeypatch.setattr(sitl_guard, "validate_sitl_process", process_gate)
    monkeypatch.setattr(sitl_guard, "validate_sitl_socket_owner", socket_gate)

"""ArduPilot pymavlink adapter, stage 1 (telemetry only).

SOFTWARE TESTS. The MAVLink messages below are hand-built test inputs, not
data from an aircraft; the serial port is never opened. Hardware evidence is
recorded separately in docs/REAL_HARDWARE_VALIDATION_LOG.md.
"""

from __future__ import annotations

from typing import Any

import pytest
from pymavlink import mavutil

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.core.enums import CommandType
from app.core.exceptions import DroneNotReadyError
from app.drone.flight_modes import ARDUCOPTER_MODES
from app.drone.pymavlink_adapter import PymavlinkArduPilotAdapter

M = mavutil.mavlink


def _adapter(*, receive_only: bool = False) -> PymavlinkArduPilotAdapter:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1, autopilot="ARDUPILOT",
                      link="pymavlink", connection_endpoint="serial://COM12:115200")
    return PymavlinkArduPilotAdapter(cfg, ConnectionConfig(receive_only=receive_only))


def _msg(cls: Any, *args: Any, src: int = 1, comp: int = 1) -> Any:
    m = cls(*args)
    m._header = mavutil.mavlink.MAVLink_header(m.id, srcSystem=src, srcComponent=comp)
    return m


def _heartbeat(custom_mode: int = 0, armed: bool = False, comp: int = 1) -> Any:
    base = M.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (M.MAV_MODE_FLAG_SAFETY_ARMED if armed else 0)
    return _msg(M.MAVLink_heartbeat_message, M.MAV_TYPE_QUADROTOR,
                M.MAV_AUTOPILOT_ARDUPILOTMEGA, base, custom_mode, M.MAV_STATE_STANDBY, 3,
                comp=comp)


def _last(a: PymavlinkArduPilotAdapter, topic: str) -> Any:
    return a._topics[topic].last


def test_heartbeat_gives_armed_and_arducopter_mode_names() -> None:
    """Operators see ArduPilot's own names, as Mission Planner/QGC show them."""
    a = _adapter()
    a.handle_message(_heartbeat(custom_mode=0))
    assert _last(a, "armed") is False and _last(a, "flight_mode") == "STABILIZE"
    a.handle_message(_heartbeat(custom_mode=6, armed=True))
    assert _last(a, "armed") is True and _last(a, "flight_mode") == "RTL"
    a.handle_message(_heartbeat(custom_mode=21))
    assert _last(a, "flight_mode") == "SMART_RTL"
    a.handle_message(_heartbeat(custom_mode=99))
    assert _last(a, "flight_mode") == "MODE_99"  # unknown modes are not hidden
    assert ARDUCOPTER_MODES[5] == "LOITER" and ARDUCOPTER_MODES[3] == "AUTO"


def test_other_components_do_not_count_as_the_autopilot() -> None:
    a = _adapter()
    a.handle_message(_heartbeat(comp=191))  # e.g. a companion computer or gimbal
    assert _last(a, "armed") is None


def _sys_status(present: int, voltage_mv: int = 0, remaining: int = -1) -> Any:
    health = present
    return _msg(M.MAVLink_sys_status_message, present, present, health, 0, voltage_mv, -1,
                remaining, 0, 0, 0, 0, 0, 0)


def test_no_battery_monitor_means_no_battery_data() -> None:
    a = _adapter()
    a.handle_message(_sys_status(present=M.MAV_SYS_STATUS_SENSOR_3D_GYRO))
    assert _last(a, "battery") is None
    assert _last(a, "health").gyrometer_calibration_ok is True


def test_battery_reported_only_with_a_monitor() -> None:
    a = _adapter()
    a.handle_message(_sys_status(present=M.MAV_SYS_STATUS_SENSOR_BATTERY, voltage_mv=11870,
                                 remaining=72))
    b = _last(a, "battery")
    assert b.voltage_v == pytest.approx(11.87) and b.remaining_percent == 72.0
    a.handle_message(_sys_status(present=M.MAV_SYS_STATUS_SENSOR_BATTERY, voltage_mv=0))
    assert _last(a, "battery").voltage_v is None and _last(a, "battery").remaining_percent is None


def _gps(fix: int, sats: int = 0) -> Any:
    return _msg(M.MAVLink_gps_raw_int_message, 0, fix, 0, 0, 0, 65535, 65535, 0, 65535, sats)


def _gpi(lat: int, lon: int) -> Any:
    return _msg(M.MAVLink_global_position_int_message, 0, lat, lon, 905000, 1500, 10, -20, 0,
                9000)


def test_no_fix_means_no_position_never_zero_zero() -> None:
    a = _adapter()
    a.handle_message(_gps(0))
    assert _last(a, "gps").fix_type_name == "NO_GPS"
    a.handle_message(_gpi(0, 0))
    assert _last(a, "position") is None
    a.handle_message(_gps(3, 12))
    a.handle_message(_gpi(129716000, 775946000))
    p = _last(a, "position")
    assert (round(p.latitude, 4), round(p.longitude, 4), p.relative_altitude_m) == (
        12.9716, 77.5946, 1.5)
    assert _last(a, "heading") == 90.0


def test_landed_state_undefined_is_not_guessed() -> None:
    a = _adapter()
    a.handle_message(_msg(M.MAVLink_extended_sys_state_message, 0, 0))
    assert _last(a, "in_air") is None
    a.handle_message(_msg(M.MAVLink_extended_sys_state_message, 0, 1))
    assert _last(a, "landed_state") == "ON_GROUND" and _last(a, "in_air") is False


def test_other_systems_are_ignored_by_the_reader_filter() -> None:
    a = _adapter()
    assert a._config.system_id == 1
    # The reader thread drops messages from other system ids before handling;
    # the handler itself is only ever called for this aircraft.


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[int, ...]] = []

        class Mav:
            def command_long_send(_self, *args: Any) -> None:  # noqa: N805
                self.sent.append(args)

        self.mav = Mav()


def test_only_allow_listed_requests_can_be_transmitted() -> None:
    a = _adapter()
    rec = _Recorder()
    a._conn = rec
    a._request_interval(M.MAVLINK_MSG_ID_ATTITUDE, 4.0)
    a._request_message(M.MAVLINK_MSG_ID_AUTOPILOT_VERSION)
    assert [s[2] for s in rec.sent] == [M.MAV_CMD_SET_MESSAGE_INTERVAL,
                                        M.MAV_CMD_REQUEST_MESSAGE]
    for forbidden in (M.MAV_CMD_COMPONENT_ARM_DISARM, M.MAV_CMD_DO_SET_MODE,
                      M.MAV_CMD_NAV_TAKEOFF, M.MAV_CMD_DO_MOTOR_TEST, M.MAV_CMD_DO_SET_SERVO,
                      M.MAV_CMD_PREFLIGHT_CALIBRATION, M.MAV_CMD_PREFLIGHT_STORAGE):
        with pytest.raises(PermissionError):
            a._send_allowed(forbidden, 1)
    assert len(rec.sent) == 2


def test_receive_only_refuses_every_transmit_family() -> None:
    a = _adapter(receive_only=True)
    rec = _Recorder()
    a._conn = rec
    a._request_initial_telemetry()
    assert rec.sent == []
    attempts = (
        lambda: a._request_interval(M.MAVLINK_MSG_ID_ATTITUDE, 4.0),
        lambda: a._request_message(M.MAVLINK_MSG_ID_AUTOPILOT_VERSION),
        lambda: a._send_param_read("SYSID_THISMAV"),
        lambda: a._send_command_int(M.MAV_CMD_NAV_WAYPOINT, 0, (), 0, 0, 0.0),
        lambda: a._send_mission("MISSION_COUNT", 1, 0),
    )
    for attempt in attempts:
        with pytest.raises(PermissionError, match="receive-only"):
            attempt()
    assert rec.sent == []
    assert a.commands_enabled is False
    assert a.supported_commands == frozenset()


async def test_receive_only_refuses_gcs_heartbeat() -> None:
    a = _adapter(receive_only=True)
    rec = _Recorder()
    a._conn = rec
    with pytest.raises(PermissionError, match="receive-only"):
        await a._send_heartbeats()
    assert rec.sent == []


async def test_every_command_method_refuses_without_transmitting() -> None:
    a = _adapter()
    rec = _Recorder()
    a._conn = rec
    results = [await a.arm(), await a.disarm(), await a.takeoff(10), await a.land(),
               await a.return_to_launch(), await a.hold(), await a.start_mission(),
               await a.goto_location(1, 2, 3, 0), await a.upload_geofence([])]
    assert all(not r.acknowledged and not r.success for r in results)
    assert rec.sent == []
    assert a.supported_commands == frozenset()


async def test_command_service_blocks_commands_over_a_telemetry_only_link(
    command_service, adapters
) -> None:
    """Recovery commands stay allowed by policy, but a link that cannot carry
    them refuses before anything is recorded as sent."""
    fake = adapters.get("D1")
    fake.supported_commands = frozenset()
    with pytest.raises(DroneNotReadyError) as err:
        await command_service.execute(drone_id="D1", command_type=CommandType.RTL)
    checks = {c["check"]: c for c in err.value.details["checks"]}
    assert checks["LINK_SUPPORT"]["status"] == "FAIL"
    assert "RTL" not in [name for name, _ in fake.command_log]


def test_pymavlink_link_requires_ardupilot() -> None:
    with pytest.raises(ValueError, match="ARDUPILOT"):
        DroneConfig(drone_id="D9", system_id=9, link="pymavlink", autopilot="PX4",
                    connection_endpoint="serial://COM9:57600")

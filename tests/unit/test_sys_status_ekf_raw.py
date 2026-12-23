"""Raw SYS_STATUS sensor masks and EKF_STATUS_REPORT flags, exposed for diagnostics.

Built from real pymavlink messages. The masks and flags must reach the API
exactly as sent; nothing is turned into a calibration result, a distance or a
pass. The existing ``health`` stream the safety checks read is unchanged.
"""

from __future__ import annotations

import math

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone import telemetry_validation as tv
from app.drone.pymavlink_adapter import (
    M,
    PymavlinkArduPilotAdapter,
    decode_ekf_status,
    decode_sys_status_sensors,
)
from app.drone.state import DroneState
from app.drone.types import EkfStatus

GYRO, ACCEL, MAG, BARO, GPS = 1, 2, 4, 8, 32
PREARM = 0x10000000


def _sys(present: int, enabled: int, health: int):
    # load, voltage, current, remaining, drop, errors x5
    return M.MAVLink_sys_status_message(present, enabled, health, 0, 15600, 900, 70,
                                        0, 0, 0, 0, 0, 0)


def _ekf(flags: int, *variances: float):
    v = list(variances) + [0.0] * (5 - len(variances))
    return M.MAVLink_ekf_status_report_message(flags, *v[:5])


def _adapter() -> PymavlinkArduPilotAdapter:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                      connection_endpoint="serial://COM12:115200")
    return PymavlinkArduPilotAdapter(cfg, ConnectionConfig())


def _by_name(status) -> dict:
    return {b.name: b for b in status.sensors}


def test_masks_are_kept_exactly_as_sent() -> None:
    s = decode_sys_status_sensors(_sys(0x1020_002F, 0x1020_002B, 0x0020_0027))
    assert (s.present_mask, s.enabled_mask, s.health_mask) == (0x1020_002F, 0x1020_002B,
                                                                0x0020_0027)


def test_every_named_bit_is_listed_including_absent_ones() -> None:
    s = decode_sys_status_sensors(_sys(GYRO | ACCEL, GYRO | ACCEL, GYRO | ACCEL))
    bits = _by_name(s)
    assert bits["SENSOR_3D_GYRO"].present and bits["SENSOR_3D_GYRO"].healthy
    baro = bits["SENSOR_ABSOLUTE_PRESSURE"]
    assert (baro.present, baro.enabled, baro.healthy) == (False, False, False)
    assert "PREARM_CHECK" in bits
    assert all(b.bit & (b.bit - 1) == 0 for b in s.sensors), "single bits only"
    assert "EXTENSION_USED" not in bits and not any(n.endswith("ENUM_END") for n in bits)


def test_present_enabled_healthy_are_independent() -> None:
    # Barometer present but disabled; magnetometer present, enabled, unhealthy.
    s = decode_sys_status_sensors(_sys(BARO | MAG, MAG, BARO))
    b = _by_name(s)
    assert (b["SENSOR_ABSOLUTE_PRESSURE"].present, b["SENSOR_ABSOLUTE_PRESSURE"].enabled,
            b["SENSOR_ABSOLUTE_PRESSURE"].healthy) == (True, False, True)
    assert (b["SENSOR_3D_MAG"].present, b["SENSOR_3D_MAG"].enabled,
            b["SENSOR_3D_MAG"].healthy) == (True, True, False)


def test_no_calibration_wording() -> None:
    s = decode_sys_status_sensors(_sys(0xFFFF, 0xFFFF, 0xFFFF))
    assert not any("CALIB" in b.name for b in s.sensors)


def test_extended_masks_absent_stay_none() -> None:
    s = decode_sys_status_sensors(_sys(GYRO, GYRO, GYRO))
    if not hasattr(_sys(0, 0, 0), "onboard_control_sensors_present_extended"):
        assert s.present_extended_mask is None and s.sensors_extended == ()


def test_ekf_flags_named_and_raw() -> None:
    e = decode_ekf_status(_ekf(0x0001 | 0x0008 | 0x0010 | 0x0400, 0.12, 0.3, 0.05, 0.9, 0.0))
    assert e.flags == 0x0419
    states = dict(e.flag_states)
    assert states["ATTITUDE"] and states["POS_HORIZ_REL"] and states["POS_HORIZ_ABS"]
    assert states["UNINITIALIZED"]
    assert states["VELOCITY_HORIZ"] is False and states["POS_VERT_ABS"] is False
    assert "GPS_GLITCHING" in states and states["GPS_GLITCHING"] is False
    assert not any(n.endswith("ENUM_END") for n in states)


def test_ekf_variances_passed_on_as_reported() -> None:
    e = decode_ekf_status(_ekf(0x1F, 0.12, 0.3, 0.05, 0.9, 0.0))
    assert math.isclose(e.velocity_variance, 0.12, rel_tol=1e-6)
    assert math.isclose(e.pos_horiz_variance, 0.3, rel_tol=1e-6)
    assert math.isclose(e.compass_variance, 0.9, rel_tol=1e-6)
    assert e.terrain_alt_variance == 0.0


def test_validation_blanks_bad_variances_and_refuses_bad_flags() -> None:
    e = EkfStatus(0x1F, (), math.nan, -1.0, 0.4, math.inf, None, None)
    v = tv.check_ekf_status(e).value
    assert v is not None
    assert v.velocity_variance is None and v.pos_horiz_variance is None
    assert v.compass_variance is None and v.pos_vert_variance == 0.4
    assert tv.check_ekf_status(EkfStatus(0x1_0000, (), None, None, None, None, None)).value is None
    assert tv.check_sensor_status("not a status").value is None


def test_adapter_publishes_and_health_is_unchanged() -> None:
    a = _adapter()
    a._on_EKF_STATUS_REPORT(_ekf(0x0008 | 0x0010, 0.1))
    a._on_SYS_STATUS(_sys(GYRO | ACCEL | MAG | PREARM, GYRO | ACCEL | MAG | PREARM,
                          GYRO | ACCEL | PREARM))
    assert a._topics["ekf"].last.flags == 0x18
    assert a._topics["sensors"].last.health_mask == GYRO | ACCEL | PREARM
    h = a._topics["health"].last
    assert h.local_position_ok and h.global_position_ok and h.armable
    assert h.magnetometer_calibration_ok is False and h.compass_ok is False


def _state() -> DroneState:
    return DroneState(drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
                      endpoint="serial://COM12:115200")


def test_snapshot_freshness_and_link_loss(policy) -> None:
    s = _state()
    tele = s.snapshot(policy)["telemetry"]
    assert tele["sensors"]["status"] == "NO_DATA" and tele["sensors"]["value"] is None
    assert tele["ekf"]["status"] == "NO_DATA" and tele["ekf"]["value"] is None
    s.sensors.set(decode_sys_status_sensors(_sys(BARO, 0, 0)))
    s.ekf.set(decode_ekf_status(_ekf(0x01, 0.2)))
    tele = s.snapshot(policy)["telemetry"]
    assert tele["sensors"]["status"] == "FRESH"
    baro = next(b for b in tele["sensors"]["value"]["sensors"]
                if b["name"] == "SENSOR_ABSOLUTE_PRESSURE")
    assert baro == {"name": "SENSOR_ABSOLUTE_PRESSURE", "bit": 8, "present": True,
                    "enabled": False, "healthy": False}
    assert tele["ekf"]["value"]["flags"] == 1
    assert tele["ekf"]["value"]["flag_states"]["ATTITUDE"] is True
    s.on_link_lost()
    tele = s.snapshot(policy)["telemetry"]
    assert tele["sensors"]["value"] is None and tele["ekf"]["value"] is None

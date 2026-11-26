"""Heading is a compass bearing only when the compass is established as good.

Bench, D1 without a compass: the heading rose showed "050°" like a bearing,
but it was the gyro's estimate (ArduPilot: compass not healthy, COMPASS_USE
blocking launch). The card now carries ``heading_reference`` and the console
greys the heading with "NO COMPASS" unless it is ``COMPASS``.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from pymavlink.dialects.v20 import common as M

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone.pymavlink_adapter import PymavlinkArduPilotAdapter
from app.drone.state import DroneState
from app.drone.types import HealthReport

MAG = M.MAV_SYS_STATUS_SENSOR_3D_MAG


def _report(compass_ok: bool | None, mag_cal: bool = True) -> HealthReport:
    return HealthReport(
        gyrometer_calibration_ok=True, accelerometer_calibration_ok=True,
        magnetometer_calibration_ok=mag_cal, local_position_ok=True,
        global_position_ok=True, home_position_ok=True, armable=True,
        compass_ok=compass_ok,
    )


def _state(report: HealthReport | None, config: dict | None = None) -> DroneState:
    state = DroneState(drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
                       endpoint="serial://COM12:115200")
    if report is not None:
        state.health.set(report)
    state.autopilot_config = config
    state.heading.set(50.0)
    return state


@pytest.mark.parametrize(
    ("report", "config", "expected"),
    [
        (_report(True), None, "COMPASS"),
        (_report(False), None, "NO_COMPASS"),            # absent, disabled or unhealthy
        (_report(True, mag_cal=False), None, "NO_COMPASS"),  # not calibrated
        (_report(None), None, "UNKNOWN"),               # link does not report it
        (None, None, "UNKNOWN"),                        # no health report at all
        (_report(True), {"items": [{"param": "COMPASS_USE", "value": 0}]}, "NO_COMPASS"),
        (_report(True), {"items": [{"param": "COMPASS_USE", "value": 1}]}, "COMPASS"),
    ],
)
def test_heading_reference(policy, report, config, expected) -> None:
    reference, reason = _state(report, config).heading_reference(policy)
    assert reference == expected
    assert reason


def test_stale_health_is_not_verified(policy) -> None:
    state = _state(_report(True))
    fresh_s, _ = policy.limits("health")
    state.health.monotonic_at = time.monotonic() - fresh_s - 1
    assert state.heading_reference(policy)[0] == "UNKNOWN"


def test_card_carries_reference_and_keeps_missing_values_null(policy) -> None:
    card = _state(_report(False)).card(policy)
    assert card["heading_reference"] == "NO_COMPASS"
    assert card["heading_deg"] == 50.0  # the value is still shown, with its tag
    # GS / ALT / V/S without their measurements stay None, never 0
    assert card["ground_speed_mps"] is None
    assert card["vertical_speed_mps"] is None
    assert card["altitude_relative_m"] is None


def _sys_status(present: int, enabled: int, healthy: int) -> SimpleNamespace:
    return SimpleNamespace(
        onboard_control_sensors_present=present, onboard_control_sensors_enabled=enabled,
        onboard_control_sensors_health=healthy, battery_remaining=-1,
        voltage_battery=0, current_battery=-1,
    )


@pytest.mark.parametrize(
    ("present", "enabled", "healthy", "ok"),
    [
        (MAG, MAG, MAG, True),
        (0, 0, 0, False),        # no compass fitted (D1 today)
        (MAG, 0, MAG, False),    # fitted but disabled
        (MAG, MAG, 0, False),    # fitted, enabled, unhealthy
    ],
)
def test_sys_status_compass_bits(present, enabled, healthy, ok) -> None:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                      connection_endpoint="serial://COM12:115200")
    adapter = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    adapter._on_SYS_STATUS(_sys_status(present, enabled, healthy))
    assert adapter._topics["health"].last.compass_ok is ok


async def test_health_endpoint_reports_seven_checks_not_compass_twice(live_fleet) -> None:
    """Bench: after compass_ok was added the console showed '2 of 8 checks'."""
    from app.api.drones import drone_health

    live_fleet.state("D1").health.set(_report(False))
    services = SimpleNamespace(fleet=live_fleet, safety=SimpleNamespace(active_alerts=lambda: []))
    response = await drone_health("D1", None, services)
    checks = response.health["value"]
    assert set(checks) == {
        "gyrometer_calibration_ok", "accelerometer_calibration_ok", "magnetometer_calibration_ok",
        "local_position_ok", "global_position_ok", "home_position_ok", "armable",
    }

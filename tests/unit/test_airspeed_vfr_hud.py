"""Airspeed from VFR_HUD, always carried with where it came from.

ArduPilot fills VFR_HUD.airspeed from an airspeed sensor when one is fitted,
enabled and healthy. Otherwise it sends its own estimate, which can be the GPS
ground speed. The GCS must never present that as a measured airspeed, and must
never fill airspeed in from ground speed itself.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from pymavlink.dialects.v20 import common as M

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone import telemetry_validation as tv
from app.drone.adapter import DroneAdapter
from app.drone.pymavlink_adapter import STREAMS, PymavlinkArduPilotAdapter
from app.drone.state import DroneState
from app.drone.types import Airspeed, AirspeedSource, Velocity

PITOT = M.MAV_SYS_STATUS_SENSOR_DIFFERENTIAL_PRESSURE


def _adapter() -> PymavlinkArduPilotAdapter:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                      connection_endpoint="serial://COM12:115200")
    return PymavlinkArduPilotAdapter(cfg, ConnectionConfig())


def _sys_status(present: int, enabled: int, healthy: int) -> SimpleNamespace:
    return SimpleNamespace(
        onboard_control_sensors_present=present, onboard_control_sensors_enabled=enabled,
        onboard_control_sensors_health=healthy, battery_remaining=-1,
        voltage_battery=0, current_battery=-1,
    )


def _vfr_hud(airspeed: float, groundspeed: float = 9.0) -> SimpleNamespace:
    return SimpleNamespace(airspeed=airspeed, groundspeed=groundspeed, heading=90,
                           throttle=40, alt=50.0, climb=0.5)


def test_vfr_hud_is_requested_from_the_autopilot() -> None:
    assert M.MAVLINK_MSG_ID_VFR_HUD in {msg_id for msg_id, _ in STREAMS}


def test_airspeed_before_sys_status_is_unverified() -> None:
    a = _adapter()
    a._on_VFR_HUD(_vfr_hud(7.5))
    assert a._topics["airspeed"].last == Airspeed(7.5, AirspeedSource.UNVERIFIED)


@pytest.mark.parametrize(
    ("present", "enabled", "healthy", "source"),
    [
        (PITOT, PITOT, PITOT, AirspeedSource.SENSOR),
        (0, 0, 0, AirspeedSource.ESTIMATE),             # no sensor: copter without a pitot
        (PITOT, 0, PITOT, AirspeedSource.ESTIMATE),     # fitted but not in use
        (PITOT, PITOT, 0, AirspeedSource.UNVERIFIED),   # in use but unhealthy
    ],
)
def test_airspeed_source_follows_the_sensor_bits(present, enabled, healthy, source) -> None:
    a = _adapter()
    a._on_SYS_STATUS(_sys_status(present, enabled, healthy))
    a._on_VFR_HUD(_vfr_hud(12.25))
    assert a._topics["airspeed"].last == Airspeed(12.25, source)


def test_only_the_airspeed_field_is_used() -> None:
    a = _adapter()
    a._on_VFR_HUD(_vfr_hud(3.0, groundspeed=11.0))
    assert a._topics["airspeed"].last.airspeed_mps == 3.0
    assert a._topics["velocity"].last is None, "VFR_HUD ground speed is not published"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -5.0, 151.0])
def test_implausible_airspeed_is_refused(bad) -> None:
    assert tv.check_airspeed(Airspeed(bad, AirspeedSource.SENSOR)).value is None


def test_validation_rejects_other_types() -> None:
    assert tv.check_airspeed(Velocity(1.0, 1.0, 0.0)).value is None
    assert tv.check_airspeed(Airspeed(4.0, "SENSOR")).value is None  # type: ignore[arg-type]
    assert tv.check_airspeed(Airspeed(-0.4, AirspeedSource.SENSOR)).value is not None


def _state() -> DroneState:
    return DroneState(drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
                      endpoint="serial://COM12:115200")


def test_snapshot_carries_airspeed_with_source_and_freshness(policy) -> None:
    state = _state()
    state.velocity.set(Velocity(6.0, 8.0, 0.0))
    state.airspeed.set(Airspeed(10.0, AirspeedSource.ESTIMATE))
    snap = state.snapshot(policy)["telemetry"]["airspeed"]
    assert snap["status"] == "FRESH"
    assert snap["value"] == {"airspeed_mps": 10.0, "source": "ESTIMATE"}


def test_snapshot_never_fills_airspeed_from_ground_speed(policy) -> None:
    state = _state()
    state.velocity.set(Velocity(6.0, 8.0, 0.0))
    snap = state.snapshot(policy)["telemetry"]["airspeed"]
    assert snap["value"] is None
    assert snap["status"] == "NO_DATA"


async def test_a_transport_without_airspeed_yields_nothing() -> None:
    # The base default (used by the unused MAVSDK adapter) ends at once,
    # which leaves airspeed at NO DATA.
    stream = DroneAdapter.airspeed(object())  # type: ignore[arg-type]
    assert [v async for v in stream] == []

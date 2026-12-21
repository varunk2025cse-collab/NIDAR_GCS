"""Stage F3: the kit release, from the conditions to the wire.

Pure checks on hand-set telemetry, then the real command service and adapter
against tests/mavlink_sim.py (a protocol simulator on loopback, not ArduPilot).
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from pymavlink.dialects.v20 import ardupilotmega as mav

from app.core.config import DeliveryFlightConfig, DroneConfig, TelemetryFreshnessConfig
from app.core.enums import CommandState, CommandType, ConnectionState, ExecutionStepState
from app.core.exceptions import CommandRejectedError, DroneNotReadyError
from app.core.freshness import FreshnessPolicy
from app.drone.state import DroneState
from app.drone.types import GpsInfo, MissionItemSpec, Position, Velocity
from app.services.delivery_release import ReleaseWindow, release_report
from app.services.execution_journal import classify
from tests.mavlink_sim import MODES
from tests.unit.test_ardupilot_command_link import (  # noqa: F401 - fixtures
    _connected,
    _fast_timeouts,
    sims,
)
from tests.unit.test_ardupilot_fleet_sim import (  # noqa: F401 - fixtures
    HOMES,
    _execute,
    _wait,
    settings,
    stack,
    vehicles,
)

LAT, LON = 11.0420, 77.0620
WINDOW = ReleaseWindow(LAT, LON, 10.0, 3.0, 2.0, 0.5, 0.5)
POLICY = FreshnessPolicy(TelemetryFreshnessConfig())


def _holding() -> DroneState:
    s = DroneState.from_config(DroneConfig(drone_id="D3", system_id=3,
                                           connection_endpoint="tcpout://127.0.0.1:1"))
    s.connection_state = ConnectionState.CONNECTED
    s.in_air.set(True)
    s.flight_mode.set("AUTO")
    s.position.set(Position(LAT, LON, 10.0, 910.0))
    s.velocity.set(Velocity(0.1, 0.0, 0.0))
    s.gps.set(GpsInfo(fix_type=3, fix_type_name="3D", satellites=14))
    return s


def test_every_condition_met_allows_a_release_and_records_what_was_seen() -> None:
    report = release_report(_holding(), POLICY, WINDOW)
    assert report.ok, report.failures
    assert report.observed["distance_m"] == 0.0 and report.observed["height_m"] == 10.0


@pytest.mark.parametrize(("change", "expected"), [
    (lambda s: s.position.set(Position(LAT + 0.00005, LON, 10.0, 910.0)), "from the drop point"),
    (lambda s: s.position.set(Position(LAT, LON, 14.0, 914.0)), "height"),
    (lambda s: s.position.set(Position(LAT, LON, None, 910.0)), "no fresh position"),
    (lambda s: s.position.set(Position(float("nan"), LON, 10.0, 910.0)), "from the drop point"),
    (lambda s: s.velocity.set(Velocity(1.0, 0.0, 0.0)), "ground speed"),
    (lambda s: s.velocity.set(Velocity(0.0, 0.0, 1.0)), "vertical speed"),
    (lambda s: setattr(s, "velocity", type(s.velocity)()), "no fresh velocity"),
    (lambda s: setattr(s.position, "monotonic_at", s.position.monotonic_at - 60), "position"),
    (lambda s: s.gps.set(GpsInfo(fix_type=1, fix_type_name="NO_FIX", satellites=0)), "GPS fix"),
    (lambda s: setattr(s, "gps", type(s.gps)()), "no fresh GPS"),
    (lambda s: setattr(s.gps, "monotonic_at", s.gps.monotonic_at - 60), "no fresh GPS"),
    (lambda s: s.flight_mode.set("RTL"), "not flying its plan"),
    (lambda s: s.in_air.set(False), "in the air"),
    (lambda s: setattr(s, "connection_state", ConnectionState.DEGRADED), "link"),
])
def test_any_condition_not_shown_refuses(change, expected) -> None:
    state = _holding()
    change(state)
    report = release_report(state, POLICY, WINDOW)
    assert not report.ok and expected in "; ".join(report.failures)


def test_an_incomplete_window_is_no_window() -> None:
    full = WINDOW.as_parameters()
    assert ReleaseWindow.from_parameters(full) == WINDOW
    for key in full:
        assert ReleaseWindow.from_parameters({k: v for k, v in full.items() if k != key}) is None
        assert ReleaseWindow.from_parameters({**full, key: float("nan")}) is None
    assert ReleaseWindow.from_parameters({**full, "radius_m": 0}) is None
    assert ReleaseWindow.from_parameters(None) is None


def test_the_release_limits_must_fit_inside_the_hold() -> None:
    with pytest.raises(ValidationError):
        DeliveryFlightConfig(release_radius_m=6.0, arrival_radius_m=5.0)
    with pytest.raises(ValidationError):
        DeliveryFlightConfig(hold_s=10.0, release_margin_s=10.0)


def test_only_a_refused_release_is_known_not_to_have_happened() -> None:
    def result(requested, error):
        return SimpleNamespace(accepted=False, state="FAILED", requested=requested,
                               error_type=error)
    assert classify(result("RELEASE_PAYLOAD", "CommandRejectedError")) is (
        ExecutionStepState.REJECTED)
    assert classify(result("RELEASE_PAYLOAD", "ConnectionError")) is ExecutionStepState.UNCERTAIN
    assert classify(result("RELEASE_PAYLOAD", "DroneNotReadyError")) is (
        ExecutionStepState.NOT_SENT)
    # A refused upload can leave a changed plan aboard: still unknown.
    assert classify(result("UPLOAD_MISSION", "CommandRejectedError")) is (
        ExecutionStepState.UNCERTAIN)


# ------------------------------------------------------------- the adapter
def _grippers(sim) -> list[tuple[float, ...]]:
    return [p for c, p in sim.commands if c == mav.MAV_CMD_DO_GRIPPER]


async def test_the_adapter_opens_the_gripper_and_reports_a_refusal(sims) -> None:  # noqa: F811
    sim = sims(1)
    a = await _connected(sim)
    try:
        assert (await a.release_payload()).success and not sim.gripper_closed
        [params] = _grippers(sim)
        assert params[:2] == (1.0, float(mav.GRIPPER_ACTION_RELEASE))
        sim.gripper_enabled = False  # no GRIP_ENABLE on the aircraft
        refused = await a.release_payload()
        assert refused.acknowledged and not refused.success
        sim.faults.ignore_commands.add(mav.MAV_CMD_DO_GRIPPER)
        assert not (await a.release_payload()).acknowledged
    finally:
        await a.disconnect()


async def test_a_telemetry_only_link_never_sends_a_release(sims) -> None:  # noqa: F811
    sim = sims(1)
    a = await _connected(sim, commands="disabled")
    try:
        assert not (await a.release_payload()).success
        assert not _grippers(sim) and sim.gripper_closed
    finally:
        await a.disconnect()


# ----------------------------------------------- the command service, flying
async def _release(stack, window):  # noqa: F811
    return await _execute(stack, "D3", CommandType.RELEASE_PAYLOAD,
                          **({"release_window": window.as_parameters()} if window else {}))


async def test_a_release_is_sent_only_while_holding_at_the_drop_point(stack) -> None:  # noqa: F811
    sim, state = stack.sims["D3"], stack.manager.states["D3"]
    lat, lon, _ = HOMES[3]
    drop = (lat + 0.0003, lon)
    window = dataclasses.replace(WINDOW, latitude=drop[0], longitude=drop[1])
    with pytest.raises(DroneNotReadyError):
        await _release(stack, window)  # on the ground
    await _execute(stack, "D3", CommandType.ARM)
    await _execute(stack, "D3", CommandType.TAKEOFF, altitude_m=20.0)
    with pytest.raises(DroneNotReadyError):
        await _release(stack, window)  # in the air, but not at the drop point
    plan = [MissionItemSpec(*drop, h, speed_mps=5.0, acceptance_radius_m=1.0, loiter_time_s=t)
            for h, t in ((20.0, 0.0), (10.0, 20.0), (20.0, 0.0))]
    await _execute(stack, "D3", CommandType.UPLOAD_MISSION, items=plan, return_to_launch=True)
    await _execute(stack, "D3", CommandType.START_MISSION)
    assert await _wait(lambda: state.mission_progress.value is not None
                       and state.mission_progress.value.current == 1
                       and abs(state.position.value.relative_altitude_m - 10.0) < 0.5
                       and abs(state.velocity.value.vertical_speed_mps) < 0.5, 15.0)
    with pytest.raises(DroneNotReadyError):
        await _release(stack, None)  # no window named: refused even here
    assert not _grippers(sim) and sim.gripper_closed

    outcome = await _release(stack, window)
    assert outcome.state is CommandState.ACKNOWLEDGED
    assert outcome.verified is False, "accepted is not delivered"
    assert not sim.gripper_closed and sim.released_at[2] == pytest.approx(10.0, abs=1.0)
    assert sim.mode == MODES["AUTO"], "the plan, with its return home, is not interrupted"

    sim.gripper_enabled = False
    with pytest.raises(CommandRejectedError):
        await _release(stack, window)
    await asyncio.sleep(0)



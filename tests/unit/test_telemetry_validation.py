"""Telemetry plausibility checks (Phase 2.2).

Uses the scriptable FakeDroneAdapter from tests/fakes.py -- a test double, not
an aircraft. Nothing here is evidence of real PX4 behaviour; it pins how the
GCS treats a sample once one arrives.

The rules:

* MAVSDK's NaN, infinities, out-of-range values and the (0, 0) "no fix"
  position are not measurements and are never stored as one.
* A refused sample clears the current value (NO DATA now), keeps the separate
  last-known position, is counted per stream, and still counts as contact.
* Missing optional fields become None -- never zero.
"""

from __future__ import annotations

import asyncio
import math

import pytest

from app.core.enums import ConnectionState
from app.drone import telemetry_validation as tv
from app.drone.types import Attitude, Battery, GpsInfo, MissionProgress, Position, Velocity

NAN = float("nan")
INF = float("inf")


# ---------------------------------------------------------------------------
# pure checks
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("position", "accepted"),
    [
        (Position(11.2345, 77.1234, 40.0, 950.0), True),
        (Position(NAN, 77.1234, 40.0, 950.0), False),
        (Position(11.2345, INF, 40.0, 950.0), False),
        (Position(91.0, 77.0, 40.0, 950.0), False),
        (Position(11.0, -181.0, 40.0, 950.0), False),
        (Position(0.0, 0.0, 0.0, 0.0), False),
        ("11.2,77.1", False),
    ],
)
def test_position_plausibility(position, accepted) -> None:
    assert tv.check_position(position).ok is accepted


def test_unusable_altitudes_become_none_not_zero() -> None:
    checked = tv.check_position(Position(11.2345, 77.1234, NAN, 99999.0))
    assert checked.ok
    assert checked.value.relative_altitude_m is None
    assert checked.value.absolute_altitude_m is None


def test_velocity_rejects_nan_and_absurd_components() -> None:
    assert tv.check_velocity(Velocity(1.0, 2.0, -0.5)).ok
    assert not tv.check_velocity(Velocity(NAN, 0.0, 0.0)).ok
    assert not tv.check_velocity(Velocity(0.0, 400.0, 0.0)).ok


def test_attitude_and_heading() -> None:
    assert tv.check_attitude(Attitude(5.0, -3.0, 270.0)).ok
    assert not tv.check_attitude(Attitude(5.0, 95.0, 0.0)).ok
    assert not tv.check_attitude(Attitude(NAN, 0.0, 0.0)).ok
    assert tv.check_heading(-90.0).value == pytest.approx(270.0)
    assert not tv.check_heading(NAN).ok


def test_battery_report_is_kept_with_unknown_fields_as_none() -> None:
    checked = tv.check_battery(Battery(NAN, 22.4, NAN))
    assert checked.ok
    assert checked.value.remaining_percent is None
    assert checked.value.voltage_v == 22.4
    assert checked.value.current_a is None
    out_of_range = tv.check_battery(Battery(140.0, -3.0, 5.0))
    assert out_of_range.ok
    assert out_of_range.value.remaining_percent is None
    assert out_of_range.value.voltage_v is None


def test_gps_fix_type_and_satellites_must_be_real_integers() -> None:
    assert tv.check_gps(GpsInfo(3, "FIX_3D", 12)).ok
    assert not tv.check_gps(GpsInfo(9, "?", 12)).ok
    assert not tv.check_gps(GpsInfo(3, "FIX_3D", -1)).ok
    assert not tv.check_gps(GpsInfo(True, "FIX_3D", 12)).ok  # type: ignore[arg-type]


def test_flags_and_labels_are_not_coerced() -> None:
    assert tv.check_flag(True).ok
    assert not tv.check_flag(1).ok
    assert not tv.check_flag("true").ok
    assert tv.check_label(" HOLD ").value == "HOLD"
    assert not tv.check_label("").ok
    assert not tv.check_label(None).ok


def test_mission_progress_bounds() -> None:
    assert tv.check_mission_progress(MissionProgress(3, 10)).ok
    assert not tv.check_mission_progress(MissionProgress(11, 10)).ok


# ---------------------------------------------------------------------------
# through a live (fake-adapter) connection
# ---------------------------------------------------------------------------
async def _wait(predicate, timeout_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


async def test_nan_position_clears_live_value_but_keeps_last_known(live_fleet, adapters) -> None:
    state = live_fleet.state("D1")
    await _wait(lambda: state.position.value is not None)
    good = state.position.value

    adapters.get("D1").current_position = Position(NAN, NAN, NAN, NAN)
    await _wait(lambda: state.position.value is None)

    assert state.rejected_samples.get("position", 0) >= 1
    assert "latitude/longitude invalid" in state.last_rejection["reason"]
    # The last good fix is kept, separately and labelled as last known.
    assert state.last_known_position is not None
    assert state.last_known_position.latitude == pytest.approx(good.latitude)
    # Bytes are still arriving: the link is up, only the value is unknown.
    assert state.connection_state is ConnectionState.CONNECTED
    card = state.card(live_fleet.policy)
    assert card["latitude"] is None and card["position_status"] == "NO_DATA"


async def test_valid_samples_after_garbage_restore_the_value(live_fleet, adapters) -> None:
    state = live_fleet.state("D1")
    adapters.get("D1").current_position = Position(0.0, 0.0, 0.0, 0.0)
    await _wait(lambda: state.rejected_samples.get("position", 0) >= 1)
    assert state.position.value is None

    adapters.get("D1").current_position = Position(11.25, 77.13, 30.0, 930.0)
    await _wait(lambda: state.position.value is not None)
    assert state.position.value.latitude == pytest.approx(11.25)


async def test_malformed_heading_and_gps_are_counted_not_stored(live_fleet, adapters) -> None:
    state = live_fleet.state("D2")
    adapters.get("D2").current_heading = NAN
    adapters.get("D2").current_gps = GpsInfo(42, "BOGUS", 7)
    await _wait(lambda: state.rejected_samples.get("heading", 0) >= 1
                and state.rejected_samples.get("gps", 0) >= 1)
    assert state.heading.value is None
    assert state.gps.value is None
    assert not math.isnan(state.card(live_fleet.policy)["heading_deg"] or 0.0)

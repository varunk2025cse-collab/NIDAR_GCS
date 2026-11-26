"""ArduPilot migration, phase 1: vocabulary, failsafe modes, PreArm, legacy data.

SOFTWARE TESTS. Mode names and status texts are hand-written test inputs;
aircraft are FakeDroneAdapters. Not hardware validation.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.enums import CommandState
from app.drone.flight_modes import (
    ModeMeaning,
    arducopter_mode_name,
    is_failsafe_mode,
    meaning,
)
from app.drone.identity import ProbeResult
from app.drone.types import StatusText, VehicleIdentity
from app.models.command import CommandStateColumn


# ---------------------------------------------------------------------------
# mode vocabulary
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("mode", "expected"),
    [("STABILIZE", ModeMeaning.MANUAL), ("ALT_HOLD", ModeMeaning.MANUAL),
     ("LOITER", ModeMeaning.HOLDING), ("POSHOLD", ModeMeaning.HOLDING),
     ("BRAKE", ModeMeaning.HOLDING), ("AUTO", ModeMeaning.PLAN),
     ("GUIDED", ModeMeaning.GUIDED), ("RTL", ModeMeaning.RETURNING),
     ("SMART_RTL", ModeMeaning.RETURNING), ("AUTO_RTL", ModeMeaning.RETURNING),
     ("LAND", ModeMeaning.LANDING),
     # legacy MAVSDK/PX4-style names verify identically
     ("HOLD", ModeMeaning.HOLDING), ("MISSION", ModeMeaning.PLAN),
     ("RETURN_TO_LAUNCH", ModeMeaning.RETURNING),
     (None, ModeMeaning.UNKNOWN), ("NONSENSE", ModeMeaning.UNKNOWN)],
)
def test_mode_meanings(mode: str | None, expected: ModeMeaning) -> None:
    assert meaning(mode) is expected


def test_arducopter_custom_modes() -> None:
    assert [arducopter_mode_name(n) for n in (0, 3, 5, 6, 9, 17, 21, 27)] == [
        "STABILIZE", "AUTO", "LOITER", "RTL", "LAND", "BRAKE", "SMART_RTL", "AUTO_RTL"]
    assert arducopter_mode_name(99) == "MODE_99"


def test_failsafe_modes() -> None:
    for mode in ("RTL", "SMART_RTL", "AUTO_RTL", "LAND", "BRAKE", "RETURN_TO_LAUNCH"):
        assert is_failsafe_mode(mode), mode
    for mode in ("STABILIZE", "LOITER", "AUTO", "GUIDED", None):
        assert not is_failsafe_mode(mode), mode


def test_command_verification_uses_meanings() -> None:
    from app.core.enums import CommandType
    from app.services.command_service import _VERIFICATION

    class S:
        def __init__(self, mode: str) -> None:
            self.flight_mode = type("V", (), {"value": mode})()

    assert _VERIFICATION[CommandType.RTL](S("RTL"))
    assert _VERIFICATION[CommandType.RTL](S("RETURN_TO_LAUNCH"))
    assert _VERIFICATION[CommandType.HOLD](S("LOITER"))
    assert _VERIFICATION[CommandType.START_MISSION](S("AUTO"))
    assert not _VERIFICATION[CommandType.RTL](S("LOITER"))


# ---------------------------------------------------------------------------
# failsafe alerts, incl. SmartRTL
# ---------------------------------------------------------------------------
async def _codes(engine) -> set[tuple[str, str | None]]:  # noqa: ANN001
    return {(c.code, c.drone_id) for c in await engine.evaluate_once()}


async def test_smart_rtl_without_a_gcs_command_raises_its_own_alert(safety_engine, live_fleet,
                                                                     adapters) -> None:
    adapters.get("D2").current_flight_mode = "SMART_RTL"
    await asyncio.sleep(0.1)
    codes = await _codes(safety_engine)
    assert ("SMART_RTL_FAILSAFE", "D2") in codes
    adapters.get("D2").current_flight_mode = "BRAKE"
    await asyncio.sleep(0.1)
    assert ("AUTOPILOT_FAILSAFE_MODE", "D2") in await _codes(safety_engine)


async def test_gcs_commanded_return_is_not_a_failsafe(safety_engine, live_fleet, adapters) -> None:
    from app.drone.flight_modes import ModeMeaning as MM

    live_fleet.state("D1").commanded_mode = MM.RETURNING
    adapters.get("D1").current_flight_mode = "RTL"
    await asyncio.sleep(0.1)
    codes = await _codes(safety_engine)
    assert not any(code[1] == "D1" and "FAILSAFE" in code[0] for code in codes)


# ---------------------------------------------------------------------------
# PreArm messages
# ---------------------------------------------------------------------------
def test_prearm_failures_are_extracted_newest_first_and_expire(live_fleet) -> None:
    state = live_fleet.state("D1")
    old = datetime.now(UTC) - timedelta(seconds=200)
    state.status_texts.append((old, StatusText("CRITICAL", "PreArm: Throttle too high")))
    state.record_status_text(StatusText("CRITICAL", "PreArm: RC not found"))
    state.record_status_text(StatusText("INFO", "ArduCopter V4.6.3"))
    state.record_status_text(StatusText("CRITICAL", "PreArm: Compass not healthy"))
    state.record_status_text(StatusText("CRITICAL", "PreArm: RC not found"))
    assert state.prearm_failures() == ["RC not found", "Compass not healthy"]
    assert state.card(live_fleet.policy)["prearm_failures"] == ["RC not found",
                                                                "Compass not healthy"]


# ---------------------------------------------------------------------------
# stored command state: renamed, history still readable
# ---------------------------------------------------------------------------
def test_command_state_legacy_name_still_resolves() -> None:
    assert CommandState("SENT_TO_PX4") is CommandState.SENT_TO_AUTOPILOT
    assert CommandState.SENT_TO_AUTOPILOT.value == "SENT_TO_AUTOPILOT"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [("SENT_TO_PX4", CommandState.SENT_TO_AUTOPILOT),
     ("SENT_TO_AUTOPILOT", CommandState.SENT_TO_AUTOPILOT),
     ("REQUESTED", CommandState.REQUESTED), ("COMPLETED", CommandState.COMPLETED)],
)
def test_command_state_column_reads_history(stored: str, expected: CommandState) -> None:
    column = CommandStateColumn()
    assert column.process_result_value(stored, None) is expected


def test_command_state_column_writes_member_names_like_before() -> None:
    column = CommandStateColumn()
    assert column.process_bind_param(CommandState.REQUESTED, None) == "REQUESTED"
    assert column.process_bind_param(CommandState.SENT_TO_AUTOPILOT, None) == "SENT_TO_AUTOPILOT"
    assert column.process_bind_param(None, None) is None


# ---------------------------------------------------------------------------
# health component name and the fleet's firmware rule
# ---------------------------------------------------------------------------
def test_health_component_is_named_autopilot(live_fleet, bus, settings) -> None:
    from app.services.system_health import SystemHealthService
    from app.services.telemetry_service import TelemetryService

    health = SystemHealthService(live_fleet, TelemetryService(live_fleet, bus, settings),
                                 bus, settings)
    assert health._check_autopilot().component == "autopilot"


def test_fleet_defaults_to_ardupilot() -> None:
    from app.core.config import DroneConfig

    cfg = DroneConfig(drone_id="D9", system_id=9, connection_endpoint="serial://COM9:57600")
    assert (cfg.autopilot, cfg.link) == ("ARDUPILOT", "pymavlink")


async def test_px4_board_on_an_ardupilot_port_is_rejected(monkeypatch, bus, adapters,
                                                          policy) -> None:
    from tests.unit.test_hardware_setup import _connection

    async def px4_answers(*a: Any, **k: Any) -> ProbeResult:
        return ProbeResult(VehicleIdentity(system_id=1, component_id=1,
                                           autopilot="MAV_AUTOPILOT_PX4"), 3)

    monkeypatch.setattr("app.drone.connection.probe_identity", px4_answers)
    conn = _connection(bus, adapters)
    assert await conn._establish() is False
    card = conn.state.card(policy)
    assert card["identity_status"] == "REJECTED" and card["link_problem"] == "IDENTITY_REJECTED"
    assert "autopilot mismatch" in (card["identity_reason"] or "")

"""Three ArduPilot vehicles through the real GCS stack (protocol simulator).

Evidence class: PROTOCOL SIMULATOR (tests/mavlink_sim.py) -- not ArduPilot
SITL, not hardware. What is real here: the passive identity probe, the
connection manager and its default adapter factory, the pymavlink adapter,
the command service (preconditions, ACK, telemetry verification) and the
mission workflows (one-click start, pause/resume, return-all, abort), all over
loopback TCP to three independently identified vehicles.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from pymavlink import mavutil

import app.drone.pymavlink_adapter as adapter_module
from app.core.config import (
    CommandConfig,
    ConnectionConfig,
    DroneConfig,
    DroneRole,
    FleetConfig,
    Settings,
    TelemetryRatesConfig,
)
from app.core.enums import CommandState, CommandType, MissionState
from app.core.exceptions import CommandRejectedError
from app.drone.manager import DroneConnectionManager
from app.drone.types import GeofencePolygonSpec, MissionItemSpec
from app.realtime.event_bus import EventBus
from app.services.command_service import CommandService
from app.services.event_service import EventService
from app.services.fleet_manager import FleetManager
from app.services.geofence_service import GeofenceService
from app.services.mission_manager import MissionManager
from app.services.safety_engine import SafetyEngine
from tests.mavlink_sim import MODES, SimulatedArduCopter, allow_only_these_simulators
from tests.unit.test_readiness_fixes import (
    PRINCIPAL,
    FakeSector,
    FakeSession,
    ReadyPreflight,
    _mission,
)

HOMES = {1: (11.0400, 77.0600, 900.0), 2: (11.0410, 77.0610, 900.0),
         3: (11.0420, 77.0620, 900.0)}


@pytest.fixture
def settings() -> Settings:
    return Settings(
        environment="development",
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1:1/none",
        secret_key="test-secret-key-not-for-flight",
        enable_drone_connections=False,
        enable_safety_engine=False,
        connection=ConnectionConfig(
            heartbeat_degraded_s=0.6, heartbeat_lost_s=1.5, connect_timeout_s=4.0,
            identity_probe_timeout_s=3.0, reconnect_initial_delay_s=0.1,
            reconnect_max_delay_s=0.5,
            # The real passive probe, fail-closed, as in the field.
            require_identity_probe=True, fail_closed_on_identity=True,
        ),
        command=CommandConfig(verification_timeout_s=8.0, verification_poll_s=0.1),
        telemetry_rates=TelemetryRatesConfig(),
    )


@pytest.fixture(autouse=True)
def _fast_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "ACK_TIMEOUT_S", 0.4)
    monkeypatch.setattr(adapter_module, "MISSION_STEP_TIMEOUT_S", 0.6)


@pytest.fixture
def vehicles(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, SimulatedArduCopter]]:
    sims = {f"D{i}": SimulatedArduCopter(i, home=HOMES[i], speed_mps=25.0).start()
            for i in (1, 2, 3)}
    # This suite uses tests/mavlink_sim.py, not ArduPilot SITL: the SITL gates
    # are narrowed to exactly these simulators (exact production-profile and
    # manifest rejection are covered in the offline guard tests).
    allow_only_these_simulators(monkeypatch, sims)
    yield sims
    for sim in sims.values():
        assert "PARAM_SET" not in sim.received
        sim.stop()


@dataclass
class Stack:
    manager: DroneConnectionManager
    fleet: FleetManager
    commands: CommandService
    missions: MissionManager
    sims: dict[str, SimulatedArduCopter]


class FenceAroundHomes:
    def upload_specs(self, mission_id: Any) -> list[GeofencePolygonSpec]:
        return [GeofencePolygonSpec(points=[(11.03, 77.05), (11.03, 77.08), (11.06, 77.08),
                                            (11.06, 77.05)], inclusion=True)]

    async def load_for_mission(self, session: Any, mission_id: Any) -> None:
        return None

    def clear_mission(self, mission_id: Any) -> None:
        return None

    def has_fences(self, mission_id: Any) -> bool:
        return True


class SearchNearHome:
    """Each scout's sector: a short line of waypoints next to its own home."""

    def __init__(self, sectors: list[FakeSector], waypoints: int = 5) -> None:
        self.sectors, self.waypoints = sectors, waypoints
        self.started: list[str] = []
        self.recorded: dict[str, int] = {}

    async def startable_sectors(self, session: Any, mission_id: Any, drone_ids: list[str]):
        return [s for s in self.sectors if s.drone_id in drone_ids]

    async def mission_items(self, session: Any, sector: FakeSector):
        lat, lon, _ = HOMES[int(sector.drone_id[1:])]
        return sector.drone_id, [
            MissionItemSpec(lat + 0.0003 * i, lon + 0.0002, 30.0, speed_mps=8.0,
                            acceptance_radius_m=2.0) for i in range(1, self.waypoints + 1)]

    async def record_upload(self, session: Any, sector: FakeSector, count: int) -> None:
        self.recorded[sector.sector_code] = count

    async def mark_started(self, session: Any, sector: FakeSector, drone_id: str) -> None:
        self.started.append(drone_id)


@pytest.fixture
async def stack(settings: Settings, vehicles: dict[str, SimulatedArduCopter],
                bus: EventBus) -> AsyncIterator[Stack]:
    fleet_config = FleetConfig(drones=[
        DroneConfig(drone_id=d, system_id=s.system_id, connection_endpoint=s.endpoint,
                    commands="sitl",
                    role=DroneRole.DELIVERY if d == "D3" else DroneRole.SCOUT)
        for d, s in vehicles.items()
    ])
    manager = DroneConnectionManager(fleet_config, settings.connection, settings.telemetry_rates,
                                     bus)  # default adapter factory: the real one
    await manager.start()
    fleet = FleetManager(manager, fleet_config, settings)
    events = EventService(bus)
    commands = CommandService(fleet, events, bus, settings)
    commands.require_execution_authorization = lambda _command, _mission: None  # type: ignore[method-assign]
    safety = SafetyEngine(fleet, GeofenceService(settings), bus, settings)
    missions = MissionManager(fleet, commands, ReadyPreflight(), FenceAroundHomes(), safety,
                              events, bus, settings)

    async def drone_ids(session: Any, mission_id: Any) -> list[str]:
        return ["D1", "D2", "D3"]

    missions.mission_drone_ids = drone_ids  # type: ignore[method-assign]
    deadline = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < deadline:
        if all(manager.states[d].identity_verified and manager.states[d].position.value
               and manager.states[d].in_air.value is False for d in vehicles):
            break
        await asyncio.sleep(0.1)
    try:
        yield Stack(manager, fleet, commands, missions, vehicles)
    finally:
        await manager.stop()


async def _wait(predicate: Any, timeout_s: float = 10.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


async def _execute(stack: Stack, drone_id: str, command: CommandType, **parameters: Any):
    return await stack.commands.execute(drone_id=drone_id, command_type=command,
                                        principal=PRINCIPAL, parameters=parameters or None)


# ---------------------------------------------------------------------------
async def test_three_vehicles_connect_with_independent_verified_identities(stack: Stack) -> None:
    for drone_id, sim in stack.sims.items():
        state = stack.manager.states[drone_id]
        assert state.identity_verified, drone_id
        assert state.identity.system_id == sim.system_id
        assert state.command_scope == "SITL"
        card = stack.fleet.card(drone_id)
        assert card["command_blocks"] == {}
        assert card["command_scope"] == "SITL"
        lat = HOMES[sim.system_id][0]
        assert abs(state.position.value.latitude - lat) < 1e-6, "telemetry not mixed"


async def test_commands_are_verified_from_telemetry_per_aircraft(stack: Stack) -> None:
    outcome = await _execute(stack, "D2", CommandType.ARM)
    assert outcome.state is CommandState.COMPLETED and outcome.verified
    assert [s.armed for s in stack.sims.values()] == [False, True, False]
    outcome = await _execute(stack, "D2", CommandType.TAKEOFF, altitude_m=20.0)
    assert outcome.state is CommandState.COMPLETED, outcome.detail
    assert outcome.verification["relative_altitude_m"] >= 18.0, "complete only at height"
    outcome = await _execute(stack, "D2", CommandType.HOLD)
    assert outcome.state is CommandState.COMPLETED
    assert stack.manager.states["D2"].flight_mode.value == "LOITER"
    assert stack.manager.states["D1"].flight_mode.value == "STABILIZE"
    lat, lon, amsl = HOMES[2]
    outcome = await _execute(stack, "D2", CommandType.GOTO, latitude=lat + 0.0005,
                             longitude=lon, absolute_altitude_m=amsl + 25.0)
    assert outcome.acknowledged and outcome.state is CommandState.ACKNOWLEDGED
    assert outcome.verification["verified"] is False, "GOTO is never claimed complete"
    outcome = await _execute(stack, "D2", CommandType.LAND)
    assert outcome.state is CommandState.COMPLETED
    assert await _wait(lambda: stack.sims["D2"].armed is False)


async def test_rejected_arm_is_rejected_with_the_autopilot_reason(stack: Stack) -> None:
    stack.sims["D1"].faults.prearm_failure = "GPS 1: Bad fix"
    with pytest.raises(CommandRejectedError, match="PreArm: GPS 1: Bad fix"):
        await _execute(stack, "D1", CommandType.ARM)
    assert stack.sims["D1"].armed is False


async def test_goto_and_start_are_refused_on_the_ground(stack: Stack) -> None:
    for command, params in ((CommandType.GOTO, {"latitude": 11.04, "longitude": 77.06,
                                                "absolute_altitude_m": 930.0}),
                            (CommandType.START_MISSION, {})):
        with pytest.raises(Exception) as err:
            await _execute(stack, "D1", command, **params)
        assert "AIRBORNE" in str(getattr(err.value, "details", err.value))
    sent = {c for c, _ in stack.sims["D1"].commands}
    assert adapter_module.M.MAV_CMD_DO_REPOSITION not in sent


async def test_unacknowledged_command_ends_unknown_not_completed(stack: Stack) -> None:
    stack.sims["D3"].faults.ignore_commands.add(adapter_module.M.MAV_CMD_DO_SET_MODE)
    outcome = await _execute(stack, "D3", CommandType.HOLD)
    assert outcome.state is CommandState.UNKNOWN and not outcome.acknowledged
    assert outcome.result_code == "NO_ACKNOWLEDGEMENT"


async def test_one_click_start_pause_resume_and_return_all(stack: Stack) -> None:
    search = SearchNearHome([FakeSector("S1", "D1"), FakeSector("S2", "D2")], waypoints=8)
    stack.missions.bind_search(search)
    mission = _mission()

    result, _ = await stack.missions.start(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.SEARCHING, (result.detail, result.as_dict())
    assert sorted(search.started) == ["D1", "D2"]
    assert search.recorded == {"S1": 8, "S2": 8}
    sims = stack.sims
    assert sims["D1"].mode == MODES["AUTO"] and sims["D2"].mode == MODES["AUTO"]
    # The delivery aircraft waits on its pad, disarmed, until given a delivery.
    assert not sims["D3"].armed and sims["D3"].rel_alt == 0.0
    assert len(sims["D1"].missions[1]) == 4 and len(sims["D3"].missions[1]) == 4  # fences
    assert sims["D3"].missions[0] == [], "the delivery aircraft gets no search plan"
    rtl = adapter_module.M.MAV_CMD_NAV_RETURN_TO_LAUNCH
    assert all(sims[d].missions[0][-1].command == rtl for d in ("D1", "D2")), \
        "M-4: every orchestrated plan ends with a return home"

    assert await _wait(lambda: (stack.manager.states["D1"].mission_progress.value or
                                type("P", (), {"current": 0})).current >= 1)
    paused = await stack.missions.pause(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.PAUSED and paused.all_ok, paused.as_dict()
    assert all(sims[d].mode == MODES["LOITER"] for d in ("D1", "D2"))

    resumed = await stack.missions.resume(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.SEARCHING
    by_drone = {r.drone_id: r for r in resumed.results}
    assert by_drone["D1"].ok and by_drone["D2"].ok
    assert by_drone["D3"].requested == "NONE", "no AUTO for an aircraft with no plan"
    assert not sims["D3"].armed and sims["D3"].rel_alt == 0.0, "still on its pad"

    assert await _wait(lambda: all(
        (p := stack.manager.states[d].mission_progress.value) is not None
        and p.current == p.total == 8 for d in ("D1", "D2")), 20)

    home = await stack.missions.rtl_all(FakeSession(), mission, PRINCIPAL)
    assert home.all_ok, home.as_dict()
    assert mission.state is MissionState.RTL
    assert await _wait(lambda: not any(s.armed for s in sims.values()), 20)
    assert await _wait(lambda: all(stack.manager.states[d].in_air.value is False
                                   for d in sims), 3)


async def test_failed_arm_on_the_first_aircraft_fails_the_start_with_nothing_in_the_air(
        stack: Stack) -> None:
    # Stage 1A: aircraft go through the launch area one at a time, each armed
    # just before its own takeoff. Equal plans: D1 goes first (id tie-break).
    stack.missions.bind_search(SearchNearHome([FakeSector("S1", "D1"), FakeSector("S2", "D2")]))
    stack.sims["D1"].faults.prearm_failure = "Battery 1 below minimum arming voltage"
    mission = _mission()
    result, _ = await stack.missions.start(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.FAILED
    assert "D1" in (result.detail or "")
    assert await _wait(lambda: not any(s.armed for s in stack.sims.values()))
    assert all(s.rel_alt == 0.0 for s in stack.sims.values()), "nothing took off"
    arm = mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM
    assert not any(c == arm and p[0] == 1 for c, p in stack.sims["D2"].commands), \
        "D2 was never told to arm after D1 failed"
    assert stack.missions.launch_area.holder is None, "D1 seen disarmed: the area is free"


async def test_failed_arm_on_a_later_aircraft_leaves_it_on_its_pad_and_the_rest_flying(
        stack: Stack) -> None:
    stack.missions.bind_search(SearchNearHome([FakeSector("S1", "D1"), FakeSector("S2", "D2")]))
    stack.sims["D2"].faults.prearm_failure = "Battery 1 below minimum arming voltage"
    mission = _mission()
    result, _ = await stack.missions.start(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.SEARCHING
    assert "NOT launched: D2 (arming failed)" in (result.detail or "")
    assert stack.sims["D1"].mode == MODES["AUTO"] and stack.sims["D1"].rel_alt > 20
    assert not stack.sims["D2"].armed and stack.sims["D2"].rel_alt == 0.0
    assert stack.missions.launch_area.holder is None


async def test_abort_with_one_link_lost_is_a_partial_failure(stack: Stack) -> None:
    stack.missions.bind_search(SearchNearHome([FakeSector("S1", "D1"), FakeSector("S2", "D2")],
                                              waypoints=40))
    mission = _mission()
    await stack.missions.start(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.SEARCHING

    stack.sims["D2"].drop_link()
    assert await _wait(lambda: not stack.manager.states["D2"].is_connected, 5)
    result = await stack.missions.abort(FakeSession(), mission, PRINCIPAL, reason="test")
    by_drone = {r.drone_id: r for r in result.results}
    assert by_drone["D1"].ok and by_drone["D1"].requested == "RTL"
    # D3 never left its pad: already safe, nothing sent.
    assert by_drone["D3"].ok and by_drone["D3"].state == "ALREADY_SAFE"
    assert not by_drone["D2"].ok
    assert mission.state is MissionState.PARTIAL_ABORT_FAILURE
    # D1 really returned; D2 (link lost) is still flying its plan
    assert stack.sims["D1"].mode == MODES["RTL"] and not stack.sims["D3"].armed
    assert stack.sims["D2"].mode == MODES["AUTO"]
    # nothing from D2 leaked into the others
    assert stack.manager.states["D1"].identity.system_id == 1
    assert stack.manager.states["D3"].identity.system_id == 3


class _Rereading(FakeSession):
    """The operator's own session: after a wait it reads the mission again."""

    async def refresh(self, _row: Any) -> None:
        pass


async def _order(stack: Stack, mission: Any, order: str) -> tuple[Any, float]:
    began = asyncio.get_running_loop().time()
    result = await (stack.missions.abort(_Rereading(), mission, PRINCIPAL, reason="test")
                    if order == "abort"
                    else stack.missions.rtl_all(_Rereading(), mission, PRINCIPAL))
    return result, asyncio.get_running_loop().time() - began


@pytest.mark.parametrize("order", ["abort", "recall"])
async def test_an_order_during_the_climb_does_not_wait_for_it(stack: Stack, order) -> None:
    stack.missions.bind_search(SearchNearHome([FakeSector("S1", "D1"), FakeSector("S2", "D2")]))
    for s in stack.sims.values():
        s.climb = 1.0  # 30 s to the search height
    mission = _mission()
    start = asyncio.create_task(stack.missions.start(FakeSession(), mission, PRINCIPAL))
    # Stage 1A: one climbs at a time (D1 first: equal plans, id tie-break);
    # D2 waits disarmed on its pad, D3, the delivery aircraft, stays down.
    assert await _wait(lambda: stack.manager.states["D1"].in_air.value is True)
    assert stack.missions.launch_area.holder.drone_id == "D1"
    result, took = await _order(stack, mission, order)
    started, _ = await start
    assert took < 3, "nobody waits for the climb"
    by_drone = {r.drone_id: r for r in result.results}
    assert result.all_ok and by_drone["D1"].requested == "RTL"
    for waiting in ("D2", "D3"):
        assert by_drone[waiting].state == "ALREADY_SAFE", waiting
        assert not stack.sims[waiting].armed and stack.sims[waiting].rel_alt == 0.0
    assert "Abort/Recall" in (started.detail or "")
    assert stack.sims["D1"].mode == MODES["RTL"], "no search was started"
    # The climb was cut short, never verified: the area is not handed on.
    holder = stack.missions.launch_area.holder
    assert holder is not None and holder.drone_id == "D1"
    assert str(holder.phase) == "CLEARANCE_PENDING"
    assert mission.state is (MissionState.ABORTED if order == "abort" else MissionState.RTL)
    assert not stack.missions._stop(mission.id).ordered


@pytest.mark.parametrize("order", ["abort", "recall"])
async def test_an_order_during_the_upload_leaves_everyone_on_the_ground(
        stack: Stack, monkeypatch: pytest.MonkeyPatch, order) -> None:
    """It used to wait for the whole start -- and was then refused, in the air."""
    sending = asyncio.Event()

    async def never_accepted(*_a: Any, **_k: Any) -> Any:
        sending.set()
        await asyncio.Event().wait()

    for d in stack.sims:
        monkeypatch.setattr(stack.manager.require_adapter(d), "upload_geofence", never_accepted)
    mission = _mission()
    start = asyncio.create_task(stack.missions.start(FakeSession(), mission, PRINCIPAL))
    await asyncio.wait_for(sending.wait(), 10)
    result, took = await _order(stack, mission, order)
    await start
    assert took < 3 and mission.state is MissionState.READY
    assert "nothing was armed" in result.detail
    assert not any(s.armed for s in stack.sims.values())


async def test_abort_sends_home_an_aircraft_that_will_not_disarm(stack: Stack) -> None:
    """The takeoff was accepted, telemetry still says "on the ground"."""
    assert (await _execute(stack, "D1", CommandType.ARM)).verified
    real, asked = stack.missions._execute_one, []

    async def refuse_disarm(drone_id: str, command: CommandType, *a: Any, **k: Any) -> Any:
        asked.append((drone_id, command))
        if command is CommandType.DISARM:
            from app.services.mission_manager import DroneActionResult
            return DroneActionResult(drone_id, "DISARM", "FAILED", False, False)
        return await real(drone_id, command, *a, **k)

    stack.missions._execute_one = refuse_disarm  # type: ignore[method-assign]
    result = await stack.missions._abort_one(
        "D1", _mission(MissionState.TAKEOFF), PRINCIPAL, None, "run")
    assert asked == [("D1", CommandType.DISARM), ("D1", CommandType.RTL)]
    assert result.requested == "RTL"


def test_takeoff_is_complete_at_the_requested_height_not_at_liftoff() -> None:
    from types import SimpleNamespace

    from app.drone.types import Position
    from app.services.command_service import takeoff_reached

    def state(in_air: bool, alt: float | None) -> Any:
        pos = None if alt is None else Position(11.0, 77.0, alt, 900.0 + alt)
        return SimpleNamespace(in_air=SimpleNamespace(value=in_air),
                               position=SimpleNamespace(value=pos))

    reached = takeoff_reached(30.0)
    assert not reached(state(True, 6.0)), "airborne at 6 m of 30 m is not done"
    assert not reached(state(True, None))
    assert not reached(state(False, 30.0))
    assert reached(state(True, 27.0)) and reached(state(True, 30.4))
    assert takeoff_reached(5.0)(state(True, 4.0)) and not takeoff_reached(5.0)(state(True, 3.9))


# ---------------------------------------------------------------------------
# remediation M-3 / M-4: plans end with a return home; read back after start
# ---------------------------------------------------------------------------
async def test_a_plan_ends_with_rtl_and_a_changed_plan_is_caught_after_start(
        stack: Stack) -> None:
    adapter = stack.manager.require_adapter("D1")
    sim = stack.sims["D1"]
    lat, lon, _ = HOMES[1]
    items = [MissionItemSpec(lat + 0.0003 * i, lon + 0.0002, 30.0, speed_mps=8.0,
                             acceptance_radius_m=2.0) for i in range(1, 4)]
    rtl = adapter_module.M.MAV_CMD_NAV_RETURN_TO_LAUNCH

    plain = await adapter.upload_mission(items)
    assert plain.success and sim.missions[0][-1].command != rtl, "unchanged without the flag"

    result = await adapter.upload_mission(items, return_to_launch=True)
    assert result.success, result.detail
    assert sim.missions[0][-1].command == rtl, "the plan on the vehicle ends with RTL"

    check = await stack.commands.verify_plan_on_aircraft("D1")
    assert check.success and check.result_code == "PLAN_ON_AIRCRAFT_VERIFIED"

    sim.missions[0] = sim.missions[0][:-1]          # someone else changed the plan
    changed = await stack.commands.verify_plan_on_aircraft("D1")
    assert not changed.success and changed.result_code == "PLAN_CHANGED"
    assert "item count" in (changed.detail or "")

    assert (await adapter.clear_mission()).success
    cleared = await stack.commands.verify_plan_on_aircraft("D1")
    assert not cleared.success and cleared.result_code == "NO_VERIFIED_PLAN"

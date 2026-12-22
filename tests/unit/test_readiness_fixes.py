"""Regression tests for the defects fixed in the pre-bench readiness audit.

Every aircraft here is a FakeDroneAdapter (test double). These tests prove the
GCS orchestration and safety logic; they are not PX4 or hardware validation.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.enums import CommandType, MissionState, OperatorRole
from app.core.security import TokenPrincipal
from app.drone.types import CommandResult, GeofencePolygonSpec, MissionItemSpec
from app.models.mission import Mission
from app.services.command_service import CommandService
from app.services.fleet_manager import FleetManager
from app.services.mission_manager import MissionManager
from app.services.preflight import PreflightReport
from app.services.safety_engine import SafetyEngine
from tests.fakes import FakeAdapterRegistry

PRINCIPAL = TokenPrincipal(
    operator_id=uuid.uuid4(), username="test-op", role=OperatorRole.OPERATOR,
    token_id="t", expires_at=datetime(2099, 1, 1, tzinfo=UTC),
)


class FakeSession:
    """Accepts ORM writes; the unit-test process has no database."""

    def add(self, _row: Any) -> None:
        pass

    async def flush(self) -> None:
        pass

    # Mission start commits at each durable checkpoint (D3 remediation).
    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class ReadyPreflight:
    async def run(self, session: Any, mission: Mission, drone_ids: list[str]) -> PreflightReport:
        return PreflightReport(mission_id=mission.id)


class FenceStub:
    """A mission fence that exists and uploads; no database needed."""

    def upload_specs(self, mission_id: Any) -> list[GeofencePolygonSpec]:
        return [GeofencePolygonSpec(points=[(11.0, 77.0), (11.0, 77.1), (11.1, 77.1)],
                                    inclusion=True)]

    async def load_for_mission(self, session: Any, mission_id: Any) -> None:
        return None

    def clear_mission(self, mission_id: Any) -> None:
        return None

    def has_fences(self, mission_id: Any) -> bool:
        return True


@dataclass
class FakeSector:
    sector_code: str
    drone_id: str
    id: uuid.UUID = field(default_factory=uuid.uuid4)


class SearchStub:
    def __init__(self, sectors: list[FakeSector]) -> None:
        self.sectors = sectors
        self.started: list[str] = []
        self.recorded: dict[str, int] = {}

    async def startable_sectors(self, session: Any, mission_id: Any, drone_ids: list[str]):
        return [s for s in self.sectors if s.drone_id in drone_ids]

    async def mission_items(self, session: Any, sector: FakeSector):
        items = [MissionItemSpec(latitude=11.05, longitude=77.05 + i * 1e-4,
                                 relative_altitude_m=30.0, speed_mps=5.0,
                                 acceptance_radius_m=3.0) for i in range(4)]
        return sector.drone_id, items

    async def record_upload(self, session: Any, sector: FakeSector, count: int) -> None:
        self.recorded[sector.sector_code] = count

    async def mark_started(self, session: Any, sector: FakeSector, drone_id: str) -> None:
        self.started.append(drone_id)


def _mission(state: MissionState = MissionState.READY) -> Mission:
    return Mission(
        id=uuid.uuid4(), name="test", state=state, search_altitude_m=30.0,
        delivery_altitude_m=20.0, max_duration_s=1200,
    )


@pytest.fixture
def manager(live_fleet: FleetManager, command_service: CommandService,
            safety_engine: SafetyEngine, events_service, bus, settings) -> MissionManager:
    m = MissionManager(live_fleet, command_service, ReadyPreflight(), FenceStub(),
                       safety_engine, events_service, bus, settings)

    async def drone_ids(session: Any, mission_id: Any) -> list[str]:
        return ["D1", "D2", "D3"]

    m.mission_drone_ids = drone_ids  # type: ignore[method-assign]
    return m


def _log(adapters: FakeAdapterRegistry, drone_id: str) -> list[str]:
    return [name for name, _ in adapters.get(drone_id).command_log if name != "GOTO_TARGET"]


# ---------------------------------------------------------------------------
# One-click start
# ---------------------------------------------------------------------------
async def test_one_click_start_runs_fence_plan_arm_takeoff_search(manager, adapters) -> None:
    search = SearchStub([FakeSector("S1", "D1"), FakeSector("S2", "D2")])
    manager.bind_search(search)
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.SEARCHING, result.detail
    assert result.all_ok
    for scout in ("D1", "D2"):
        assert _log(adapters, scout) == [
            "UPLOAD_GEOFENCE", "UPLOAD_MISSION", "ARM", "TAKEOFF", "START_MISSION",
            "VERIFY_MISSION",  # M-3: the started plan is read back
        ]
    # The delivery aircraft gets the fence, then waits on its pad, disarmed,
    # until it is given a delivery (G4.1).
    assert _log(adapters, "D3") == ["UPLOAD_GEOFENCE"]
    assert adapters.get("D3").is_armed is False
    assert "D3 on the ground until given a delivery" in result.detail
    assert sorted(search.started) == ["D1", "D2"]
    assert search.recorded == {"S1": 4, "S2": 4}


async def test_a_scout_whose_plan_reads_back_changed_is_not_counted_as_searching(
        manager, adapters) -> None:
    search = SearchStub([FakeSector("S1", "D1"), FakeSector("S2", "D2")])
    manager.bind_search(search)
    adapters.get("D2").verify_plan_result = CommandResult.rejected(
        "PLAN_CHANGED", "synthetic: a different plan is on the aircraft")
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.SEARCHING
    assert search.started == ["D1"], "D2's sector is not marked as being searched"
    assert "D2" in result.detail and "could not be read back" in result.detail


async def test_refused_geofence_stops_the_start_before_anything_arms(manager, adapters) -> None:
    manager.bind_search(SearchStub([FakeSector("S1", "D1")]))
    adapters.get("D2").reject_commands.add("UPLOAD_GEOFENCE")
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.READY
    assert "geofence" in (result.detail or "") and "Nothing was armed" in (result.detail or "")
    for drone in ("D1", "D2", "D3"):
        assert "ARM" not in _log(adapters, drone)
        assert adapters.get(drone).is_armed is False


async def test_refused_search_plan_stops_the_start_before_anything_arms(manager, adapters) -> None:
    manager.bind_search(SearchStub([FakeSector("S1", "D1"), FakeSector("S2", "D2")]))
    adapters.get("D1").reject_commands.add("UPLOAD_MISSION")
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.READY
    assert "search plan" in (result.detail or "")
    assert all("ARM" not in _log(adapters, d) for d in ("D1", "D2", "D3"))


async def test_no_confirmed_search_holds_the_mission_in_takeoff(manager, adapters) -> None:
    manager.bind_search(SearchStub([FakeSector("S1", "D1"), FakeSector("S2", "D2")]))
    for scout in ("D1", "D2"):
        adapters.get(scout).reject_commands.add("START_MISSION")
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.TAKEOFF
    assert "did not confirm a search" in (result.detail or "")


async def test_partial_search_start_is_reported_not_hidden(manager, adapters) -> None:
    search = SearchStub([FakeSector("S1", "D1"), FakeSector("S2", "D2")])
    manager.bind_search(search)
    adapters.get("D2").reject_commands.add("START_MISSION")
    mission = _mission()

    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)

    assert mission.state is MissionState.SEARCHING
    assert not result.all_ok
    assert "NOT confirmed for D2" in (result.detail or "")
    assert search.started == ["D1"]


async def test_acknowledged_but_unobserved_start_is_not_searching(manager, adapters) -> None:
    """PX4 says ACCEPTED but the aircraft never enters MISSION mode."""
    manager.bind_search(SearchStub([FakeSector("S1", "D1")]))
    mission = _mission()

    async def start_without_effect() -> Any:
        from app.drone.types import CommandResult
        adapters.get("D1").command_log.append(("START_MISSION", datetime.now(UTC)))
        return CommandResult.ok("START_MISSION_ACCEPTED")

    adapters.get("D1").start_mission = start_without_effect  # type: ignore[method-assign]
    result, _ = await manager.start(FakeSession(), mission, PRINCIPAL)
    assert mission.state is MissionState.TAKEOFF
    assert not result.all_ok


# ---------------------------------------------------------------------------
# Repeat workflows must send fresh commands
# ---------------------------------------------------------------------------
@pytest.fixture
def replaying_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Give CommandService an in-memory idempotency store, as the DB would."""
    store: dict[str, Any] = {}

    async def find(self: CommandService, key: str) -> Any:
        return store.get(key)

    original = CommandService.execute

    async def execute(self: CommandService, **kwargs: Any) -> Any:
        outcome = await original(self, **kwargs)
        key = kwargs.get("idempotency_key")
        if key and not outcome.idempotent_replay:
            store[key] = type("Row", (), {
                "id": uuid.uuid4(), "state": outcome.state,
                "acknowledged_at": datetime.now(UTC) if outcome.acknowledged else None,
                "verified": outcome.verified, "acknowledgement": {"result_code": "X"},
                "requested_at": datetime.now(UTC), "completed_at": datetime.now(UTC),
            })()
        return outcome

    monkeypatch.setattr(CommandService, "_find_existing", find)
    monkeypatch.setattr(CommandService, "execute", execute)
    return store


async def test_second_rtl_all_sends_rtl_again(manager, adapters, replaying_store) -> None:
    mission = _mission(MissionState.SEARCHING)
    for d in ("D1", "D2", "D3"):
        adapters.get(d).is_armed = True
        adapters.get(d).airborne = True
    await asyncio.sleep(0.1)

    await manager.rtl_all(FakeSession(), mission, PRINCIPAL)
    for d in ("D1", "D2", "D3"):  # someone switched modes in between
        adapters.get(d).current_flight_mode = "HOLD"
    await asyncio.sleep(0.1)
    second = await manager.rtl_all(FakeSession(), mission, PRINCIPAL)

    for d in ("D1", "D2", "D3"):
        assert _log(adapters, d).count("RTL") == 2, d
    assert all(not r.detail or "Replay" not in r.detail for r in second.results)


async def test_second_pause_in_a_mission_reaches_the_aircraft(
    manager, adapters, replaying_store
) -> None:
    mission = _mission(MissionState.SEARCHING)
    for d in ("D1", "D2", "D3"):
        adapters.get(d).is_armed = True
        adapters.get(d).airborne = True
    await asyncio.sleep(0.1)

    await manager.pause(FakeSession(), mission, PRINCIPAL)
    await manager.resume(FakeSession(), mission, PRINCIPAL)
    await manager.pause(FakeSession(), mission, PRINCIPAL)
    assert _log(adapters, "D1").count("PAUSE_MISSION") == 2
    assert mission.state is MissionState.PAUSED


async def test_partial_pause_names_the_aircraft_that_did_not_pause(manager, adapters) -> None:
    mission = _mission(MissionState.SEARCHING)
    adapters.get("D2").reject_commands.add("PAUSE_MISSION")
    for d in ("D1", "D2", "D3"):
        adapters.get(d).is_armed = True
        adapters.get(d).airborne = True
    await asyncio.sleep(0.1)
    result = await manager.pause(FakeSession(), mission, PRINCIPAL)
    assert "Pause NOT confirmed for D2" in (result.detail or "")


# ---------------------------------------------------------------------------
# Abort: unknown in-air state is airborne
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("in_air", "armed", "expected"),
    [(True, True, CommandType.RTL), (None, True, CommandType.RTL),
     (None, None, CommandType.RTL), (False, True, CommandType.DISARM),
     (False, None, CommandType.DISARM)],
)
async def test_abort_disarms_only_aircraft_known_to_be_on_the_ground(
    manager, live_fleet, in_air, armed, expected
) -> None:
    sent: list[CommandType] = []

    async def capture(drone_id, command_type, *a, **k):  # noqa: ANN001
        sent.append(command_type)
        from app.services.mission_manager import DroneActionResult
        return DroneActionResult(drone_id, str(command_type), "COMPLETED", True, True)

    manager._execute_one = capture  # type: ignore[method-assign]
    state = live_fleet.state("D1")
    adapter_streams_off = state  # values are overwritten below, then read immediately
    for name, value in (("in_air", in_air), ("armed", armed)):
        field_ = getattr(adapter_streams_off, name)
        field_.clear()
        if value is not None:
            field_.set(value)
    await manager._abort_one("D1", _mission(MissionState.SEARCHING), PRINCIPAL, None, "run")
    assert sent == [expected]


# ---------------------------------------------------------------------------
# Safety engine: uncommanded arming and failsafe modes
# ---------------------------------------------------------------------------
def _codes(conditions) -> set[tuple[str, str | None]]:  # noqa: ANN001
    return {(c.code, c.drone_id) for c in conditions}


async def test_arming_without_a_gcs_command_is_alerted(
    safety_engine: SafetyEngine, adapters
) -> None:
    adapters.get("D2").is_armed = True  # armed by RC / another GCS
    await asyncio.sleep(0.1)
    codes = _codes(await safety_engine.evaluate_once())
    assert ("UNCOMMANDED_ARMING", "D2") in codes
    assert ("UNCOMMANDED_ARMING", "D1") not in codes


async def test_gcs_arming_is_not_alerted_and_disarm_resets(
    safety_engine: SafetyEngine, command_service: CommandService, adapters, live_fleet
) -> None:
    await command_service.execute(drone_id="D1", command_type=CommandType.ARM,
                                  principal=PRINCIPAL)
    assert ("UNCOMMANDED_ARMING", "D1") not in _codes(await safety_engine.evaluate_once())

    adapters.get("D1").is_armed = False
    await asyncio.sleep(0.1)
    assert live_fleet.state("D1").gcs_arm_commanded_at is None
    adapters.get("D1").is_armed = True  # re-armed, but not by us
    await asyncio.sleep(0.1)
    assert ("UNCOMMANDED_ARMING", "D1") in _codes(await safety_engine.evaluate_once())


async def test_commanded_rtl_is_not_reported_as_a_failsafe(
    safety_engine: SafetyEngine, command_service: CommandService, adapters
) -> None:
    adapters.get("D1").is_armed = True
    adapters.get("D1").airborne = True
    await asyncio.sleep(0.1)
    outcome = await command_service.execute(drone_id="D1", command_type=CommandType.RTL,
                                            principal=PRINCIPAL)
    assert outcome.verified
    # Long after the command finished, the RTL is still ours.
    assert ("AUTOPILOT_FAILSAFE_MODE", "D1") not in _codes(await safety_engine.evaluate_once())


async def test_px4_failsafe_on_the_delivery_aircraft_is_alerted(
    safety_engine: SafetyEngine, adapters, live_fleet
) -> None:
    live_fleet.state("D3").delivery_task_id = str(uuid.uuid4())
    adapters.get("D3").current_flight_mode = "RETURN_TO_LAUNCH"  # PX4 chose this
    await asyncio.sleep(0.1)
    assert ("AUTOPILOT_FAILSAFE_MODE", "D3") in _codes(await safety_engine.evaluate_once())

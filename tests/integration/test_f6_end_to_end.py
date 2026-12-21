# ruff: noqa: F811 -- pytest fixtures are imported and used as parameters.
"""Stage F6: from a confirmed survivor to a delivered kit, end to end.

Evidence class: PROTOCOL SIMULATOR + SYNTHETIC DETECTIONS. Real here: the
integration PostgreSQL + PostGIS, the survivor, orchestrator, delivery and
availability services, the journalled dispatch, the command service with its
telemetry verification, the pymavlink adapter, and the plan readback, over
loopback TCP to tests/mavlink_sim.py (not ArduPilot SITL, not hardware). The
execution gate is opened by a test-only override, for these simulators only.
Every row is SYNTHETIC — INTEGRATION ONLY.

Nothing sets telemetry or state by hand between confirmation and delivery.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

import tests.integration.test_d4_failure_handling as d4
from app.api.orchestrator import mission_delivery_progress
from app.core.config import DeliveryFlightConfig, DroneConfig, DroneRole, FleetConfig
from app.core.enums import DeliveryState, GeofenceType, MissionState, SurvivorState, TaskState
from app.drone.manager import DroneConnectionManager
from app.models.mission import Mission, MissionDroneAssignment
from app.realtime.event_bus import EventBus
from app.services.command_service import CommandService
from app.services.delivery_kits import validate_kits
from app.services.event_service import EventService
from app.services.fleet_manager import FleetManager
from app.services.geofence_service import ActiveFence
from app.services.sector_reassignment import SectorReassignmentService
from tests.integration.test_e4_relook import _harness, _state
from tests.integration.test_e5_evidence_chain import _chain
from tests.integration.test_f1_delivery_allocation import KIT_G, _deliveries, _wire
from tests.integration.test_f2_delivery_flight import _record, _task
from tests.integration.test_f3_release import _codes
from tests.integration.test_orchestrator_lifecycle import _mission
from tests.mavlink_sim import SimulatedArduCopter, allow_only_these_simulators
from tests.unit.test_ardupilot_fleet_sim import (  # noqa: F401 - fixtures
    HOMES,
    _fast_timeouts,
    settings,
)
from tests.unit.test_sector_reassignment import Fence, MemoryStore

pytestmark = pytest.mark.integration

LAT, LON = 11.0424, 77.0615          # SYNTHETIC survivor, within 80 m of every home
FENCE = [(11.03, 77.05), (11.03, 77.08), (11.06, 77.08), (11.06, 77.05), (11.03, 77.05)]


@pytest.fixture
def sims(monkeypatch):
    out = {f"D{i}": SimulatedArduCopter(i, home=HOMES[i], speed_mps=25.0) for i in (1, 2, 3)}
    for d in ("D2", "D3"):
        out[d].params["GRIP_ENABLE"] = 1.0
    for s in out.values():
        s.start()
    allow_only_these_simulators(monkeypatch, out)
    yield out
    for s in out.values():
        assert "PARAM_SET" not in s.received, "the GCS never writes a parameter"
        s.stop()


@pytest.fixture
async def world(engine, wired_database, monkeypatch, settings, sims):
    bus = EventBus()
    config = FleetConfig(drones=[
        DroneConfig(drone_id=d, system_id=s.system_id, connection_endpoint=s.endpoint,
                    commands="sitl", role=DroneRole.SCOUT if d == "D1" else DroneRole.DELIVERY,
                    payload_capacity_g=None if d == "D1" else 1000)
        for d, s in sims.items()])
    manager = DroneConnectionManager(config, settings.connection, settings.telemetry_rates, bus)
    await manager.start()
    fleet = FleetManager(manager, config, settings)
    commands = CommandService(fleet, EventService(bus), bus, settings)
    # TEST-ONLY: the production gate refuses every command in this build.
    commands.require_execution_authorization = lambda *_: None  # type: ignore[method-assign]
    monkeypatch.setattr(d4, "_Fleet", lambda: fleet)
    h = _harness(engine, commands=commands, fence=FENCE)
    availability = SectorReassignmentService(fleet, None, Fence(), MemoryStore(), bus, settings,
                                             None)
    h.orch_kwargs.update(
        availability=lambda d: availability.tracker(d).state,
        airspace=availability.airspace_check,
        delivery_flight=DeliveryFlightConfig(hold_s=10.0, release_margin_s=2.0))
    h.availability = availability
    h.deliveries = _deliveries(h)
    _wire(h)
    try:
        assert await _until(lambda: all(
            s.identity_verified and s.position.value and s.in_air.value is False
            and s.autopilot_config for s in manager.states.values()), 20)
        yield h
    finally:
        await manager.stop()


async def _until(predicate, timeout_s):
    end = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


async def _searching(h, kits):
    """A mission in flight whose pre-Start checklist listed ``kits``."""
    async with h.factory() as s, s.begin():
        await h.fleet.sync_registry(s)
        m = await _mission(s, MissionState.SEARCHING)
        m.started_at, m.max_duration_s = datetime.now(UTC), 3600
        m.search_altitude_m, m.delivery_altitude_m = 30.0, 25.0
        for d in ("D1", "D2", "D3"):
            s.add(MissionDroneAssignment(mission_id=m.id, drone_uuid=h.fleet.drone_uuid(d),
                                         assigned_role=str(h.fleet.state(d).role)))
        mid = m.id
        await h.events.record(
            event_type="MISSION_PLAN_APPROVED", message="SYNTHETIC approval", mission_id=mid,
            session=s, data={"kits": validate_kits(h.fleet, ["D1", "D2", "D3"], kits, KIT_G)})
    h.geofence._fences[str(mid)] = [ActiveFence(
        uuid.uuid4(), "SYNTHETIC — INTEGRATION ONLY", GeofenceType.INCLUSION,
        polygon=FENCE, max_altitude_m=120.0)]
    return mid


async def _seen_by_two(h, mid):
    for drone in ("D1", "D2"):
        async with h.factory() as s, s.begin():
            result = await h.manager.ingest_detection(
                s, mission_id=mid, drone_id=drone,
                external_detection_id=f"SYNTHETIC-{drone}-{uuid.uuid4().hex[:8]}",
                detected_at=datetime.now(UTC), latitude=LAT, longitude=LON, confidence=0.9,
                estimated_accuracy_m=6.0,
                payload={"event": {"schema_version": "2", "tracking_id": f"{drone}-T000001",
                                   "track_frames": 4, "track_best_confidence": 0.9,
                                   "label": "SYNTHETIC — INTEGRATION ONLY"}})
            sid = result.survivor.id
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY, "confirmed by two sightings"
    return sid


async def _run(h, mid, done, timeout_s):
    """The orchestrator and availability loops, faster than in production."""
    end = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < end:
        await h.availability.tick()
        await h.orch.reconcile(mid)
        await h.orch.dispatch_pending(mid)
        if await done():
            return
        await asyncio.sleep(0.2)
    task = await _task(h, mid)
    pytest.fail(f"not reached: {task.state} {task.blocked_reason} {await _codes(h, mid)}")


def _grips(sim):
    return [p for c, p in sim.commands if c == mav.MAV_CMD_DO_GRIPPER]


async def test_a_confirmed_survivor_is_delivered_a_kit_and_the_aircraft_comes_home(
        world, sims) -> None:
    h = world
    mid = await _searching(h, ["D3"])
    sid = await _seen_by_two(h, mid)

    async def delivered():
        return await _state(h, sid) is SurvivorState.DELIVERED

    await _run(h, mid, delivered, 60)
    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.DELIVERED
    assert len(_grips(sims["D3"])) == 1 and not sims["D3"].gripper_closed

    # The simulator's own truth agrees with what the GCS recorded.
    lat, lon, height = sims["D3"].released_at
    assert abs(lat - LAT) * 111_195 < 3.0 and abs(lon - LON) * 109_000 < 3.0
    assert abs(height - 10.0) <= 2.0

    chain = await _chain(h, sid)
    [shown] = chain["deliveries"]
    assert shown["stage"] == "DELIVERED" and shown["kits_used"] == 1
    [flight] = shown["attempts"]
    assert flight["drone_id"] == "D3" and flight["outcome"] == "DELIVERED"
    assert flight["aircraft_to_drop_point_m"] < 3.0 and flight["estimate_accuracy_m"] is not None

    assert await _until(lambda: not sims["D3"].armed, 30), "home and disarmed on its own"
    assert not sims["D1"].armed and not sims["D2"].armed, "nobody else moved"


async def test_an_unanswered_release_is_followed_by_a_second_kit_once_the_first_is_home(
        world, sims) -> None:
    h = world
    for s in sims.values():  # whichever goes first never answers
        s.faults.ignore_commands.add(mav.MAV_CMD_DO_GRIPPER)
    mid = await _searching(h, ["D2", "D3"])
    sid = await _seen_by_two(h, mid)

    async def second_kit_wanted():
        return "DELIVERY_SECOND_KIT" in await _codes(h, mid)

    await _run(h, mid, second_kit_wanted, 60)
    [first] = [d for d in ("D2", "D3") if _grips(sims[d])]
    second = "D3" if first == "D2" else "D2"
    # One command, re-sent by the link layer for want of an answer (MAVLink
    # retransmission, over well before the hold is), and never again after.
    sent = len(_grips(sims[first]))
    assert 1 <= sent <= 3
    assert not sims[second].armed, "waits while the first is still in the air"
    sims[second].faults.ignore_commands.clear()
    seen = SimpleNamespace(together=False)

    async def delivered():
        seen.together |= sims["D2"].armed and sims["D3"].armed
        return await _state(h, sid) is SurvivorState.DELIVERED

    await _run(h, mid, delivered, 90)
    assert not seen.together, "never both in the air at the one delivery altitude"
    assert len(_grips(sims[first])) == sent, "the unanswered release was never repeated"
    assert len(_grips(sims[second])) == 1
    async with h.factory() as s:  # what Live Ops shows, through the API's own route
        shown = await mission_delivery_progress(
            mid, None, SimpleNamespace(missions=h.orch._missions, orchestrator=h.orch), s)
    [view] = shown.deliveries
    assert [a.outcome for a in view.attempts] == ["RELEASE_OUTCOME_UNKNOWN", "DELIVERED"]
    assert view.kits_used == 2 and view.last_decision is not None
    assert {k.kit for k in shown.kits.aircraft} == {"USED"}
    assert shown.orchestrator_live is False, "no loop runs in this process"
    assert (await _mission_state(h, mid)) is MissionState.SEARCHING


async def _mission_state(h, mid):
    async with h.factory() as s:
        return (await s.get(Mission, mid)).state

"""Stage F1: a confirmed survivor's kit delivery is allocated by the
orchestrator, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database (the conftest refuses nidar_gcs_test, the bench and production).
Every row is SYNTHETIC — INTEGRATION ONLY. No aircraft, link or command is
involved: F1 allocates; dispatch, release and evidence are F2-F4.

What is proven: the only kit evidence is the pre-Start checklist recorded with
the plan approval; D2 gives the delivery to a free delivery aircraft that
carries a kit and records why; the delivery record is created with it and
closed when the work leaves the aircraft; one kit per sortie; and nothing but
the orchestrator changes a delivery it owns.
"""

from __future__ import annotations

import dataclasses
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.config import SafetyThresholds
from app.core.energy import CalibrationRecord, EnergyModelConfig
from app.core.enums import (
    DeliveryConfirmationSource,
    DeliveryState,
    SurvivorState,
    TaskState,
    TaskType,
)
from app.core.exceptions import ConflictError
from app.models.delivery import DeliveryTask
from app.models.mission import Mission
from app.models.mission_task import MissionTask
from app.models.survivor import Survivor
from app.services.delivery_confirmation import ConfirmationRegistry
from app.services.delivery_kits import kit_evidence, validate_kits
from app.services.delivery_manager import DeliveryManager
from tests.integration.test_d4_failure_handling import _fly, _restart
from tests.integration.test_e4_relook import _detect, _flying_mission, _harness, _state
from tests.integration.test_orchestrator_lifecycle import _decisions, _drone

pytestmark = pytest.mark.integration

KIT_G = 800  # SYNTHETIC kit mass


def _deliveries(h, energy=None) -> DeliveryManager:
    energy = energy or EnergyModelConfig(calibration=CalibrationRecord(
        calibrated=True, calibrated_on=date(2026, 12, 21), calibrated_by="SYNTHETIC test",
        airframe="SYNTHETIC", method="SYNTHETIC — INTEGRATION ONLY", sample_count=1))
    registry = ConfirmationRegistry(DeliveryConfirmationSource.PAYLOAD_MECHANISM)
    return DeliveryManager(h.fleet, None, h.manager, h.geofence, h.events,  # type: ignore[arg-type]
                           registry, h.bus,
                           SimpleNamespace(safety=SafetyThresholds()),  # type: ignore[arg-type]
                           energy_model=energy)


async def _world(engine, *, delivery_aircraft=("SYN-D1",)):
    h = _harness(engine, commands=None)
    mid = await _flying_mission(h)
    async with h.factory() as s, s.begin():
        m = await s.get(Mission, mid)
        for d in delivery_aircraft:
            await _drone(h, s, d, scout=False, member_of=[m], position=(10.0, 70.0))
    # The delivery aircraft launched with the start (holding at home).
    for d in delivery_aircraft:
        _fly(h, d, mode="GUIDED")
    h.deliveries = _deliveries(h)
    _wire(h)
    return h, mid


def _wire(h):
    _restart(h)
    h.orch.deliveries = h.deliveries
    # Synthetic: stands in for a calibrated energy model (none on this bench).
    calibrated = dataclasses.replace(h.assignment._policy_factory(), energy_calibrated=True)
    h.assignment._policy_factory = lambda: calibrated


def _gripper(h, drone, value=1.0):
    """What the read-only parameter inspection reported (F5)."""
    h.fleet.states[drone].autopilot_config = {
        "items": [{"param": "GRIP_ENABLE", "value": value},
                  # Returns at its current altitude.
                  {"param": "RTL_ALT", "value": 0.0},
                  {"param": "RTL_CLIMB_MIN", "value": 0.0}]}


async def _approve(h, mid, kits=("SYN-D1",), mass=KIT_G):
    """The pre-Start checklist, recorded with the approval as the API does."""
    for drone in kits:
        _gripper(h, drone)
    async with h.factory() as s, s.begin():
        members = ["SYN-S1", "SYN-S2", "SYN-S3", "SYN-D1", "SYN-D2"]
        await h.events.record(
            event_type="MISSION_PLAN_APPROVED", message="SYNTHETIC approval",
            mission_id=mid, session=s,
            data={"kits": validate_kits(h.fleet, members, list(kits), mass),
                  "execution_authorized": False})


async def _confirmed_survivor(h, mid, dlat=0.0):
    sid = await _detect(h, mid, "SYN-S1", track=f"SYN-S1-T{int(dlat * 1e6):06d}", dlat=dlat)
    await _detect(h, mid, "SYN-S2", track=f"SYN-S2-T{int(dlat * 1e6):06d}", dlat=dlat)
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    return sid


async def _delivery_tasks(h, mid):
    async with h.factory() as s:
        return list((await s.execute(select(MissionTask).where(
            MissionTask.mission_id == mid,
            MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT)
            .order_by(MissionTask.created_at))).scalars().all())


async def _record(h, record_id):
    async with h.factory() as s:
        return await s.get(DeliveryTask, record_id)


def _codes(decisions):
    return [d["evidence"].get("code") for d in decisions]


# ---------------------------------------------------------------------------
async def test_a_confirmed_survivor_gets_a_kit_from_an_aircraft_that_carries_one(engine) -> None:
    h, mid = await _world(engine)
    await _approve(h, mid)
    sid = await _confirmed_survivor(h, mid)

    await h.orch.reconcile(mid)

    [task] = await _delivery_tasks(h, mid)
    assert task.state is TaskState.ASSIGNED
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D1"], "a scout never takes a kit"
    record = await _record(h, task.delivery_task_id)
    assert record.state is DeliveryState.ASSIGNED and record.survivor_id == sid
    assert record.payload_mass_g == KIT_G
    assert record.safety_evaluation["source"] == "D2_ELIGIBILITY"
    assert await _state(h, sid) is SurvivorState.ASSIGNED
    info = task.evidence["delivery"]
    assert info["state"] == "ALLOCATED" and info["task_code"] == record.task_code
    kits = None
    async with h.factory() as s:
        kits = await kit_evidence(s, mid)
    assert info["kit_approval_id"] == str(kits.approval_id)
    codes = _codes(await _decisions(h, mid))
    assert "DELIVERY_REQUIRED" in codes and "DELIVERY_ASSIGNED" in codes
    assert "DELIVERY_ALLOCATION_NOT_IMPLEMENTED" not in codes


async def test_without_the_kit_checklist_the_delivery_waits_and_says_why(engine) -> None:
    h, mid = await _world(engine)
    sid = await _confirmed_survivor(h, mid)

    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)

    [task] = await _delivery_tasks(h, mid)
    assert task.state is TaskState.PENDING and task.delivery_task_id is None
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    waits = [d for d in await _decisions(h, mid)
             if d["evidence"].get("code") == "DELIVERY_WAITING_FOR_AIRCRAFT"]
    assert len(waits) == 1, "recorded once, not every pass"
    blockers = {b for r in waits[0]["evidence"]["rejected"] if r["aircraft_id"] == "SYN-D1"
                for b in r["blockers"]}
    assert "PAYLOAD_LOADED_UNKNOWN" in blockers


async def test_one_kit_per_sortie(engine) -> None:
    h, mid = await _world(engine)
    await _approve(h, mid)
    first = await _confirmed_survivor(h, mid)
    second = await _confirmed_survivor(h, mid, dlat=0.0004)  # ~45 m away: a second person

    await h.orch.reconcile(mid)
    tasks = {t.survivor_id: t for t in await _delivery_tasks(h, mid)}
    assert tasks[first].state is TaskState.ASSIGNED, "first confirmed, first served"
    assert tasks[second].state is TaskState.PENDING, "the one aircraft is busy"

    # The first delivery completes (F2-F4 will get it there): its kit is spent.
    async with h.factory() as s, s.begin():
        t = await s.get(MissionTask, tasks[first].id)
        await h.tasks.transition(s, t, TaskState.IN_PROGRESS, reason="SYNTHETIC flown")
        await h.tasks.transition(s, t, TaskState.COMPLETED, reason="SYNTHETIC delivered")
    await h.orch.reconcile(mid)

    tasks = {t.survivor_id: t for t in await _delivery_tasks(h, mid)}
    assert tasks[second].state is TaskState.PENDING, "no kit left aboard SYN-D1"
    async with h.factory() as s:
        assert (await kit_evidence(s, mid)).available == ()


async def test_work_that_leaves_the_aircraft_closes_its_delivery_record(engine) -> None:
    h, mid = await _world(engine)
    await _approve(h, mid)
    sid = await _confirmed_survivor(h, mid)
    await h.orch.reconcile(mid)
    [task] = await _delivery_tasks(h, mid)
    record_id = task.delivery_task_id

    h.states["SYN-D1"] = "UNAVAILABLE"  # confirmed out of service
    await h.orch.reconcile(mid)

    [task] = await _delivery_tasks(h, mid)
    assert task.state in (TaskState.REASSIGNED, TaskState.PENDING), task.state
    assert task.delivery_task_id is None
    assert task.evidence["delivery"]["state"] == "CLOSED"
    record = await _record(h, record_id)
    assert record.state is DeliveryState.CANCELLED
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY, "back in the queue"


async def test_nothing_but_the_orchestrator_changes_a_delivery_it_owns(engine) -> None:
    h, mid = await _world(engine)
    await _approve(h, mid)
    sid = await _confirmed_survivor(h, mid)
    await h.orch.reconcile(mid)
    [task] = await _delivery_tasks(h, mid)

    async with h.factory() as s:
        mission = await s.get(Mission, mid)
        survivor = await s.get(Survivor, sid)
        record = await s.get(DeliveryTask, task.delivery_task_id)
        with pytest.raises(ConflictError) as created:
            await h.deliveries.create_task(s, mission, survivor)
        assert created.value.code == "ORCHESTRATION_OWNS_DELIVERY"
        with pytest.raises(ConflictError) as assigned:
            await h.deliveries.assign(s, record, "SYN-D1")
        assert assigned.value.code == "ORCHESTRATION_OWNS_DELIVERY"
        await s.rollback()


async def test_the_checklist_refuses_an_aircraft_that_cannot_carry_the_kit(engine) -> None:
    h, mid = await _world(engine)
    members = ["SYN-S1", "SYN-D1"]
    with pytest.raises(ConflictError) as scout:
        validate_kits(h.fleet, members, ["SYN-S1"], KIT_G)
    assert scout.value.details["problems"][0]["reason"] == "no payload capacity configured"
    with pytest.raises(ConflictError) as heavy:
        validate_kits(h.fleet, members, ["SYN-D1"], 5000)
    assert "exceeds capacity" in heavy.value.details["problems"][0]["reason"]
    with pytest.raises(ConflictError):
        validate_kits(h.fleet, members, ["SYN-D1"], None)
    with pytest.raises(ConflictError):
        validate_kits(h.fleet, members, ["SYN-D9"], KIT_G)

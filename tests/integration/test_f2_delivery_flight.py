"""Stage F2: the delivery flight, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database. Every row is SYNTHETIC — INTEGRATION ONLY. Two command stand-ins,
neither with a link: ``_GatedCommands`` (the production execution-gate
refusal: nothing is ever sent) and ``_SyntheticCommands`` (records what
*would* be sent, to exercise the journalled dispatch). Telemetry is set by
hand, as the D4 and E4 suites do.

What is proven: the delivery plan is transit -> drop (hold) -> climb -> RTL
over the survivor's estimate, sent only through the gated, journalled
dispatch and read back after start; it counts as flown only on telemetry
after the acknowledgement; AT_TARGET needs a fresh position inside the
arrival radius and height band at the drop item; if the hold ends with no
release, the delivery FAILS with the kit still aboard and the aircraft
returning; a plan outside the fence is never sent.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from app.core.enums import DeliveryState, SurvivorState, TaskState, TaskType
from app.drone.types import GpsInfo, Position
from app.models.delivery import DeliveryTask
from app.models.mission import Mission
from app.models.mission_task import MissionTask
from app.services.delivery_kits import kit_evidence
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_d4_failure_handling import _fly, _GatedCommands
from tests.integration.test_e4_relook import SURVIVOR, _harness, _state
from tests.integration.test_f1_delivery_allocation import (
    _approve,
    _confirmed_survivor,
    _deliveries,
    _wire,
)
from tests.integration.test_orchestrator_lifecycle import _decisions, _drone

pytestmark = pytest.mark.integration

TRANSIT_M = 25.0  # SYNTHETIC mission delivery altitude


async def _world(engine, *, commands, fence=None):
    from tests.integration.test_e4_relook import FENCE, SCOUT_AT, _flying_mission

    h = _harness(engine, commands=commands, fence=fence or FENCE)
    mid = await _flying_mission(h)
    async with h.factory() as s, s.begin():
        m = await s.get(Mission, mid)
        m.delivery_altitude_m = TRANSIT_M
        await _drone(h, s, "SYN-D1", scout=False, member_of=[m], position=(10.0, 70.0))
    _fly(h, "SYN-D1", mode="GUIDED")  # launched with the start, holding at home
    _linked(h, "SYN-D1")
    # The searching scout at its search altitude, out on its sector's last lane
    # (as _flying_mission shows it), not over the shared launch area: re-looks
    # are checked against scouts too (Stage 1A).
    _at(h, "SYN-S3", *SCOUT_AT, 30.0)
    h.deliveries = _deliveries(h)
    _wire(h)
    await _approve(h, mid)
    return h, mid


async def _task(h, mid):
    async with h.factory() as s:
        return (await s.execute(select(MissionTask).where(
            MissionTask.mission_id == mid,
            MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT))).scalars().one()


async def _record(h, record_id):
    async with h.factory() as s:
        return await s.get(DeliveryTask, record_id)


def _linked(h, drone):
    """What the live delivery safety check reads: recent contact and a 3D fix."""
    state = h.fleet.states[drone]
    state.last_contact_monotonic = time.monotonic()
    _at(h, drone, 10.0, 70.0, 20.0)


def _at(h, drone, lat, lon, height):
    h.fleet.states[drone].position.set(Position(lat, lon, height, 100.0 + height))
    h.fleet.states[drone].gps.set(GpsInfo(fix_type=3, fix_type_name="3D", satellites=14))


async def _dispatched(h, mid):
    sid = await _confirmed_survivor(h, mid)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    return sid


# ---------------------------------------------------------------------------
async def test_the_delivery_plan_is_sent_through_the_journal_and_read_back(engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands)
    await _dispatched(h, mid)

    uploads = [p for d, c, p in commands.parameters if d == "SYN-D1" and c == "UPLOAD_MISSION"]
    assert len(uploads) == 1, commands.sent
    items = uploads[0]["items"]
    assert uploads[0]["return_to_launch"] is True, "always ends with a return home"
    assert [round(i.relative_altitude_m, 1) for i in items] == [TRANSIT_M, 10.0, TRANSIT_M]
    assert {(round(i.latitude, 6), round(i.longitude, 6)) for i in items} == {
        (round(SURVIVOR[0], 6), round(SURVIVOR[1], 6))}, "over the survivor's estimate"
    assert items[1].loiter_time_s == 60.0, "the bounded hold: the only release window"
    assert "SYN-D1" in commands.readbacks, "the plan is read back after start"
    task = await _task(h, mid)
    assert task.evidence["dispatch"]["state"] == "ACKNOWLEDGED"
    assert task.state is TaskState.ASSIGNED, "not flown until telemetry says so"


async def test_the_flight_is_followed_on_telemetry_and_a_hold_without_release_fails(
        engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands)
    sid = await _dispatched(h, mid)
    task = await _task(h, mid)
    record_id = task.delivery_task_id
    total = task.evidence["dispatch"]["plan_total"]

    _fly(h, "SYN-D1", progress=(0, total))  # AUTO, after the acknowledgement
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.IN_PROGRESS
    assert (await _record(h, record_id)).state is DeliveryState.EN_ROUTE
    assert await _state(h, sid) is SurvivorState.DELIVERY_IN_PROGRESS

    # At the drop item but 20 m off: not at the target.
    _at(h, "SYN-D1", SURVIVOR[0] + 0.00018, SURVIVOR[1], 10.0)
    _fly(h, "SYN-D1", progress=(1, total))
    await h.orch.reconcile(mid)
    assert (await _record(h, record_id)).state is DeliveryState.EN_ROUTE

    # Holding over the survivor at drop height: the release window is open.
    _at(h, "SYN-D1", SURVIVOR[0], SURVIVOR[1], 10.4)
    _fly(h, "SYN-D1", progress=(1, total))
    await h.orch.reconcile(mid)
    record = await _record(h, record_id)
    assert record.state is DeliveryState.AT_TARGET
    arrival = (await _task(h, mid)).evidence["delivery"]["arrival"]
    assert arrival["distance_m"] < 1.0 and arrival["height_error_m"] == pytest.approx(0.4)

    # The hold ends with no release (F3 not built): FAILED, kit still aboard.
    _fly(h, "SYN-D1", progress=(2, total))
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert task.evidence["delivery"]["outcome"] == "HOLD_ENDED_NO_RELEASE"
    assert (await _record(h, record_id)).state is DeliveryState.FAILED
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    async with h.factory() as s:
        assert h.fleet.uuids["SYN-D1"] in (await kit_evidence(s, mid)).available
    codes = [d["evidence"].get("code") for d in await _decisions(h, mid)]
    assert "DELIVERY_HOLD_ENDED_NO_RELEASE" in codes


async def test_a_delivery_outside_the_fence_is_never_sent(engine) -> None:
    # The fence ends just south of the survivor.
    fence = [(9.99, 69.99), (9.99, 70.01), (10.003, 70.01), (10.003, 69.99), (9.99, 69.99)]
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands, fence=fence)
    await _dispatched(h, mid)

    assert not [c for d, c, _ in commands.sent if d == "SYN-D1"], "nothing sent to SYN-D1"
    task = await _task(h, mid)
    assert task.state is TaskState.BLOCKED and "fence" in (task.blocked_reason or "").lower()


async def test_the_production_gate_refuses_the_delivery_flight(engine) -> None:
    commands = _GatedCommands()
    h, mid = await _world(engine, commands=commands)
    await _dispatched(h, mid)

    task = await _task(h, mid)
    assert task.state is TaskState.BLOCKED, "refused before anything flew"
    assert task.evidence["dispatch"]["state"] == "FAILED"


async def test_a_plan_confirmed_before_its_delivery_part_starts_once_it_gets_there(
        engine) -> None:
    """Found by G4.1: an aircraft already up at the search altitude is sent a
    plan whose first item takes it to the delivery altitude. The plan is
    confirmed on step 0, before the delivery part; the delivery must still
    start (and its release window open) once it reaches that part."""
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands)
    # The scout over home at the search altitude (where _world put it before
    # Stage 1A): its way out conflicts unless the delivery changes altitude
    # first, which gives the step-first plan this test is about.
    _at(h, "SYN-S3", 10.0, 70.0, 30.0)
    # Holding at the search altitude, as after a Start; 50 m from the scout.
    _at(h, "SYN-D1", 10.0, 70.0 + 50 / 109_500, 30.0)
    sid = await _dispatched(h, mid)
    task = await _task(h, mid)
    assert task.evidence["dispatch"].get("segments"), [
        d["reason"] for d in await _decisions(h, mid)][-6:]
    [segment] = task.evidence["dispatch"]["segments"]
    total = task.evidence["dispatch"]["plan_total"]
    assert segment["start"] == 1, "a first item to the delivery altitude"

    _fly(h, "SYN-D1", progress=(0, total))
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.evidence["dispatch"]["state"] == "VERIFIED"
    assert task.state is TaskState.ASSIGNED, "not in the delivery part yet"

    _fly(h, "SYN-D1", progress=(1, total))
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.IN_PROGRESS
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.EN_ROUTE
    assert await _state(h, sid) is SurvivorState.DELIVERY_IN_PROGRESS
    codes = [d["reason"] for d in await _decisions(h, mid) if d["kind"] == "TASK_STARTED"]
    assert any("on its way" in c for c in codes)

    # ... and over the survivor at drop height the release window opens.
    _at(h, "SYN-D1", SURVIVOR[0], SURVIVOR[1], 10.0)
    _fly(h, "SYN-D1", progress=(int(segment["drop_index"]), total))
    await h.orch.reconcile(mid)
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.AT_TARGET

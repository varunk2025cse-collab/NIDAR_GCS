"""Stage F3: the kit release, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database. Every row is SYNTHETIC — INTEGRATION ONLY; commands go to the
recording stand-in (no link), telemetry is set by hand.

What is proven: a kit is released once, through the gate and the journal,
only while every condition is shown; its intent is durable before the
command, so the kit counts as used from then on; an acknowledged release is
not a delivery; an unanswered one is never repeated, not even after a
restart; a refused one keeps the kit and is retried, bounded; a delivery
whose kit may be gone is never handed to another aircraft.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.core.enums import (
    CommandType,
    DeliveryState,
    ExecutionState,
    SurvivorState,
    TaskState,
)
from app.core.exceptions import ConflictError, ExecutionAuthorizationError
from app.drone.types import Velocity
from app.models.mission_execution import MissionExecution
from app.services.delivery_kits import kit_evidence
from app.services.execution_authorization import unavailable_reason
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_d4_failure_handling import _fly
from tests.integration.test_e4_relook import SURVIVOR, _state
from tests.integration.test_f2_delivery_flight import _at, _dispatched, _record, _task, _world
from tests.integration.test_orchestrator_lifecycle import _decisions

pytestmark = pytest.mark.integration


async def _holding(engine, commands):
    """A dispatched delivery holding over the survivor, release not yet sent."""
    h, mid = await _world(engine, commands=commands)
    sid = await _dispatched(h, mid)
    _hold(h, await _task(h, mid), item=0)
    await h.orch.reconcile(mid)
    _hold(h, await _task(h, mid))
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.AT_TARGET
    return h, mid, sid


def _hold(h, task, *, item=1, north_m=0.0, speed=0.0):
    _at(h, "SYN-D1", SURVIVOR[0] + north_m / 111_320.0, SURVIVOR[1], 10.2)
    h.fleet.states["SYN-D1"].velocity.set(Velocity(speed, 0.0, 0.0))
    _fly(h, "SYN-D1", progress=(item, task.evidence["dispatch"]["plan_total"]))


def _releases(commands):
    return [p for d, c, p in commands.parameters if c == "RELEASE_PAYLOAD"]


async def _kit_aboard(h, mid):
    async with h.factory() as s:
        return h.fleet.uuids["SYN-D1"] in (await kit_evidence(s, mid)).available


async def _codes(h, mid):
    return [d["evidence"].get("code") for d in await _decisions(h, mid)]


# ---------------------------------------------------------------------------
async def test_a_kit_is_released_once_and_an_accepted_release_is_not_a_delivery(engine) -> None:
    commands = _SyntheticCommands()
    h, mid, sid = await _holding(engine, commands)
    seen = {}

    async def on_send(drone_id, command_type, key):
        if command_type is CommandType.RELEASE_PAYLOAD:  # as committed, read elsewhere
            seen["delivery"] = (await _task(h, mid)).evidence["delivery"]
            seen["aboard"] = await _kit_aboard(h, mid)

    commands.on_send = on_send
    await h.orch.dispatch_pending(mid)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)

    [sent] = _releases(commands)
    assert sent["release_window"]["radius_m"] == 3.0 and sent["release_window"]["height_m"] == 10.0
    assert seen["delivery"]["release"]["state"] == "SENDING", "intent durable before the command"
    assert seen["aboard"] is False, "the kit counts as used before the command leaves"
    task = await _task(h, mid)
    release = task.evidence["delivery"]["release"]
    assert release["state"] == "ACKNOWLEDGED" and release["observed"]["distance_m"] < 1.0
    assert task.state is TaskState.IN_PROGRESS
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.DELIVERY_INITIATED
    assert await _state(h, sid) is SurvivorState.DELIVERY_IN_PROGRESS, "not DELIVERED"
    async with h.factory() as s:
        [execution] = [e for e in (await s.execute(select(MissionExecution).where(
            MissionExecution.mission_id == mid))).scalars() if e.evidence.get("kind") == "RELEASE"]
        assert execution.state is ExecutionState.COMPLETED

    _hold(h, task, item=2)  # climbing away: still open, still not a delivery
    await h.orch.reconcile(mid)
    assert (await _task(h, mid)).state is TaskState.IN_PROGRESS
    assert "DELIVERY_RELEASE_ACKNOWLEDGED" in await _codes(h, mid)


@pytest.mark.parametrize("hold", [{"north_m": 4.0}, {"speed": 1.5}])
async def test_a_kit_is_held_until_the_aircraft_is_close_and_still(engine, hold) -> None:
    commands = _SyntheticCommands()
    h, mid, _ = await _holding(engine, commands)
    _hold(h, await _task(h, mid), **hold)
    await h.orch.dispatch_pending(mid)
    assert not _releases(commands) and await _kit_aboard(h, mid)
    assert "DELIVERY_RELEASE_HELD" in await _codes(h, mid)

    _hold(h, await _task(h, mid))
    await h.orch.dispatch_pending(mid)
    assert len(_releases(commands)) == 1


async def test_an_unanswered_release_is_never_repeated_and_never_claimed(engine) -> None:
    commands = _SyntheticCommands({"RELEASE_PAYLOAD": "raise"})
    h, mid, sid = await _holding(engine, commands)
    await h.orch.dispatch_pending(mid)
    commands.script.clear()  # the link is fine again
    _hold(h, await _task(h, mid))
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    assert len(_releases(commands)) == 1
    assert not await _kit_aboard(h, mid)

    _hold(h, await _task(h, mid), item=2)
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert task.evidence["delivery"]["outcome"] == "RELEASE_OUTCOME_UNKNOWN"
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.FAILED
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    async with h.factory() as s:
        assert await h.journal.uncertain(s, mid, drone_id="SYN-S1") is None, (
            "an unknown release on one aircraft does not stop the others")
        assert await h.journal.uncertain(s, mid, drone_id="SYN-D1") is not None


async def test_a_refused_release_keeps_the_kit_and_is_retried_a_bounded_number_of_times(
        engine) -> None:
    commands = _SyntheticCommands({"RELEASE_PAYLOAD": "reject"})
    h, mid, _ = await _holding(engine, commands)
    for _ in range(5):
        _hold(h, await _task(h, mid))
        await h.orch.dispatch_pending(mid)
        await h.orch.reconcile(mid)
    assert len(_releases(commands)) == 3
    assert await _kit_aboard(h, mid)
    _hold(h, await _task(h, mid), item=2)
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert task.evidence["delivery"]["outcome"] == "HOLD_ENDED_NO_RELEASE"


async def test_a_restart_mid_release_never_sends_it_again(engine) -> None:
    commands = _SyntheticCommands()
    h, mid, _ = await _holding(engine, commands)

    async def die(_drone, command_type, _key):
        if command_type is CommandType.RELEASE_PAYLOAD:
            raise asyncio.CancelledError  # stop(): no outcome is written

    commands.on_send = die
    with pytest.raises(asyncio.CancelledError):
        await h.orch.dispatch_pending(mid)
    commands.on_send = None
    assert (await _task(h, mid)).evidence["delivery"]["release"]["state"] == "SENDING"
    async with h.factory() as s, s.begin():
        await h.journal.recover(s)
    _hold(h, await _task(h, mid))
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    assert not _releases(commands), "nothing sent after the restart"
    assert (await _task(h, mid)).evidence["delivery"]["release"]["state"] == "UNCERTAIN"
    assert not await _kit_aboard(h, mid)


async def test_an_aircraft_lost_after_the_release_does_not_send_a_second_kit(engine) -> None:
    commands = _SyntheticCommands()
    h, mid, _ = await _holding(engine, commands)
    await h.orch.dispatch_pending(mid)
    h.states["SYN-D1"] = "UNAVAILABLE"
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.IN_PROGRESS, "not requeued for another aircraft"
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D1"]


async def test_the_production_gate_refuses_a_release_and_no_one_else_can_open_it(engine) -> None:
    commands = _SyntheticCommands()
    h, mid, _ = await _holding(engine, commands)
    commands.require_execution_authorization = unavailable_reason
    await h.orch.dispatch_pending(mid)
    assert not _releases(commands) and await _kit_aboard(h, mid)
    assert any(c and "AUTHORIZATION" in c for c in await _codes(h, mid))
    with pytest.raises(ExecutionAuthorizationError):
        commands.require_execution_authorization(CommandType.RELEASE_PAYLOAD, mid)

    task = await _task(h, mid)
    async with h.factory() as s:
        record = await _load(s, task.delivery_task_id)
        with pytest.raises(ConflictError) as opened:
            await h.deliveries.initiate_release(s, record, h.orch.system_principal)
        assert opened.value.code == "ORCHESTRATION_OWNS_DELIVERY"
        with pytest.raises(ConflictError):
            await h.deliveries.submit_confirmation(s, record, None, True, "by hand")


async def _load(session, record_id):
    from app.models.delivery import DeliveryTask

    return await session.get(DeliveryTask, record_id)

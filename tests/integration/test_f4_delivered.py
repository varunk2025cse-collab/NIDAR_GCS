"""Stage F4: DELIVERED on evidence, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database. Every row is SYNTHETIC — INTEGRATION ONLY; commands go to the
recording stand-in (no link), telemetry is set by hand.

What is proven: task, record and survivor become delivered together, only on
an accepted release with a position fresh at that moment inside the release
radius and height band; the distance to the survivor's estimate and that
estimate's uncertainty are recorded, and no landing position is claimed;
contradicting or missing evidence FAILS the delivery with the kit used; a
restart after the acceptance loses nothing.
"""

from __future__ import annotations

import asyncio

import pytest

from app.core.enums import (
    CommandType,
    DeliveryConfirmationSource,
    DeliveryState,
    SurvivorState,
    TaskState,
)
from app.models.survivor import Survivor
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_e4_relook import SURVIVOR, _state
from tests.integration.test_f2_delivery_flight import _at, _record, _task
from tests.integration.test_f3_release import _codes, _holding, _kit_aboard, _releases

pytestmark = pytest.mark.integration


def _wait(h, seconds):
    h.orch._delivery_flight = h.orch._delivery_flight.model_copy(
        update={"release_evidence_wait_s": seconds})


def _next_position(h, monkeypatch, north_m):
    """The next telemetry sample arrives just after the acceptance."""
    original = h.orch._position_after

    async def arrives(drone_id, at):
        await asyncio.sleep(0.05)
        _at(h, drone_id, SURVIVOR[0] + north_m / 111_195.0, SURVIVOR[1], 10.1)
        await original(drone_id, at)

    monkeypatch.setattr(h.orch, "_position_after", arrives)


async def test_a_release_at_the_drop_point_is_delivered_with_its_evidence(
        engine, monkeypatch) -> None:
    commands = _SyntheticCommands()
    h, mid, sid = await _holding(engine, commands)
    _next_position(h, monkeypatch, 1.5)
    await h.orch.dispatch_pending(mid)

    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    delivery = task.evidence["delivery"]
    assert delivery["outcome"] == "DELIVERED"
    evidence = delivery["delivery_evidence"]
    assert evidence["aircraft"]["position_source"] == "AFTER_ACCEPTANCE"
    assert evidence["aircraft"]["distance_m"] == pytest.approx(1.5, abs=0.1)
    assert evidence["landing_position"] == "NOT_MEASURED"

    record = await _record(h, task.delivery_task_id)
    assert record.state is DeliveryState.DELIVERED
    assert record.confirmation_source is DeliveryConfirmationSource.RELEASE_TELEMETRY
    assert record.confirmed_by is None, "no operator confirmed it"
    assert record.delivered_at.isoformat() == evidence["release_accepted_at"]
    assert await _state(h, sid) is SurvivorState.DELIVERED
    async with h.factory() as s:
        survivor = await s.get(Survivor, sid)
        assert evidence["survivor_estimate"]["accuracy_m"] == survivor.location_accuracy_m
        assert survivor.location_accuracy_m is not None
    assert evidence["survivor_estimate"]["aircraft_distance_m"] >= 0
    assert "DELIVERY_DELIVERED" in await _codes(h, mid)
    assert not await _kit_aboard(h, mid)

    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    assert (await _task(h, mid)).id == task.id, "no second delivery for a delivered survivor"
    assert len(_releases(commands)) == 1


async def test_a_position_elsewhere_at_the_acceptance_is_not_a_delivery(
        engine, monkeypatch) -> None:
    h, mid, sid = await _holding(engine, _SyntheticCommands())
    _next_position(h, monkeypatch, 8.0)
    await h.orch.dispatch_pending(mid)
    await _not_claimed(h, mid, sid, "8.0 m from the drop point")


async def test_an_accepted_release_without_a_fresh_position_is_not_a_delivery(engine) -> None:
    commands = _SyntheticCommands()
    h, mid, sid = await _holding(engine, commands)
    _wait(h, 0.1)

    async def slow(_drone, command_type, _key):
        if command_type is CommandType.RELEASE_PAYLOAD:
            await asyncio.sleep(2.1)  # telemetry has stopped; the answer comes late

    commands.on_send = slow
    await h.orch.dispatch_pending(mid)
    await _not_claimed(h, mid, sid, "no position within 2 s")


async def _not_claimed(h, mid, sid, why) -> None:
    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert task.evidence["delivery"]["outcome"] == "RELEASE_NOT_EVIDENCED"
    assert any(why in reason for reason in await _reasons(h, mid))
    record = await _record(h, task.delivery_task_id)
    assert record.state is DeliveryState.FAILED and record.delivered_at is None
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    assert not await _kit_aboard(h, mid)


async def _reasons(h, mid):
    from tests.integration.test_orchestrator_lifecycle import _decisions

    return [d["reason"] for d in await _decisions(h, mid)]


async def test_a_restart_after_the_acceptance_decides_on_the_stored_evidence(
        engine, monkeypatch) -> None:
    commands = _SyntheticCommands()
    h, mid, sid = await _holding(engine, commands)

    async def stop(*_):
        raise asyncio.CancelledError

    with monkeypatch.context() as m:
        m.setattr(h.orch, "_position_after", stop)
        with pytest.raises(asyncio.CancelledError):
            await h.orch.dispatch_pending(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.IN_PROGRESS
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.DELIVERY_INITIATED
    assert await _state(h, sid) is SurvivorState.DELIVERY_IN_PROGRESS, "not claimed yet"

    h.states["SYN-D1"] = "UNAVAILABLE"  # and the aircraft is gone as well
    h.fleet.states["SYN-D1"].flight_mode.set("RTL")
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    aircraft = task.evidence["delivery"]["delivery_evidence"]["aircraft"]
    assert aircraft["position_source"] == "BEFORE_COMMAND"
    assert await _state(h, sid) is SurvivorState.DELIVERED
    assert len(_releases(commands)) == 1

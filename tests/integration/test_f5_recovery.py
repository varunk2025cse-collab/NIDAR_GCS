"""Stage F5: a failed delivery is recovered automatically, against real
PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database. Every row is SYNTHETIC — INTEGRATION ONLY; commands go to the
recording stand-in (no link), telemetry is set by hand.

What is proven: after a release that could not be shown to be a delivery, a
second loaded aircraft is sent, once the first is shown clear, and the first
kit stays counted as used; an aircraft still flying with its kit tries again
itself, but is never relaunched once down; a lost or diverted aircraft's work
goes to another one; flights and kits per survivor are bounded; and with no kit
left the failure stands and is reported once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.core.enums import DeliveryState, SurvivorState, TaskState
from app.core.exceptions import ConflictError
from app.drone.types import Velocity
from app.models.mission import Mission
from app.services.delivery_kits import kit_evidence, validate_kits
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_d4_failure_handling import _Check, _fly
from tests.integration.test_e4_relook import SURVIVOR, _state
from tests.integration.test_f1_delivery_allocation import KIT_G, _approve, _gripper
from tests.integration.test_f2_delivery_flight import (
    _at,
    _dispatched,
    _linked,
    _record,
    _task,
    _world,
)
from tests.integration.test_f3_release import _codes
from tests.integration.test_orchestrator_lifecycle import _decisions, _drone

pytestmark = pytest.mark.integration


async def _two(engine, commands, kits=("SYN-D1", "SYN-D2")):
    h, mid = await _world(engine, commands=commands)
    async with h.factory() as s, s.begin():
        m = await s.get(Mission, mid)
        await _drone(h, s, "SYN-D2", scout=False, member_of=[m], position=(10.0, 70.0))
    _fly(h, "SYN-D2", mode="GUIDED")
    _linked(h, "SYN-D2")
    await _approve(h, mid, kits=kits)
    return h, mid


async def _seen(h, mid, drone, item, *, speed=0.0):
    """The aircraft over the survivor at plan item ``item``, then one pass."""
    total = (await _task(h, mid)).evidence["dispatch"]["plan_total"]
    _at(h, drone, SURVIVOR[0], SURVIVOR[1], 10.2)
    h.fleet.states[drone].velocity.set(Velocity(speed, 0.0, 0.0))
    _fly(h, drone, progress=(item, total))
    await h.orch.reconcile(mid)


async def _hold_and_release(h, mid, drone):
    await _seen(h, mid, drone, 0)
    await _seen(h, mid, drone, 1)
    await h.orch.dispatch_pending(mid)


async def _pass(h, mid):
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)


def _sent(commands, what):
    return [d for d, c, _ in commands.sent if c == what and d.startswith("SYN-D")]


async def _available(h, mid):
    async with h.factory() as s:
        kits = (await kit_evidence(s, mid)).available
    return {d for d, u in h.fleet.uuids.items() if u in kits}


def _down(h, drone):
    """Landed at home and shown clear of the area. Disarmed too: the launch
    area (Stage 1A) reads it, and a landed aircraft shown clear has disarmed."""
    h.fleet.states[drone].in_air.set(False)
    h.fleet.states[drone].armed.set(False)
    h.airspace[drone] = _Check("PASS", f"{drone} was last seen on the ground")


async def _unknown_release(engine):
    """SYN-D1 commanded its release, was never answered, and flies home."""
    commands = _SyntheticCommands({"RELEASE_PAYLOAD": "raise"})
    h, mid = await _two(engine, commands)
    sid = await _dispatched(h, mid)
    assert (await _task(h, mid)).evidence["delivery"]["drone_id"] == "SYN-D1"
    await _hold_and_release(h, mid, "SYN-D1")
    commands.script.clear()
    await _seen(h, mid, "SYN-D1", 2)
    assert (await _task(h, mid)).state is TaskState.FAILED
    return h, mid, sid, commands


# ---------------------------------------------------------------------------
async def test_an_unshown_delivery_gets_a_second_kit_from_another_aircraft(engine) -> None:
    h, mid, sid, commands = await _unknown_release(engine)
    first_record = (await _task(h, mid)).delivery_task_id

    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.state is TaskState.PENDING, "SYN-D1 is still in the air on the same altitude"
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1"]
    codes = await _codes(h, mid)
    assert "DELIVERY_SECOND_KIT" in codes and "AIRSPACE_NOT_CLEAR" in codes
    assert "MISSION_RECOVERY_REQUIRED" not in [
        d["kind"] for d in await _decisions(h, mid)
        if d["evidence"].get("code") == "AIRSPACE_NOT_CLEAR"], "it is seen on its way home"
    assert await _available(h, mid) == {"SYN-D2"}, "the first kit stays used"

    _down(h, "SYN-D1")
    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D2"]
    assert task.delivery_task_id not in (None, first_record), "a record of its own"
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1", "SYN-D2"]
    [attempt] = task.evidence["delivery"]["history"]
    assert attempt["outcome"] == "RELEASE_OUTCOME_UNKNOWN" and attempt["drone_id"] == "SYN-D1"
    assert attempt["delivery_task_id"] == str(first_record)
    assert (await _record(h, first_record)).state is DeliveryState.FAILED
    assert await _available(h, mid) == {"SYN-D2"}, "still, after the reallocation"

    await _hold_and_release(h, mid, "SYN-D2")
    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    assert await _state(h, sid) is SurvivorState.DELIVERED
    assert _sent(commands, "RELEASE_PAYLOAD") == ["SYN-D1", "SYN-D2"]
    assert await _available(h, mid) == set()


async def test_no_third_kit_is_sent(engine) -> None:
    h, mid, sid, commands = await _unknown_release(engine)
    await _pass(h, mid)
    _down(h, "SYN-D1")
    await _pass(h, mid)
    commands.script["RELEASE_PAYLOAD"] = "raise"
    await _hold_and_release(h, mid, "SYN-D2")
    commands.script.clear()
    await _seen(h, mid, "SYN-D2", 2)
    _down(h, "SYN-D2")
    for _ in range(3):
        await _pass(h, mid)

    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY, "not claimed"
    assert (await _codes(h, mid)).count("DELIVERY_ATTEMPTS_EXHAUSTED") == 1
    assert len(_sent(commands, "RELEASE_PAYLOAD")) == 2


async def test_without_another_kit_the_failure_stands_and_is_reported_once(engine) -> None:
    commands = _SyntheticCommands({"RELEASE_PAYLOAD": "raise"})
    h, mid = await _two(engine, commands, kits=("SYN-D1",))
    await _dispatched(h, mid)
    await _hold_and_release(h, mid, "SYN-D1")
    await _seen(h, mid, "SYN-D1", 2)
    _down(h, "SYN-D1")
    for _ in range(3):
        await _pass(h, mid)
    assert (await _task(h, mid)).state is TaskState.FAILED
    assert (await _codes(h, mid)).count("DELIVERY_NO_KIT_LEFT") == 1
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1"]


async def _hold_ended(engine, kits=("SYN-D1", "SYN-D2")):
    """SYN-D1 drifted all through its hold: no release, kit aboard."""
    commands = _SyntheticCommands()
    h, mid = await _two(engine, commands, kits=kits)
    await _dispatched(h, mid)
    await _seen(h, mid, "SYN-D1", 0)
    await _seen(h, mid, "SYN-D1", 1, speed=1.5)
    await h.orch.dispatch_pending(mid)
    await _seen(h, mid, "SYN-D1", 2)
    task = await _task(h, mid)
    assert task.evidence["delivery"]["outcome"] == "HOLD_ENDED_NO_RELEASE"
    return h, mid, commands


async def test_an_aircraft_still_flying_with_its_kit_tries_again_itself(engine) -> None:
    h, mid, commands = await _hold_ended(engine, kits=("SYN-D1",))
    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.state is TaskState.ASSIGNED
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1", "SYN-D1"]
    assert "ARM" not in [c for d, c, _ in commands.sent if d == "SYN-D1"][-3:], "already flying"

    await _hold_and_release(h, mid, "SYN-D1")
    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    assert [a["outcome"] for a in task.evidence["delivery"]["history"]] == [
        "HOLD_ENDED_NO_RELEASE"]


async def test_an_aircraft_back_on_the_ground_is_not_relaunched(engine) -> None:
    h, mid, commands = await _hold_ended(engine)
    _down(h, "SYN-D1")
    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D2"]
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1", "SYN-D2"]
    assert await _available(h, mid) == {"SYN-D1", "SYN-D2"}, "SYN-D1's kit was not used"


async def test_landing_between_the_choice_and_the_dispatch_stops_the_second_try(engine) -> None:
    h, mid, commands = await _hold_ended(engine, kits=("SYN-D1",))
    await h.orch.reconcile(mid)
    assert (await _task(h, mid)).assigned_drone_uuid == h.fleet.uuids["SYN-D1"]
    _down(h, "SYN-D1")
    for _ in range(3):
        await h.orch.dispatch_pending(mid)
        await h.orch.reconcile(mid)
    assert _sent(commands, "UPLOAD_MISSION") == ["SYN-D1"], "never relaunched"


async def test_a_lost_aircraft_is_replaced_and_does_not_get_the_work_back(engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _two(engine, commands)
    await _dispatched(h, mid)
    await _seen(h, mid, "SYN-D1", 0)
    h.states["SYN-D1"] = "UNAVAILABLE"
    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.assigned_drone_uuid is None
    assert "AIRSPACE_NOT_CLEAR" in await _codes(h, mid)

    h.states["SYN-D1"] = "AVAILABLE"  # it rejoined, on the ground
    _down(h, "SYN-D1")
    await _pass(h, mid)
    task = await _task(h, mid)
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D2"]
    assert [a["outcome"] for a in task.evidence["delivery"]["history"]] == ["AIRCRAFT_LOST"]

    # The lost one is seen flying its old plan after all: a conflict, raised once.
    _fly(h, "SYN-D1", progress=(0, 3))
    await _pass(h, mid)
    await _pass(h, mid)
    assert (await _codes(h, mid)).count("LOST_AIRCRAFT_ON_OLD_PLAN") == 1


async def test_a_flight_that_leaves_its_plan_is_ended_and_replaced(engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _two(engine, commands)
    await _dispatched(h, mid)
    await _seen(h, mid, "SYN-D1", 0)
    _fly(h, "SYN-D1", mode="RTL")  # sent home by the operator, link and all fine
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.FAILED
    assert task.evidence["delivery"]["outcome"] == "FLIGHT_ABANDONED"
    await _pass(h, mid)
    assert (await _task(h, mid)).assigned_drone_uuid is None, "SYN-D1 is not clear yet"
    _down(h, "SYN-D1")
    await _pass(h, mid)
    assert (await _task(h, mid)).assigned_drone_uuid == h.fleet.uuids["SYN-D2"]


async def test_an_overdue_flight_is_reported_but_never_given_away(engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _two(engine, commands)
    await _dispatched(h, mid)
    await _seen(h, mid, "SYN-D1", 0)
    h.orch._clock = lambda: datetime.now(UTC) + timedelta(seconds=901)
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    task = await _task(h, mid)
    assert task.state is TaskState.IN_PROGRESS
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-D1"]
    assert (await _codes(h, mid)).count("DELIVERY_OVERDUE") == 1


async def test_a_kit_aircraft_needs_an_enabled_gripper(engine) -> None:
    h, _ = await _two(engine, _SyntheticCommands())
    members = ["SYN-D1", "SYN-D2"]
    assert len(validate_kits(h.fleet, members, members, KIT_G)["loaded"]) == 2
    _gripper(h, "SYN-D1", 0.0)
    h.fleet.states["SYN-D2"].autopilot_config = None  # never read
    with pytest.raises(ConflictError) as refused:
        validate_kits(h.fleet, members, members, KIT_G)
    reasons = {p["drone_id"]: p["reason"] for p in refused.value.details["problems"]}
    assert "GRIP_ENABLE = 0" in reasons["SYN-D1"] and "not read" in reasons["SYN-D2"]

"""Deliveries to different survivors kept apart, against real PostgreSQL.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database; every row is SYNTHETIC — INTEGRATION ONLY. The first tests use the
recording command stand-in and hand-set telemetry; the last one flies two
in-process simulators through the real command service and checks their true
positions the whole time.
"""

from __future__ import annotations

import asyncio

import pytest

from app.core.enums import DeliveryState, SurvivorState, TaskState
from app.core.geo import haversine_m
from app.drone.types import Position
from app.models.mission import Mission
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_d4_failure_handling import _fly
from tests.integration.test_e4_relook import SURVIVOR, _detect, _relooks, _state
from tests.integration.test_f1_delivery_allocation import (
    _approve,
    _confirmed_survivor,
    _delivery_tasks,
)
from tests.integration.test_f2_delivery_flight import _at, _linked, _record, _world
from tests.integration.test_f5_recovery import _down, _pass
from tests.integration.test_f6_end_to_end import (  # noqa: F401 - fixtures
    _fast_timeouts,
    _searching,
    _seen_by_two,
    _until,
    settings,
    sims,
    world,
)
from tests.integration.test_orchestrator_lifecycle import _decisions, _drone

pytestmark = pytest.mark.integration

M = 1 / 111_195  # degrees of latitude per metre
#: The survivors are ~110 m apart; both pads are south of them.
FAR = 0.001


async def _two_deliveries(engine, *, pads, rtl=0.0):
    """D1 and D2 hold over their pads (east offsets, metres); two survivors."""
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands)
    async with h.factory() as s, s.begin():
        m = await s.get(Mission, mid)
        await _drone(h, s, "SYN-D2", scout=False, member_of=[m])
    _fly(h, "SYN-D2", mode="GUIDED")
    _linked(h, "SYN-D2")
    await _approve(h, mid, kits=("SYN-D1", "SYN-D2"))
    for drone, (north, east) in pads.items():
        lat, lon = SURVIVOR[0] + north * M, SURVIVOR[1] + east * M
        h.fleet.states[drone].home.set(Position(lat, lon, 0.0, 100.0))
        _at(h, drone, lat, lon, 25.0)
        for item in h.fleet.states[drone].autopilot_config["items"]:
            if item["param"] == "RTL_ALT":
                item["value"] = rtl
    await _confirmed_survivor(h, mid)
    await _confirmed_survivor(h, mid, dlat=FAR)
    return h, mid, commands


def _plans(commands):
    return {d: [round(i.relative_altitude_m, 1) for i in p["items"]]
            for d, c, p in commands.parameters if c == "UPLOAD_MISSION"}


async def _codes(h, mid):
    return [d["evidence"].get("code") for d in await _decisions(h, mid)]


async def test_flights_that_stay_apart_share_the_planned_altitude(engine) -> None:
    # D1 west and south; D2 east, level with the far survivor.
    h, mid, commands = await _two_deliveries(
        engine, pads={"SYN-D1": (-60.0, -20.0), "SYN-D2": (111.0, 80.0)})
    await _pass(h, mid)
    assert _plans(commands) == {"SYN-D1": [25.0, 10.0, 25.0], "SYN-D2": [25.0, 10.0, 25.0]}
    assert "WAITING_FOR_SEPARATION" not in await _codes(h, mid)


async def test_a_flight_over_another_is_flown_higher(engine) -> None:
    # D2 comes from the south, across D1's path to the near survivor. Which
    # of them goes first follows their random ids; the other flies higher.
    h, mid, commands = await _two_deliveries(
        engine, pads={"SYN-D1": (-10.0, -60.0), "SYN-D2": (-80.0, -40.0)})
    await _pass(h, mid)
    plans = _plans(commands)
    # Not 30 m: that is the search altitude. Straight up first, then across.
    assert sorted(plans.values()) == [[25.0, 10.0, 25.0], [35.0, 35.0, 10.0, 35.0]]
    [higher] = [d for d, p in plans.items() if p[0] == 35.0]

    [task] = [t for t in await _delivery_tasks(h, mid)
              if t.evidence["dispatch"]["drone_id"] == higher]
    [segment] = task.evidence["dispatch"]["segments"]
    assert (segment["start"], segment["drop_index"]) == (1, 2)
    assert (segment["planned_altitude_m"], segment["transit_altitude_m"]) == (25.0, 35.0)

    # The extra climb item does not confuse the follow-up of the flight.
    target = segment["target"]
    _at(h, higher, target["latitude"], target["longitude"], 10.0)
    for item in (1, 2):
        _fly(h, higher, progress=(item, task.evidence["dispatch"]["plan_total"]))
        await h.orch.reconcile(mid)
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.AT_TARGET


@pytest.mark.parametrize("pads,rtl", [
    ({"SYN-D1": (-10.0, -60.0), "SYN-D2": (-80.0, -40.0)}, None),   # return altitude not read
    ({"SYN-D1": (-60.0, -20.0), "SYN-D2": (-60.0, -14.0)}, 0.0),    # pads 6 m apart
])
async def test_without_a_clear_altitude_the_second_waits_for_the_first(engine, pads, rtl) -> None:
    h, mid, commands = await _two_deliveries(engine, pads=pads, rtl=rtl)
    await _pass(h, mid)
    await _pass(h, mid)
    [first] = _plans(commands)
    [second] = {"SYN-D1", "SYN-D2"} - {first}
    [waiting] = [t for t in await _delivery_tasks(h, mid)
                 if t.assigned_drone_uuid == h.fleet.uuids[second]]
    assert waiting.state is TaskState.ASSIGNED, "waiting is not a failure"
    assert waiting.evidence["dispatch"]["state"] == "REQUIRED"
    assert (await _codes(h, mid)).count("WAITING_FOR_SEPARATION") == 1, "said once"

    # Out of contact is not clear, and the operator is told.
    h.fleet.states[first].connection_state = type(
        h.fleet.states[first].connection_state).DISCONNECTED
    await h.orch.dispatch_pending(mid)
    assert set(_plans(commands)) == {first}
    assert "SEPARATION_FROM_LOST_AIRCRAFT" in await _codes(h, mid)

    h.fleet.states[first].connection_state = type(
        h.fleet.states[first].connection_state).CONNECTED
    _down(h, first)
    await h.orch.dispatch_pending(mid)
    assert set(_plans(commands)) == {first, second}, "sent once the first is on the ground"
    assert _plans(commands)[second] == [25.0, 10.0, 25.0]


async def test_a_low_relook_waits_for_a_delivery_in_its_way(engine) -> None:
    commands = _SyntheticCommands()
    h, mid = await _world(engine, commands=commands)
    await _confirmed_survivor(h, mid)
    await _pass(h, mid)
    assert set(_plans(commands)) == {"SYN-D1"}
    # A poor fix: looked at again from 20 m, below the delivery's 25 m.
    await _detect(h, mid, "SYN-S1", track="SYN-S1-T900001", accuracy=60.0, dlat=0.002)
    await _pass(h, mid)
    [relook] = await _relooks(h, mid)
    assert relook.state is TaskState.ASSIGNED
    assert set(_plans(commands)) == {"SYN-D1"}, "the re-look is not sent yet"
    assert "WAITING_FOR_SEPARATION" in await _codes(h, mid)

    _down(h, "SYN-D1")
    await h.orch.dispatch_pending(mid)
    [scout] = set(_plans(commands)) - {"SYN-D1"}
    assert set(_plans(commands)[scout]) == {20.0}
    [takeoff] = [p for d, c, p in commands.parameters if d == scout and c == "TAKEOFF"]
    assert takeoff["altitude_m"] == 20.0


async def test_two_simulated_deliveries_cross_without_meeting(world, sims, monkeypatch) -> None:  # noqa: F811
    import tests.integration.test_f6_end_to_end as e2e

    h = world
    mid = await _searching(h, ["D2", "D3"])
    # The way from D2's pad to the second survivor crosses D3's to the first.
    sids = []
    for lat, lon in ((11.041899, 77.061183), (11.042799, 77.061550)):
        monkeypatch.setattr(e2e, "LAT", lat)
        monkeypatch.setattr(e2e, "LON", lon)
        sids.append(await _seen_by_two(h, mid))
    seen: list[tuple[float, float]] = []
    top = {"D2": 0.0, "D3": 0.0}
    order: list[str] = []

    async def fly():
        while True:
            await h.availability.tick()
            await h.orch.reconcile(mid)
            await h.orch.dispatch_pending(mid)
            await asyncio.sleep(0.2)

    async def watch():
        a, b = sims["D2"], sims["D3"]
        while True:
            for d in top:
                top[d] = max(top[d], sims[d].rel_alt)
                if d not in order and sims[d].rel_alt > 0.5:
                    order.append(d)
            if a.rel_alt > 0.5 and b.rel_alt > 0.5:
                seen.append((haversine_m(a.lat, a.lon, b.lat, b.lon), abs(a.rel_alt - b.rel_alt)))
            await asyncio.sleep(0.02)

    jobs = [asyncio.create_task(fly()), asyncio.create_task(watch())]
    try:
        for sid in sids:
            for _ in range(450):
                if await _state(h, sid) is SurvivorState.DELIVERED:
                    break
                for job in jobs:
                    assert not job.done(), job.exception()
                await asyncio.sleep(0.2)
            assert await _state(h, sid) is SurvivorState.DELIVERED, await _codes(h, mid)
        assert await _until(lambda: not sims["D2"].armed and not sims["D3"].armed, 30)
    finally:
        for job in jobs:
            job.cancel()
    assert seen, "both were in the air together"
    close = [s for s in seen if s[0] < 9.0 and s[1] < 4.0]
    assert not close, close[:5]
    altitudes = sorted(t.evidence["dispatch"]["segments"][0]["transit_altitude_m"]
                       for t in await _delivery_tasks(h, mid))
    # Which goes first is not fixed. D3 first: D2 crosses above it. D2 first:
    # D3's drop point is 9.6 m from D2's path, so D3 would come down through
    # that path from any altitude. It waits on the ground until D2 is past,
    # then takes the lowest altitude that is clear at that moment.
    codes = await _codes(h, mid)
    assert ("WAITING_FOR_SEPARATION" in codes) == (order[0] == "D2"), (order, codes)
    assert altitudes[0] == 25.0
    assert altitudes[1] in ((35.0,) if order[0] == "D3" else (25.0, 30.0, 35.0)), order
    assert sorted(top.values()) == pytest.approx(altitudes, abs=1.5), (
        "neither took off through to another altitude")

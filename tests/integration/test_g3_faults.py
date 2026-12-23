# ruff: noqa: F811 -- pytest fixtures are imported and used as parameters.
"""Stage G3 of docs/STAGE_G_SITL_TEST_PLAN.md: one delivery, things go wrong.

Evidence class depends on the run (tests/integration/sitl_stage.py): PROTOCOL
SIMULATOR by default; ARDUPILOT SITL only in an approved run, one test per
fleet. Faults are made in the radio or in the simulator (sitl_side.py), never
in the GCS. Every row is SYNTHETIC — INTEGRATION ONLY.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav
from sqlalchemy import select

from app.core.config import DeliveryFlightConfig, ReassignmentConfig
from app.core.enums import MissionState, SurvivorState, TaskState
from app.models.mission import Mission
from app.models.event import MissionEvent
from app.services.delivery_kits import kit_evidence
from app.services.task_service import TASK_ANNOTATION_EVENT
from tests.integration import sitl_side as side
from tests.integration import sitl_stage as stage
from tests.integration.test_d4_failure_handling import OPERATOR
from tests.integration.test_e4_relook import _state
from tests.integration.test_f2_delivery_flight import _task
from tests.integration.test_f3_release import _codes
from tests.integration.test_f6_end_to_end import (
    LAT,
    LON,
    _mission_state,
    _searching,
    _seen_by_two,
)
from tests.integration.test_g_sitl_stages import (  # noqa: F401 - fixtures
    connected,
    sent,
    services,
    settings,
    sims,
)
from tests.integration.test_orchestrator_lifecycle import _decisions

pytestmark = [pytest.mark.integration, stage.needs_stage("G3")]
calm = stage.needs_scenario("")

GRIPPER, ARM = "MAV_CMD_DO_GRIPPER", "MAV_CMD_COMPONENT_ARM_DISARM"
REAL = stage.REAL_SITL
FLIGHT_S = 300 if REAL else 60           # from the sightings to any one event
HOME_S = 240 if REAL else 40


def _flight(hold_s=None, **kwargs):
    """The application's own values on SITL; shorter holds on our simulator."""
    if REAL:
        return DeliveryFlightConfig(**kwargs)
    return DeliveryFlightConfig(**{"hold_s": hold_s or 10.0, "release_margin_s": 2.0, **kwargs})


# -- the test's own tools ---------------------------------------------------
@pytest.fixture
async def g3(engine, settings, sims, sent, wired_database, monkeypatch):
    """``await g3(kits=[...])`` -> a mission in flight, survivor confirmed."""
    stage.one_flight_per_fleet()
    if not REAL:                         # the simulated flights are short, too
        settings = settings.model_copy(update={"reassignment": ReassignmentConfig(
            suspect_after_s=2, unavailable_after_s=4, clearance_descent_mps=5,
            clearance_return_mps=20, clearance_margin_s=2)})
        for s in sims.values():
            s.gcs_failsafe, s.speed, s.climb = True, 15.0, 6.0
            s.params["FS_GCS_TIMEOUT"] = 3.0
    simulators = {d: side.Simulator(d, sims[d] if sims else None) for d in ("D1", "D2", "D3")}
    links = contextlib.AsyncExitStack()

    async def connect(flight, **kwargs):
        linked = await links.enter_async_context(connected(settings, sims, **kwargs))
        return services(engine, linked, monkeypatch, flight)

    async def begin(kits=("D3",), flight=None):
        flight = flight or _flight()
        h = await connect(flight)
        for s in simulators.values():
            s.watch()
        mid = await _searching(h, list(kits))
        _belong_to(h, mid)
        return SimpleNamespace(h=h, mid=mid, sid=await _seen_by_two(h, mid), sent=sent,
                               aircraft=simulators, links=links, connect=connect, flight=flight)

    try:
        yield begin
    finally:
        await links.aclose()
        for s in simulators.values():
            s.close()


def _belong_to(h, mid):
    for d in ("D1", "D2", "D3"):         # as creating or restoring a mission does
        h.fleet.assign_mission(d, str(mid))


async def _fly(w, done, timeout_s, *, between=None):
    """The GCS's loops, until ``done()``. ``between`` runs after each reading
    of the telemetry, before anything new is sent."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_s
    while loop.time() < end:
        await w.h.availability.tick()
        await w.h.orch.reconcile(w.mid)
        if between is not None and await between():
            return
        await w.h.orch.dispatch_pending(w.mid)
        if await done():
            return
        await asyncio.sleep(0.2)
    task = await _task(w.h, w.mid)
    pytest.fail(f"not reached: {task.state} {task.blocked_reason}; " + "; ".join(
        str(d["reason"]) for d in (await _decisions(w.h, w.mid))[-12:])
        + "; ".join(await _task_notes(w)))


async def _task_notes(w):
    async with w.h.factory() as s:
        rows = (await s.execute(select(MissionEvent.message).where(
            MissionEvent.mission_id == w.mid, MissionEvent.event_type == TASK_ANNOTATION_EVENT)
            .order_by(MissionEvent.occurred_at))).scalars().all()
    return rows[-6:]


async def _never():
    return False


async def _some_seconds_more(w, seconds=None):
    """Nothing late may still happen: the loops go on for a while."""
    loop = asyncio.get_running_loop()
    end = loop.time() + (seconds or (20 if REAL else 3))

    async def over():
        return loop.time() >= end

    await _fly(w, over, 120)


def _count(w, what, drone=None):
    return len([d for d, name, _ in w.sent if name == what and drone in (None, d)])


def _planned(w):
    """The aircraft that were sent a plan, in that order."""
    return list(dict.fromkeys(d for d, name, _ in w.sent if name == "MISSION_COUNT"))


async def _delivered(w):
    return await _state(w.h, w.sid) is SurvivorState.DELIVERED


async def _until_home(w, *drones):
    async def home():
        return not any(w.aircraft[d].armed for d in drones)

    await _fly(w, home, HOME_S)


async def _until_ended(w):
    async def ended():
        return (await _task(w.h, w.mid)).state in (TaskState.COMPLETED, TaskState.FAILED)

    await _fly(w, ended, FLIGHT_S)


async def _until_reported(w, code, timeout_s=FLIGHT_S):
    async def reported():
        return code in await _codes(w.h, w.mid)

    await _fly(w, reported, timeout_s)


async def _kits_aboard(w):
    async with w.h.factory() as s:
        kits = (await kit_evidence(s, w.mid)).available
    return {d for d in w.aircraft if w.h.fleet.drone_uuid(d) in kits}


async def _outcomes(w):
    info = (await _task(w.h, w.mid)).evidence.get("delivery") or {}
    past = [a["outcome"] for a in info.get("history") or []]
    return [*past, info["outcome"]] if info.get("outcome") else past


def _openings(w, drone="D3"):
    """How often the gripper opened; each time inside the limits, by the
    simulator's own position."""
    opened = w.aircraft[drone].releases()
    for lat, lon, height in opened:
        off = (((lat - LAT) * 111_195) ** 2 + ((lon - LON) * 109_000) ** 2) ** 0.5
        print(f"SIMULATED release by {drone}: {off:.2f} m from the drop point, {height:.2f} m up")
        assert off <= 3.0 and abs(height - 10.0) <= 2.0
    return len(opened)


async def _in_phase(w, phase):
    """Is D3, as the GCS sees it, in this part of its delivery?"""
    state = w.h.linked.manager.states["D3"]
    progress, position = state.mission_progress.value, state.position.value
    if (state.in_air.value is not True or state.flight_mode.value != "AUTO"
            or progress is None or position is None):
        return False
    dispatch = (await _task(w.h, w.mid)).evidence.get("dispatch") or {}
    if dispatch.get("state") != "VERIFIED":
        return False
    [segment] = dispatch["segments"]
    drop, height = segment["drop_index"], position.relative_altitude_m
    return {"transit": progress.current < drop,
            "descent": progress.current == drop and 12.5 < height < 23.0,
            "hold": progress.current == drop and await _delivered(w),
            "return": progress.current > drop}[phase]


async def _until_phase(w, phase):
    async def there():
        return await _in_phase(w, phase)

    await _fly(w, there, FLIGHT_S)


# -- G3.1 --------------------------------------------------------------------
@pytest.mark.parametrize(("scenario", "sway"), [
    pytest.param("wind-5", (2.0, 30.0), marks=stage.needs_scenario("wind-5"), id="wind-5"),
    # Wide and fast: near the point it moves too fast, slow it is too far off.
    pytest.param("wind-8", (4.0, 12.0), marks=stage.needs_scenario("wind-8"), id="wind-8")])
async def test_g3_1_in_wind_a_kit_is_released_inside_the_limits_or_not_at_all(
        g3, sims, scenario, sway) -> None:
    if sims:
        sims["D3"].sway = sway
    w = await g3(flight=_flight(20.0, max_flights_per_survivor=1))
    await _until_ended(w)
    await _until_home(w, "D3")
    opened, outcomes = _openings(w), await _outcomes(w)
    print(f"SIMULATED {scenario}: {outcomes}")
    if opened:
        assert opened == 1 and outcomes == ["DELIVERED"] and await _delivered(w)
    else:
        assert outcomes == ["HOLD_ENDED_NO_RELEASE"] and await _kits_aboard(w) == {"D3"}
    if sims:
        assert bool(opened) is (scenario == "wind-5"), "each outcome is exercised"


# -- G3.2 --------------------------------------------------------------------
@calm
async def test_g3_2_an_unanswered_release_is_unknown_and_never_repeated(g3) -> None:
    w = await g3()
    side.lose_answers(w.h.linked.manager, "D3", mav.MAV_CMD_DO_GRIPPER)
    await _until_reported(w, "DELIVERY_NO_KIT_LEFT")
    # One command, sent again by the link layer for want of an answer.
    commanded = _count(w, GRIPPER)
    assert 1 <= commanded <= 3
    await _until_home(w, "D3")
    await _some_seconds_more(w)
    assert _count(w, GRIPPER) == commanded and _planned(w) == ["D3"]
    assert await _outcomes(w) == ["RELEASE_OUTCOME_UNKNOWN"]
    assert await _state(w.h, w.sid) is SurvivorState.PENDING_DELIVERY, "not claimed"
    assert await _kits_aboard(w) == set(), "counted as used: it may be on the ground"
    assert _openings(w) == 1, "the aircraft did let it go, once"


# -- G3.3 --------------------------------------------------------------------
@calm
@pytest.mark.parametrize("flights", [1, 3])
async def test_g3_3_with_no_release_possible_the_kit_comes_home(g3, flights) -> None:
    hold = 60.0 if REAL else 10.0
    # The time a release needs is as long as the hold itself: never enough.
    w = await g3(flight=DeliveryFlightConfig(hold_s=hold, release_margin_s=hold - 0.001,
                                             max_flights_per_survivor=flights))
    await _until_reported(w, "DELIVERY_ATTEMPTS_EXHAUSTED", FLIGHT_S * flights)
    await _until_home(w, "D3")
    await _some_seconds_more(w)
    assert await _outcomes(w) == ["HOLD_ENDED_NO_RELEASE"] * flights
    assert _count(w, GRIPPER) == 0 and _openings(w) == 0
    assert await _kits_aboard(w) == {"D3"}
    assert _count(w, ARM) == 1, "tried again while flying, never armed again on the ground"


# -- G3.4 and G3.5 -----------------------------------------------------------
# A lost aircraft reopens the launch area only when its link returns and it
# reports itself disarmed on the ground (user decision 2026-12-22, "link return
# only"). Its own failsafe landing, unseen by the GCS, is not evidence, and no
# timer stands in for it. Until then the other kit waits on the ground.
MEMBERS = ("D1", "D2", "D3")


async def _relinked(w, drone):
    """Let the returned link come up without running the GCS's decisions.

    The test-only gate (``sitl_stage.open_gate_for_simulators_only``) lets
    commands through only while every link is a confirmed simulator; for the
    second or so before the new link is confirmed it is shut, and dispatches
    made then are refused by the application's own gate (seen on SITL
    2026-12-22, G3-20261222T221441027). Telemetry keeps flowing meanwhile."""
    connection = w.h.linked.manager.get(drone)
    loop = asyncio.get_running_loop()
    end = loop.time() + (120 if REAL else 30)
    while loop.time() < end:
        link = connection.adapter
        if link is not None and link.simulator_verified:
            return
        await asyncio.sleep(0.2)
    pytest.fail(f"{drone}'s link did not come back as a confirmed simulator")


async def _launch_waits(w):
    return [d["reason"] for d in await _decisions(w.h, w.mid)
            if "waits for the launch area" in d["reason"]]


async def _held_until_the_link_returns(w, first, second):
    """Fly on through the loss, the wait and the link's return, until the
    survivor has a kit, watching the two simulators throughout."""
    seen = SimpleNamespace(together=False, early=False, modes=[])

    def watch():
        a, b = w.aircraft[first], w.aircraft[second]
        seen.together |= a.armed and b.armed
        if not seen.modes or seen.modes[-1] != a.mode:
            seen.modes.append(a.mode)

    async def first_down():
        watch()
        return not w.aircraft[first].armed

    async def queued():
        watch()
        return bool(await _launch_waits(w))

    # 1. Its own failsafe brings it home; the GCS hears nothing of it. The
    # work is handed over once the lost aircraft is *expected* clear of the
    # airspace (time-based, decided 2026-12-20), which with the application's
    # own settings on SITL is later than the landing: so fly on until the
    # other aircraft is queued at the launch area, and a while longer.
    await _fly(w, first_down, 2 * FLIGHT_S)
    await _fly(w, queued, 2 * FLIGHT_S)
    await _some_seconds_more(w, 30 if REAL else 5)
    assert "RTL" in seen.modes, "its own failsafe brought it home"
    area = await w.h.orch._missions.launch_area.view(MEMBERS, None, str(w.mid))
    blockers = {b["drone_id"]: b for b in area["blockers"]}
    print(f"SIMULATED link loss: {first} modes {seen.modes}; launch area {area['state']}: "
          f"{blockers}")
    assert area["state"] == "BLOCKED" and "link lost" in blockers[first]["reason"], area
    assert not w.aircraft[second].armed and _count(w, ARM, second) == 0
    assert second not in _planned(w), "nothing is sent to an aircraft that waits"
    assert not await _delivered(w)
    waits = await _launch_waits(w)
    assert waits and all(f"{second} waits for the launch area" in r and
                         f"{first}: link lost" in r for r in waits), waits

    # 2. The link returns: the area reopens on what the aircraft itself reports.
    side.restore_link(w.h.linked.manager, first)
    await _relinked(w, first)

    async def delivered():
        watch()
        done = await _delivered(w)
        seen.early |= done and _count(w, GRIPPER, second) == 0
        return done

    await _fly(w, delivered, 2 * FLIGHT_S)
    await _until_home(w, first, second)
    assert not seen.together, "the second left only once the first was down"
    assert not seen.early, "no delivery claimed before the second kit"
    assert _planned(w) == [first, second], "the returned aircraft was not sent again"
    assert _count(w, ARM, second) == 1 and _count(w, GRIPPER, second) == 1
    assert _openings(w, second) == 1


@calm
async def test_g3_4_link_lost_before_the_release(g3) -> None:
    w = await g3(kits=("D2", "D3"))
    states, cut = w.h.linked.manager.states, []

    async def cut_on_the_way_down():
        for d in ("D2", "D3"):
            progress, p = states[d].mission_progress.value, states[d].position.value
            if (not cut and progress and p and states[d].flight_mode.value == "AUTO"
                    and progress.current >= 1 and 12.5 < p.relative_altitude_m < 23.0
                    and (await _task(w.h, w.mid)).state is TaskState.IN_PROGRESS):
                side.cut_link(w.h.linked.manager, d)
                cut.append(d)
        return bool(cut)

    await _fly(w, _never, FLIGHT_S, between=cut_on_the_way_down)
    [first] = cut
    second = "D2" if first == "D3" else "D3"
    await _held_until_the_link_returns(w, first, second)
    assert await _outcomes(w) == ["AIRCRAFT_LOST", "DELIVERED"]
    assert _count(w, GRIPPER, first) == 0 and _openings(w, first) == 0
    assert await _kits_aboard(w) == {first}, "its kit was never released"


@calm
async def test_g3_5_link_lost_between_the_release_and_its_answer(g3) -> None:
    w = await g3(kits=("D2", "D3"))
    manager, cut = w.h.linked.manager, []

    def lose(d):
        if not cut:
            side.cut_link(manager, d)
            cut.append(d)

    for d in ("D2", "D3"):
        side.when_sent(manager, d, GRIPPER, lambda d=d: lose(d))

    async def lost():
        return bool(cut)

    await _fly(w, lost, FLIGHT_S)
    [first] = cut
    second = "D2" if first == "D3" else "D3"
    assert not await _delivered(w)
    await _held_until_the_link_returns(w, first, second)
    assert await _outcomes(w) == ["RELEASE_OUTCOME_UNKNOWN", "DELIVERED"]
    assert _count(w, GRIPPER, first) == 1 and _openings(w, first) <= 1
    assert await _kits_aboard(w) == set(), "both count as used"


@calm
async def test_g3_5_link_lost_after_the_delivery_changes_nothing(g3) -> None:
    w = await g3(kits=("D2", "D3"))

    async def delivered():
        return await _delivered(w)

    await _fly(w, delivered, FLIGHT_S)
    [first] = _planned(w)
    side.cut_link(w.h.linked.manager, first)
    await _until_home(w, first)
    await _some_seconds_more(w, 60 if REAL else 8)
    assert await _delivered(w) and await _outcomes(w) == ["DELIVERED"]
    assert _planned(w) == [first] and _count(w, GRIPPER) == 1, "no second kit"
    assert _openings(w, first) == 1


# -- G3.6 --------------------------------------------------------------------
async def _operator(w, order):
    """As the API does it: one session, committed after the workflow."""
    async with w.h.factory() as s:
        mission = await s.get(Mission, w.mid)
        manager = w.h.orch._missions
        result = await (manager.abort(s, mission, OPERATOR, "SYNTHETIC abort")
                        if order == "abort" else manager.rtl_all(s, mission, OPERATOR))
        await s.commit()
    return result


@calm
@pytest.mark.parametrize("order", ["abort", "recall"])
@pytest.mark.parametrize("phase", ["takeoff", "transit", "descent", "hold", "return"])
async def test_g3_6_abort_and_recall_are_obeyed_in_every_phase(g3, phase, order) -> None:
    w = await g3()
    loop, flying = asyncio.get_running_loop(), None
    if phase == "takeoff":               # ordered while the GCS is still launching it
        flying = asyncio.create_task(_fly(w, _never, FLIGHT_S))
        while w.h.linked.manager.states["D3"].in_air.value is not True:
            assert not flying.done(), "never seen taking off"
            await asyncio.sleep(0.02)
    else:
        await _until_phase(w, phase)
    began = loop.time()
    result = await _operator(w, order)
    took = loop.time() - began
    if flying is not None:
        flying.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await flying
    released = _count(w, GRIPPER)
    [d3] = [r for r in result.results if r.drone_id == "D3"]
    print(f"SIMULATED {order} during {phase}: {d3.requested} {d3.state} after {took:.1f} s; "
          f"all: {[(r.drone_id, r.requested, r.state) for r in result.results]}")
    assert took < 5, "an order never waits for a launch"
    assert released == (1 if phase in ("hold", "return") else 0)
    assert d3.requested == "RTL" and d3.acknowledged and d3.verified, d3
    await _until_home(w, "D3")
    assert w.aircraft["D3"].mode == "RTL"
    await _some_seconds_more(w)
    assert _count(w, GRIPPER) == released, "no release after the order"
    assert _planned(w) == ["D3"] and _count(w, ARM, "D3") == 1, "nobody is sent out again"
    assert not any(a.armed for a in w.aircraft.values())
    assert await _delivered(w) is bool(released)
    assert await _mission_state(w.h, w.mid) is (
        MissionState.ABORTED if order == "abort" else MissionState.RTL)


# -- G3.7 --------------------------------------------------------------------
@calm
@pytest.mark.parametrize("moment", ["before the release", "release in flight"])
async def test_g3_7_a_gcs_restart_in_the_hold_never_releases_twice(g3, moment) -> None:
    w = await g3()
    if moment == "before the release":
        async def holding():
            info = (await _task(w.h, w.mid)).evidence.get("delivery") or {}
            return bool(info.get("at_target_at"))

        await _fly(w, _never, FLIGHT_S, between=holding)
        assert _count(w, GRIPPER) == 0
    else:
        running = asyncio.create_task(_fly(w, _never, FLIGHT_S))
        # The process ends as the command leaves: no outcome is ever written.
        side.when_sent(w.h.linked.manager, "D3", GRIPPER, running.cancel)
        with contextlib.suppress(asyncio.CancelledError):
            await running
        assert _count(w, GRIPPER) == 1

    # Nothing is carried over but the database (and the fence, loaded again).
    fences = w.h.geofence._fences
    await w.links.aclose()
    w.h = await w.connect(w.flight, in_air=True)
    w.h.geofence._fences.update(fences)
    _belong_to(w.h, w.mid)
    async with w.h.factory() as s, s.begin():
        await w.h.fleet.sync_registry(s)
        for execution in await w.h.journal.recover(s):
            await w.h.journal.reconcile_uncertain(s, execution)

    await _until_ended(w)
    await _until_home(w, "D3")
    await _some_seconds_more(w)
    outcomes, commanded = await _outcomes(w), _count(w, GRIPPER)
    print(f"SIMULATED restart {moment}: {outcomes}, {commanded} release command(s)")
    assert commanded <= 1 and _openings(w) <= 1
    if moment == "release in flight":
        assert outcomes == ["RELEASE_OUTCOME_UNKNOWN"] and not await _delivered(w)
        assert await _kits_aboard(w) == set()
    else:
        assert await _delivered(w) is (commanded == 1)
        assert await _kits_aboard(w) == (set() if commanded else {"D3"})


# -- G3.8 --------------------------------------------------------------------
@calm
async def test_g3_8_without_gps_no_kit_is_released(g3) -> None:
    """Lost on the way down: at the drop point a release follows within a
    second, before a GPS loss could be reported at all."""
    w = await g3(flight=_flight(max_flights_per_survivor=1))
    await _until_phase(w, "descent")
    w.aircraft["D3"].lose_gps()
    fixes, modes = [], []

    async def down():
        gps = w.h.linked.manager.states["D3"].gps.value
        for log, value in ((fixes, gps.fix_type if gps else None),
                           (modes, w.aircraft["D3"].mode)):
            if not log or log[-1] != value:
                log.append(value)
        return not w.aircraft["D3"].armed

    await _fly(w, down, HOME_S)
    print(f"SIMULATED GPS loss: fix types {fixes}, modes {modes}, {await _codes(w.h, w.mid)}")
    assert min(f for f in fixes if f is not None) < 3, "the loss was reported"
    await _some_seconds_more(w)
    assert _count(w, GRIPPER) == 0 and _openings(w) == 0
    assert not await _delivered(w) and await _kits_aboard(w) == {"D3"}

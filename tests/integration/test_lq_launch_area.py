# ruff: noqa: F811 -- pytest fixtures are imported and used as parameters.
"""Stage 1A, LQ: the one shared launch area, pads 1.5 m apart.

NIDAR 2026-27: every aircraft takes off from and lands in one 12 ft (3.7 m)
square. These tests put the three pads 1.5 m apart ("pads-1.5") and check
that the GCS lets only one aircraft at a time climb out of it, never frees it
on a timer or a silence, and keeps Abort/Recall immediate.

Evidence class depends on the run (tests/integration/sitl_stage.py): PROTOCOL
SIMULATOR by default; ARDUPILOT SITL only in a run started for the approved
stage LQ with the scenario "pads-1.5", one test per fleet. Simulation success
is not real-flight validation. Every row is SYNTHETIC — INTEGRATION ONLY.

Not real: the camera (sightings are handed over as the companion would) and
preflight (it needs the video and safety services).
"""

from __future__ import annotations

import asyncio
import contextlib
import math

import pytest

from app.core.enums import CommandType, MissionState
from app.core.geo import haversine_m
from app.models.mission import Mission
from app.services.launch_area import AreaState, LaunchArea, Purpose
from tests.integration import sitl_stage as stage
from tests.integration.test_d4_failure_handling import OPERATOR
from tests.integration.test_f3_release import _codes
from tests.integration.test_f6_end_to_end import _searching
from tests.integration.test_g3_faults import _belong_to
from tests.integration.test_g4_mission import (  # noqa: F401 - fixtures
    ARM,
    MISSION_S,
    _all_home,
    _confirmed,
    _count,
    _fly,
    _launch_order,
    _search_mission,
    _some_seconds_more,
    _where,
    g4,
)
from tests.integration.test_g4_mission import _start as _g4_start
from tests.integration.test_g_sitl_stages import (  # noqa: F401 - fixtures
    connected,
    sent,
    services,
    settings,
)

pytestmark = [pytest.mark.integration, stage.needs_stage("LQ"),
              stage.needs_scenario("pads-1.5")]
PADS = "pads-1.5"
REAL = stage.REAL_SITL
TAKEOFF = "MAV_CMD_NAV_TAKEOFF"


def _area(w) -> LaunchArea:
    return w.h.orch._missions.launch_area


def _transitions(w) -> list[tuple[str, str | None]]:
    return [(e["transition"], e.get("drone_id")) for e in _area(w).history]


def _show(w, label: str) -> None:
    print(f"RECORDED launch area ({label}):")
    for e in _area(w).history:
        extra = {k: e[k] for k in ("waited_s", "held_s", "purpose", "aircraft") if k in e}
        print(f"  {e['at'][11:23]} {e['transition']:<20} {e.get('drone_id') or '-':<3} "
              f"{e['message'][:110]} {extra or ''}")


def _grants(w) -> list[str]:
    return [d for t, d in _transitions(w) if t == "RESERVATION_GRANTED"]


def _owners_never_overlap(w) -> None:
    """Each grant is followed by its release before the next grant."""
    holder = None
    for t, d in _transitions(w):
        if t == "RESERVATION_GRANTED":
            assert holder is None, f"{d} granted while {holder} held the area"
            holder = d
        elif t == "RELEASED":
            assert d == holder, f"{d} released an area held by {holder}"
            holder = None


class _Watch:
    """What the GCS shows of D1 and D2 while both are up (every 0.1 s):
    (distance across m, height between m), and each one's first climb."""

    def __init__(self, w) -> None:
        self.w, self.close, self.first_up = w, [], {}
        #: First reading, since the watch started, of each aircraft disarmed on
        #: the ground (meaningful for one known to have flown, such as D1 sent
        #: home). Sampled by this same 0.1 s task as ``first_up``, so the two
        #: times are comparable: a check run between the GCS's own loop steps
        #: is starved while a step blocks (a takeoff takes ~4 s).
        self.first_down: dict[str, float] = {}
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        states = self.w.h.linked.manager.states
        while True:
            loop = asyncio.get_running_loop().time()
            for d in ("D1", "D2", "D3"):
                if states[d].in_air.value is True:
                    self.first_up.setdefault(d, loop)
                elif states[d].in_air.value is False and states[d].armed.value is False:
                    self.first_down.setdefault(d, loop)
            a, b = states["D1"], states["D2"]
            p, q = a.position.value, b.position.value
            if (a.in_air.value is True and b.in_air.value is True and p and q
                    and p.relative_altitude_m is not None and q.relative_altitude_m is not None):
                self.close.append((haversine_m(p.latitude, p.longitude, q.latitude, q.longitude),
                                   abs(p.relative_altitude_m - q.relative_altitude_m)))
            await asyncio.sleep(0.1)

    def stop(self) -> None:
        self.task.cancel()


def _landed_and_left(landing, launching, up_m: float = 0.5) -> tuple[float, float]:
    """Real SITL, from the flight logs: when the last of ``landing`` was last
    in the air, and when the first of ``launching`` first left the ground."""
    tracks = {d: stage.simulator_track(d) for d in (*landing, *launching)}
    landed = max(p[0] for d in landing for p in tracks[d] if p[3] > up_m)
    left = min((p[0] for d in launching for p in tracks[d] if p[3] > up_m), default=math.inf)
    return landed, left


async def _first_up(w, above_m: float = 2.0, scouts=("D1", "D2")) -> str:
    """The first scout seen climbing past ``above_m``. The launch order is the
    GCS's own (longest flight first), never fixed by name, so the tests find it."""
    states = w.h.linked.manager.states
    loop = asyncio.get_running_loop()
    end = loop.time() + (120 if REAL else 20)
    while loop.time() < end:
        for d in scouts:
            p = states[d].position.value
            if states[d].in_air.value is True and p and (p.relative_altitude_m or 0) > above_m:
                return d
        await asyncio.sleep(0.05)
    raise AssertionError("no scout climbed")


async def _searching_mission(w):
    await _search_mission(w, kits=("D3",))


# -- LQ-01, LQ-10, LQ-11, LQ-12, LQ-13 ---------------------------------------
@stage.needs_fleet("search")
async def test_lq_01_10_11_12_13_one_climbs_at_a_time_and_landings_are_reported(g4) -> None:
    w = await g4(fleet="search", pads=PADS)
    await _searching_mission(w)
    area, members = _area(w), ["D1", "D2", "D3"]
    pads = stage.sitl_pads(PADS)
    print(f"SIMULATED pads: D1-D2 {haversine_m(*pads[1][:2], *pads[2][:2]):.2f} m, "
          f"D1-D3 {haversine_m(*pads[1][:2], *pads[3][:2]):.2f} m")

    # LQ-01: three requests at the same moment -> exactly one owner.
    grants = await asyncio.gather(*(area.request(d, members, purpose=Purpose.SEARCH,
                                                 climb_to_m=30.0) for d in members))
    owners = [d for d, g in zip(members, grants, strict=True) if g.granted]
    asked = [(d, g.granted, g.reason) for d, g in zip(members, grants, strict=True)]
    print(f"RECORDED three requests at once: {asked}")
    assert len(owners) == 1, owners
    # LQ-12: the owner asking again gets no second reservation.
    again = await area.request(owners[0], members, purpose=Purpose.START, climb_to_m=30.0)
    assert not again.granted and again.duplicate and area.holder.drone_id == owners[0]
    # Nobody took off: it stands down, seen disarmed on the ground -> released.
    await area.stood_down(owners[0], "test: three-request check only")
    assert area.holder is None
    for d in members:
        area.withdraw(d)

    # LQ-13: a launch area made afresh (a restarted GCS) while the first scout climbs out.
    restarted: list[tuple[str, bool, str]] = []

    async def fresh_area_during_the_climb():
        climbing = await _first_up(w)
        other = "D2" if climbing == "D1" else "D1"
        fresh = LaunchArea(w.h.fleet, area.geometry)
        g = await fresh.request(other, members, purpose=Purpose.START, climb_to_m=30.0)
        restarted.append((climbing, g.granted, g.reason))

    before_start = len(area.history)
    watch = _Watch(w)
    probe = asyncio.create_task(fresh_area_during_the_climb())
    try:
        result = await _g4_start(w)
    finally:
        watch.stop()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(probe, 1)
    _show(w, "start")
    assert result.mission_state is MissionState.SEARCHING, result.detail
    order = _launch_order(w)
    print(f"RECORDED launch order {order}; grants {_grants(w)}; first up "
          f"{ {d: round(t - min(watch.first_up.values()), 1) for d, t in watch.first_up.items()} }")
    assert sorted(order) == ["D1", "D2"], "two scouts, one after the other (D3 stays down)"
    _owners_never_overlap(w)
    since_start = [e["drone_id"] for e in list(area.history)[before_start:]
                   if e["transition"] == "RESERVATION_GRANTED"]
    assert since_start == order, "granted in the order they took off"
    released = [e for e in area.history if e["transition"] == "AREA_CLEARED"]
    assert [e["drone_id"] for e in released] == order
    for e in released:   # LQ-10: released at the commanded height, not on a command sent
        assert e["observed"]["relative_altitude_m"] >= 27.0, e
    assert restarted and restarted[0][1] is False, restarted     # LQ-13
    print(f"RECORDED restarted GCS asked for the other scout during {restarted[0][0]}'s "
          f"climb: {restarted}")
    near = [s for s in watch.close if s[0] < 10.0 and s[1] < 5.0]
    print(f"RECORDED D1/D2 both up {len(watch.close) * 0.1:.1f} s; within 10 m across with "
          f"< 5 m between: {len(near)} samples (unvalidated limits)")
    assert not near, near[:5]
    waits = [e for e in area.history if e["transition"] == "RESERVATION_GRANTED"]
    print(f"RECORDED waits: {[(e['drone_id'], e.get('waited_s')) for e in waits]}")

    # Recall: both scouts come home together -> reported, not sequenced (LQ-11).
    await _some_seconds_more(w)
    async with w.h.factory() as s:
        mission = await s.get(Mission, w.mid)
        recall = await w.h.orch._missions.rtl_all(s, mission, OPERATOR)
        await s.commit()
    by = {r.drone_id: r for r in recall.results}
    assert by["D3"].state == "ALREADY_SAFE"
    landing_seen: list[str] = []

    async def home():
        view = await area.view(members, 30.0)
        landing_seen.append(view["state"])
        return not any(w.aircraft[d].armed for d in ("D1", "D2"))

    await _fly(w, home, MISSION_S)
    await _some_seconds_more(w)
    view = await area.view(members, 30.0)
    _show(w, "after the recall")
    kinds = [t for t, _ in _transitions(w)]
    assert "LANDING_CONFLICT" in kinds, "two returning at once is reported"
    verified = sorted(d for t, d in _transitions(w) if t == "LANDING_VERIFIED")
    assert verified == ["D1", "D2"]
    assert "CLEARANCE_PENDING" in landing_seen, "the area was held while they came down"
    assert view["state"] == "AVAILABLE" and view["holder"] is None, view


# -- LQ-04, LQ-06 ---------------------------------------------------------------
@stage.needs_fleet("search")
async def test_lq_04_06_a_takeoff_not_confirmed_holds_the_area(g4) -> None:
    w = await g4(fleet="search", pads=PADS)
    await _searching_mission(w)
    area, members = _area(w), ["D1", "D2", "D3"]
    # The first scout's link goes the moment its takeoff is sent: its climb is never shown.
    from tests.integration import sitl_side as side
    cut: list[str] = []

    def cut_first(d: str):
        def act() -> None:
            if not cut:
                cut.append(d)
                side.cut_link(w.h.linked.manager, d)
        return act

    for d in ("D1", "D2"):
        side.when_sent(w.h.linked.manager, d, TAKEOFF, cut_first(d))
    result = await _g4_start(w)
    _show(w, "start")
    assert cut, "a takeoff was sent"
    lost = cut[0]
    other = "D2" if lost == "D1" else "D1"
    print(f"RECORDED link cut on {lost} at its TAKEOFF; start: {result.detail}")
    assert f"Takeoff not confirmed for {lost}" in (result.detail or ""), result.detail
    assert area.holder is not None and area.holder.drone_id == lost
    assert area.holder.phase is AreaState.CLEARANCE_PENDING
    assert _count(w, ARM, other) == 0 and _launch_order(w) == [lost], f"{other} never armed"

    # Time passes: nothing is freed by it (LQ-04), the lost link keeps it held (LQ-06).
    loop = asyncio.get_running_loop()
    end = loop.time() + (30 if REAL else 5)
    states: list[str] = []
    while loop.time() < end:
        states.append((await area.view(members, 30.0))["state"])
        g = await area.request("D3", members, purpose=Purpose.DELIVERY, climb_to_m=25.0)
        assert not g.granted
        await asyncio.sleep(0.5)
    print(f"RECORDED area while {lost} is out of contact: {sorted(set(states))}; "
          f"D3 (delivery) asked: {g.reason}")
    assert set(states) <= {"CLEARANCE_PENDING", "BLOCKED", "UNKNOWN"}
    assert area.holder.drone_id == lost
    assert not w.aircraft[other].armed and not w.aircraft["D3"].armed


# -- LQ-08, LQ-09 ---------------------------------------------------------------
@pytest.mark.parametrize("order", ["abort", "recall"])
@stage.needs_fleet("search")
async def test_lq_08_09_an_order_during_the_launch_is_answered_at_once(g4, order) -> None:
    w = await g4(fleet="search", pads=PADS)
    await _searching_mission(w)
    area, members = _area(w), ["D1", "D2", "D3"]
    start = asyncio.create_task(_g4_start(w))
    first = await _first_up(w)
    other = "D2" if first == "D1" else "D1"
    loop = asyncio.get_running_loop()
    began = loop.time()
    async with w.h.factory() as s:
        mission = await s.get(Mission, w.mid)
        result = await (w.h.orch._missions.abort(s, mission, OPERATOR, reason="LQ test")
                        if order == "abort" else w.h.orch._missions.rtl_all(s, mission, OPERATOR))
        await s.commit()
    took = loop.time() - began
    started = await start
    _show(w, order)
    by = {r.drone_id: r for r in result.results}
    print(f"RECORDED {order} during {first}'s climb: answered in {took:.2f} s; "
          f"{[(d, r.requested, r.state) for d, r in by.items()]}; start: {started.detail}")
    assert took < 3.0, "nobody waits for the launch"
    assert by[first].requested == "RTL" and by[first].ok
    for d in (other, "D3"):
        assert by[d].state == "ALREADY_SAFE", d
    assert _count(w, ARM, other) == 0
    # The climb was cut short: held until the climber is seen disarmed on the ground.
    assert area.holder is not None and area.holder.drone_id == first

    async def first_down():
        await area.view(members, 30.0)
        return not w.aircraft[first].armed

    await _fly(w, first_down, MISSION_S)
    await _some_seconds_more(w)
    view = await area.view(members, 30.0)
    _show(w, f"{order}, {first} home")
    assert view["holder"] is None and view["state"] == "AVAILABLE", view
    assert ("RELEASED", first) in _transitions(w)


# -- LQ-02, LQ-07 ---------------------------------------------------------------
@stage.needs_fleet("delivery")
async def test_lq_02_07_a_landing_aircraft_keeps_a_delivery_on_its_pad(g4) -> None:
    w = await g4(fleet="delivery", pads=PADS)
    w.mid = await _searching(w.h, ["D2", "D3"])
    _belong_to(w.h, w.mid)
    commands = w.h.linked.commands
    # D1 (a scout) goes up and is sent home: it lands in the shared area.
    for command, parameters in ((CommandType.ARM, None),
                                (CommandType.TAKEOFF, {"altitude_m": 15.0}),
                                (CommandType.RTL, None)):
        outcome = await commands.execute(drone_id="D1", command_type=command,
                                         principal=OPERATOR, mission_id=w.mid,
                                         parameters=parameters)
        assert outcome.verified, (command, outcome.detail)
    print("SIMULATED D1 returning to the launch area")
    # A survivor confirmed now: a delivery is wanted while D1 comes down.
    sid = await _confirmed(w, _where(100.0, 80.0, PADS))
    watch = _Watch(w)

    async def delivery_up():
        return any(d in watch.first_up for d in ("D2", "D3"))

    try:
        await _fly(w, delivery_up, MISSION_S)
    finally:
        watch.stop()
    codes = await _codes(w.h, w.mid)
    _show(w, "landing first")
    up = min(watch.first_up[d] for d in ("D2", "D3") if d in watch.first_up)
    # Both times as the GCS saw them, by the same 0.1 s watch.
    d1_down_at = [watch.first_down["D1"]] if "D1" in watch.first_down else []
    print(f"RECORDED D1 seen disarmed on the ground at {d1_down_at}; delivery first up at "
          f"{up}; waits {[c for c in codes if c and c.startswith('WAITING')]}")
    if REAL:
        # The simulators' own flight logs, on their shared GPS clock. The
        # heartbeat watch over the second port lagged by ~11 s under load on
        # 2026-12-22 (LQ-20261222T213847530), so it cannot order the two.
        landed, left = _landed_and_left(("D1",), ("D2", "D3"))
        print(f"SIMULATED (flight logs) D1 last airborne {landed:.2f}; delivery first "
              f"airborne {left:.2f} (GPS s)")
        assert left > landed, "the delivery left only after D1 was down"
    else:
        assert d1_down_at and up > d1_down_at[0], "the delivery left only after D1 was down"
    assert any(c in ("WAITING_FOR_LAUNCH_AREA", "WAITING_FOR_SEPARATION") for c in codes)
    kinds = [t for t, _ in _transitions(w)]
    assert "LANDING_REQUEST" in kinds or "WAITING_FOR_SEPARATION" in codes
    # Bring everyone home; nothing more is asserted about the delivery itself.
    async with w.h.factory() as s:
        mission = await s.get(Mission, w.mid)
        await w.h.orch._missions.rtl_all(s, mission, OPERATOR)
        await s.commit()
    await _all_home(w, timeout_s=MISSION_S)
    assert sid is not None and math.isfinite(up)

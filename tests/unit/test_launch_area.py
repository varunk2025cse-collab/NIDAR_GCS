"""Stage 1A: the shared launch area, its one reservation and its queue.

Pure logic against hand-made aircraft states (no simulator, no database).
The SITL runs of the same cases are in tests/integration/test_lq_launch_area.py.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import TelemetryFreshnessConfig
from app.core.freshness import FreshnessPolicy, TimedValue
from app.drone.types import Position
from app.services.launch_area import AreaState, Geometry, LaunchArea, Purpose, assess

PAD = (11.04, 77.06)
#: 1.5 m apart in latitude (the 3.7 m NIDAR launch area, pads 1-2 m apart).
STEP = 1.5 / 111_320
GEOMETRY = Geometry(horizontal_m=10.0, vertical_m=5.0)   # UNVALIDATED (the settings' defaults)


def _value(v: Any, age_s: float = 0.0) -> TimedValue[Any]:
    t: TimedValue[Any] = TimedValue()
    t.set(v)
    t.monotonic_at = time.monotonic() - age_s
    return t


def craft(slot: int, *, armed: bool = False, in_air: bool = False, alt: float = 0.0,
          mode: str = "STABILIZE", north_m: float = 0.0, connected: bool = True,
          age_s: float = 0.0) -> SimpleNamespace:
    lat = PAD[0] + slot * STEP + north_m / 111_320
    pos = Position(latitude=lat, longitude=PAD[1], absolute_altitude_m=900 + alt,
                   relative_altitude_m=alt)
    return SimpleNamespace(
        is_connected=connected, armed=_value(armed, age_s), in_air=_value(in_air, age_s),
        flight_mode=_value(mode, age_s), position=_value(pos, age_s))


class Fleet:
    def __init__(self, **states: SimpleNamespace) -> None:
        self.states = states
        self.policy = FreshnessPolicy(TelemetryFreshnessConfig())

    def state(self, drone_id: str) -> SimpleNamespace:
        return self.states[drone_id]


MEMBERS = ["D1", "D2", "D3"]


def parked() -> Fleet:
    return Fleet(D1=craft(0), D2=craft(1), D3=craft(2))


async def ask(area: LaunchArea, drone: str, purpose: Purpose = Purpose.SEARCH,
              climb: float = 30.0):
    return await area.request(drone, MEMBERS, purpose=purpose, climb_to_m=climb)


# --- what counts as clear ----------------------------------------------------
def test_parked_neighbours_1_5_m_away_do_not_block_a_launch() -> None:
    fleet = parked()
    found = assess("D1", MEMBERS, fleet.state, fleet.policy, 30.0, GEOMETRY)
    assert found.state is AreaState.AVAILABLE and found.clear


@pytest.mark.parametrize(("other", "expected"), [
    (dict(armed=True), AreaState.OCCUPIED),                                 # props may turn
    (dict(armed=True, in_air=True, alt=12.0, mode="GUIDED"), AreaState.OCCUPIED),  # climbing
    (dict(armed=True, in_air=True, alt=30.0, mode="LOITER"), AreaState.OCCUPIED),  # hovering
    (dict(armed=True, in_air=True, alt=20.0, mode="RTL", north_m=300), AreaState.CLEARANCE_PENDING),
    (dict(armed=True, in_air=True, alt=4.0, mode="LAND"), AreaState.CLEARANCE_PENDING),
    (dict(connected=False), AreaState.BLOCKED),                             # LQ-06
    (dict(age_s=20.0), AreaState.UNKNOWN),                                  # not current
])
def test_what_keeps_the_area_from_a_launch(other: dict[str, Any], expected: AreaState) -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, **other), D3=craft(2))
    found = assess("D1", MEMBERS, fleet.state, fleet.policy, 30.0, GEOMETRY)
    assert found.state is expected, found.reason
    assert not found.clear


def test_an_aircraft_flying_its_plan_away_from_the_pads_does_not_block() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, armed=True, in_air=True, alt=30.0, mode="AUTO",
                                         north_m=40.0), D3=craft(2))
    assert assess("D1", MEMBERS, fleet.state, fleet.policy, 30.0, GEOMETRY).clear


def test_the_reason_names_the_distances_as_unvalidated() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, armed=True, in_air=True, alt=30, mode="LOITER"),
                  D3=craft(2))
    found = assess("D1", MEMBERS, fleet.state, fleet.policy, 30.0, GEOMETRY)
    assert "unvalidated separation assumption" in found.reason


def test_the_launching_aircraft_must_itself_be_known_and_disarmed_on_the_ground() -> None:
    fleet = Fleet(D1=craft(0, age_s=20.0), D2=craft(1), D3=craft(2))
    assert assess("D1", MEMBERS, fleet.state, fleet.policy, 30.0, GEOMETRY).state \
        is AreaState.UNKNOWN


# --- the reservation ---------------------------------------------------------
async def test_lq01_three_requests_at_once_give_one_owner() -> None:
    area = LaunchArea(parked(), GEOMETRY)
    grants = [await ask(area, d) for d in ("D2", "D3", "D1")]
    assert [g.granted for g in grants] == [True, False, False]
    assert area.holder.drone_id == "D2"
    assert "D2 holds the launch area" in grants[1].reason


class _StuckTimeline:
    """A timeline whose write never finishes, like an insert waiting for the
    mission row that the dispatching caller holds locked."""

    def __init__(self) -> None:
        self.calls = 0

    async def record(self, **_: Any) -> None:
        self.calls += 1
        await asyncio.Event().wait()


async def test_lq01_truly_concurrent_requests_give_exactly_one_owner() -> None:
    area = LaunchArea(parked(), GEOMETRY)
    grants = await asyncio.gather(*(ask(area, d) for d in ("D1", "D2", "D3")))
    assert sum(g.granted for g in grants) == 1
    winner = next(d for d, g in zip(("D1", "D2", "D3"), grants, strict=True) if g.granted)
    assert area.holder.drone_id == winner


async def test_the_launch_path_never_waits_for_the_timeline_write() -> None:
    timeline = _StuckTimeline()
    area = LaunchArea(parked(), GEOMETRY, events=timeline)
    grant = await asyncio.wait_for(ask(area, "D1"), timeout=2.0)   # a deadlock would hang here
    assert grant.granted
    await asyncio.wait_for(area.taking_off("D1"), timeout=2.0)
    await asyncio.sleep(0)
    assert timeline.calls >= 2                        # the writes were started, in the background
    assert [h["transition"] for h in area.history][:2] == ["LAUNCH_REQUEST", "RESERVATION_GRANTED"]
    for task in list(area._writes):
        task.cancel()


async def test_lq12_a_duplicate_request_never_makes_a_second_owner() -> None:
    area = LaunchArea(parked(), GEOMETRY)
    assert (await ask(area, "D1")).granted
    again = await ask(area, "D1")
    assert not again.granted and again.duplicate
    assert area.holder.drone_id == "D1"


async def test_lq10_released_only_on_a_verified_climb() -> None:
    fleet = parked()
    area = LaunchArea(fleet, GEOMETRY)
    await ask(area, "D1")
    await area.taking_off("D1")
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=8.0, mode="GUIDED")
    assert not (await ask(area, "D2")).granted          # D1 still holds
    await area.climbed("D1")
    assert area.holder is None
    # Hovering at 30 m right above the pads it still keeps D2 down (UNVALIDATED distances).
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=30.0, mode="GUIDED")
    assert not (await ask(area, "D2")).granted
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=30.0, mode="AUTO", north_m=25)
    assert (await ask(area, "D2")).granted


async def test_lq04_a_takeoff_that_was_not_confirmed_holds_the_area_until_shown_clear() -> None:
    fleet = parked()
    clock = [0.0]
    area = LaunchArea(fleet, GEOMETRY, clock=lambda: clock[0])
    await ask(area, "D1")
    await area.taking_off("D1")
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=6.0, mode="GUIDED")
    await area.unconfirmed("D1", "takeoff not confirmed at the commanded height")
    clock[0] = 3600.0                                    # LQ-12: time frees nothing
    assert area.holder.phase is AreaState.CLEARANCE_PENDING
    assert not (await ask(area, "D2")).granted
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=29.0, mode="GUIDED")
    await ask(area, "D2")                                # D1 seen at height: released ...
    assert area.holder is None or area.holder.drone_id != "D1"


async def test_lq05_an_aircraft_that_will_not_disarm_never_frees_the_area() -> None:
    fleet = parked()
    area = LaunchArea(fleet, GEOMETRY)
    await ask(area, "D1")
    fleet.states["D1"] = craft(0, armed=True)            # armed, the disarm refused
    await area.stood_down("D1", "Abort/Recall before its takeoff")
    assert area.holder.drone_id == "D1" and area.holder.phase is AreaState.CLEARANCE_PENDING
    assert not (await ask(area, "D2")).granted
    fleet.states["D1"] = craft(0)                        # seen disarmed on the ground
    assert (await ask(area, "D2")).granted


async def test_lq06_lost_link_of_the_holder_keeps_the_area_held() -> None:
    fleet = parked()
    area = LaunchArea(fleet, GEOMETRY)
    await ask(area, "D1")
    fleet.states["D1"] = craft(0, armed=True, in_air=True, alt=5.0, connected=False)
    await area.unconfirmed("D1", "takeoff not confirmed")
    assert area.holder.drone_id == "D1"
    view = await area.view(MEMBERS, 30.0)
    assert view["state"] == "CLEARANCE_PENDING"
    assert not (await ask(area, "D2")).granted


async def test_lq07_a_landing_aircraft_keeps_new_launches_out_until_it_is_disarmed() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, armed=True, in_air=True, alt=3.0, mode="LAND"),
                  D3=craft(2))
    area = LaunchArea(fleet, GEOMETRY)
    assert not (await ask(area, "D1", Purpose.DELIVERY)).granted
    fleet.states["D2"] = craft(1, armed=True)            # touched down, not yet disarmed
    assert not (await ask(area, "D1", Purpose.DELIVERY)).granted
    fleet.states["D2"] = craft(1)
    assert (await ask(area, "D1", Purpose.DELIVERY)).granted
    kinds = [h["transition"] for h in area.history]
    assert "LANDING_REQUEST" in kinds and "LANDING_VERIFIED" in kinds


async def test_lq11_two_landings_at_once_are_reported_not_sequenced() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, armed=True, in_air=True, alt=20, mode="RTL"),
                  D3=craft(2, armed=True, in_air=True, alt=20, mode="RTL", north_m=200))
    area = LaunchArea(fleet, GEOMETRY)
    view = await area.view(MEMBERS, 30.0)
    assert view["landing"] == ["D2", "D3"]
    assert view["landing_sequencing"].startswith("NOT AVAILABLE")
    conflict = [h for h in area.history if h["transition"] == "LANDING_CONFLICT"]
    assert conflict and conflict[0]["aircraft"] == ["D2", "D3"]


async def test_the_queue_is_by_purpose_then_first_asked_never_by_name() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1), D3=craft(2, armed=True))   # D3 armed: all wait
    clock = [0.0]
    area = LaunchArea(fleet, GEOMETRY, clock=lambda: clock[0])
    await ask(area, "D1", Purpose.SEARCH)
    clock[0] = 1.0
    await ask(area, "D2", Purpose.DELIVERY)
    view = await area.view(MEMBERS, 30.0)
    assert [q["drone_id"] for q in view["queue"]] == ["D2", "D1"]      # delivery first
    fleet.states["D3"] = craft(2)
    clock[0] = 2.0
    assert not (await ask(area, "D1", Purpose.SEARCH)).granted         # D2 is ahead
    assert (await ask(area, "D2", Purpose.DELIVERY)).granted


async def test_a_request_that_stops_being_repeated_leaves_the_queue() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1), D3=craft(2, armed=True))
    clock = [0.0]
    area = LaunchArea(fleet, GEOMETRY, clock=lambda: clock[0], request_ttl_s=5.0)
    await ask(area, "D2", Purpose.DELIVERY)
    fleet.states["D3"] = craft(2)
    clock[0] = 10.0                                      # D2 stopped asking
    assert (await ask(area, "D1", Purpose.SEARCH)).granted


async def test_a_waiter_held_up_by_its_own_state_does_not_block_the_queue() -> None:
    fleet = Fleet(D1=craft(0), D2=craft(1, age_s=20.0), D3=craft(2))
    area = LaunchArea(fleet, GEOMETRY)
    assert not (await ask(area, "D2", Purpose.DELIVERY)).granted
    # D2's *own* state is unknown -- it still makes D1 wait (unknown is not clear) ...
    assert not (await ask(area, "D1", Purpose.SEARCH)).granted
    fleet.states["D2"] = craft(1, connected=True)
    assert (await ask(area, "D2", Purpose.DELIVERY)).granted


async def test_lq13_after_a_restart_the_area_is_judged_again_from_telemetry() -> None:
    # The reservation lives in memory; a new process starts with no holder,
    # but an aircraft still climbing out of the area keeps it occupied.
    fleet = Fleet(D1=craft(0, armed=True, in_air=True, alt=10, mode="GUIDED"), D2=craft(1),
                  D3=craft(2))
    fresh = LaunchArea(fleet, GEOMETRY)
    assert fresh.holder is None
    assert not (await ask(fresh, "D2")).granted
    assert (await fresh.view(MEMBERS, 30.0))["state"] == "OCCUPIED"

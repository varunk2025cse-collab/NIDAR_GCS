"""Delivery flights kept apart from other aircraft: the pure rules."""

from __future__ import annotations

import math
import uuid

import pytest

from app.core.enums import MissionState
from app.core.geo import destination_point, segment_distance_m
from app.drone.ardupilot_config import ReturnSettings
from app.models.mission import Mission
from app.services.preflight import PreflightReport, PreflightService
from app.services.separation import (
    Flight,
    Leg,
    altitude_steps,
    column,
    conflict,
    return_ceiling_m,
    there_and_back,
    way_home,
)

BASE = (11.0, 77.0)
LEVEL = ReturnSettings(0.0, 0.0)  # returns at its current altitude


def at(north, east):
    p = destination_point(*BASE, 0.0, north)
    return destination_point(p.latitude, p.longitude, 90.0, east).as_tuple()


def flight(name, home, target, altitude, *, rtl=LEVEL):
    return Flight(name, there_and_back(home, 0.0, target, 10.0, altitude, home, rtl,
                                       level_first=True), delivery=True)


def meet(a, b):
    one = conflict(a, b, horizontal_m=10.0, vertical_m=5.0)
    assert (one is None) == (conflict(b, a, horizontal_m=10.0, vertical_m=5.0) is None)
    return one


def test_segment_distance() -> None:
    d = segment_distance_m
    assert d(at(0, 0), at(100, 0), at(50, -20), at(50, 20)) == 0.0, "they cross"
    assert d(at(0, 0), at(100, 0), at(0, 12), at(100, 12)) == pytest.approx(12, abs=0.1)
    assert d(at(0, 0), at(100, 0), at(130, 0), at(130, 0)) == pytest.approx(30, abs=0.1)
    assert d(at(0, 0), at(0, 0), at(3, 4), at(3, 4)) == pytest.approx(5, abs=0.1)


def test_paths_apart_may_share_an_altitude() -> None:
    assert meet(flight("A", at(0, 0), at(200, 0), 25.0),
                flight("B", at(0, 40), at(200, 60), 25.0)) is None


def test_crossing_paths_need_the_vertical_separation() -> None:
    a = flight("A", at(0, 0), at(200, 100), 25.0)
    assert "A" in meet(flight("B", at(0, 100), at(200, 0), 25.0), a)
    assert meet(flight("B", at(0, 100), at(200, 0), 29.0), a)
    assert meet(flight("B", at(0, 100), at(200, 0), 30.0), a) is None


def test_a_descent_through_the_lower_path_is_a_conflict() -> None:
    """Altitude alone does not separate: B is 25 m above A's path but comes
    down through it at its survivor."""
    a = flight("A", at(0, 0), at(300, 0), 25.0)
    assert meet(flight("B", at(100, 60), at(150, 3), 50.0), a)
    assert meet(flight("B", at(100, 60), at(150, 15), 50.0), a) is None


def test_a_landing_through_the_lower_path_is_a_conflict() -> None:
    a = flight("A", at(0, 0), at(300, 0), 25.0)
    assert meet(flight("B", at(0, 5), at(100, 80), 50.0), a), "pads 5 m apart"
    assert meet(flight("B", at(0, 15), at(100, 80), 50.0), a) is None


def test_the_return_altitude_counts_and_unread_is_not_clear() -> None:
    for altitude, climb, ceiling in ((0.0, 0.0, 25.0), (15.0, 0.0, 25.0), (40.0, 0.0, 40.0),
                                     (15.0, 8.0, 33.0), (40.0, 8.0, 40.0), (0.0, -1.0, 25.0)):
        assert return_ceiling_m(25.0, ReturnSettings(altitude, climb)) == ceiling
    assert return_ceiling_m(25.0, None) == math.inf
    b = flight("B", at(0, 100), at(200, 0), 35.0)
    # The other flies at 35 m: a return from 25 m may climb to 30 m, no higher.
    for rtl, meets in ((LEVEL, False), (ReturnSettings(30.0, 5.0), False),
                       (ReturnSettings(40.0, 0.0), True), (ReturnSettings(0.0, 8.0), True),
                       (None, True)):
        assert bool(meet(flight("A", at(0, 0), at(200, 100), 25.0, rtl=rtl), b)) is meets, rtl


def test_an_airborne_start_may_be_at_any_altitude_on_its_way() -> None:
    scout = Flight("S", (Leg(at(100, -50), at(100, 50), 30.0, 30.0),))
    legs = {first: there_and_back(at(0, 0), 32.0, at(200, 0), 10.0, 25.0, at(0, 0), LEVEL,
                                  level_first=first) for first in (False, True)}
    assert meet(Flight("A", legs[False]), scout), "sinks across the scout's altitude"
    assert meet(Flight("A", legs[True]), scout) is None, "straight down first"


def test_a_near_neighbour_on_hold_may_be_left_but_not_passed_closer() -> None:
    near = Flight("N", (column(at(0, 6), 25.0, 25.0),), holding=True)
    away = Flight("A", way_home(at(0, 0), 25.0, 25.0, at(0, -50), LEVEL))
    past = Flight("A", way_home(at(0, 0), 25.0, 25.0, at(0, 50), LEVEL))
    limits = {"horizontal_m": 10.0, "vertical_m": 5.0}
    assert conflict(away, near, **limits) is None
    assert conflict(past, near, **limits)
    back = Flight("A", way_home(at(200, 0), 25.0, 25.0, at(0, 0), LEVEL))
    assert conflict(back, near, **limits) is None, "beside the pad it returns to"
    over = Flight("A", way_home(at(0, 200), 25.0, 25.0, at(0, 0), LEVEL))
    assert conflict(over, near, **limits), "but not over the neighbour"
    assert conflict(away, Flight("N", near.legs), **limits), "only for one that holds still"


def test_unknown_conflicts_with_everything() -> None:
    assert "home is unknown" in meet(flight("A", at(0, 0), at(200, 0), 25.0),
                                     Flight("X", unknown="its home is unknown"))


def test_altitudes_only_go_up_and_stay_off_the_search_altitude() -> None:
    assert altitude_steps(25.0, 5.0, 3, 30.0) == [25.0, 35.0, 40.0]
    assert altitude_steps(25.0, 5.0, 2, None) == [25.0, 30.0, 35.0]
    assert altitude_steps(30.0, 5.0, 2, 30.0) == [30.0, 35.0, 40.0]


@pytest.mark.parametrize("delivery,warned", [(25.0, False), (28.0, True), (30.0, True),
                                             (None, False)])
async def test_preflight_warns_when_the_planned_altitudes_are_too_close(
        settings, delivery, warned) -> None:
    preflight = PreflightService.__new__(PreflightService)
    preflight._settings = settings
    mission = Mission(id=uuid.uuid4(), name="SYNTHETIC", state=MissionState.READY,
                      search_altitude_m=30.0, delivery_altitude_m=delivery, max_duration_s=600)
    report = PreflightReport(mission_id=mission.id)
    await preflight._check_mission_configuration(None, mission, report)
    assert ("DELIVERY_ALTITUDE_SEPARATION" in [c.check for c in report.warnings]) is warned

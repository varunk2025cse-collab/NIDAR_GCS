"""Keeping delivery flights apart from every other aircraft (pure rules).

A different altitude is not enough by itself: an aircraft that descends to a
survivor, climbs away, takes off or lands passes through the altitudes below
it. So a flight is described by everything it may occupy -- level legs and
vertical columns, each a horizontal line with an altitude range -- and two
flights are apart only if, everywhere, they are separated horizontally *or*
vertically. No timing is assumed: legs count for as long as the flight lasts.

What is not known is never treated as clear. An unread return altitude
(``RTL_ALT``, ``RTL_CLIMB_MIN``) makes the way home occupy every altitude above the plan's; an
aircraft whose position or home is unknown conflicts with everything.

Altitudes are relative to each aircraft's home, as in its plan. No I/O.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from app.core.geo import segment_distance_m
from app.drone.ardupilot_config import ReturnSettings

Point = tuple[float, float]  # (latitude, longitude)


@dataclass(frozen=True, slots=True)
class Leg:
    a: Point
    b: Point
    low_m: float
    high_m: float
    #: Extra horizontal extent around the line (a re-look pattern).
    radius_m: float = 0.0


@dataclass(frozen=True, slots=True)
class Flight:
    drone_id: str
    legs: tuple[Leg, ...] = ()
    #: Set when the aircraft only holds its position. One holding closer than
    #: the limit to where a flight starts or ends does not stop that flight,
    #: but the flight may not pass it any closer than that.
    holding: bool = False
    #: Why the space it occupies cannot be told.
    unknown: str | None = None
    #: It flies an orchestrated kit delivery.
    delivery: bool = False


def column(at: Point, low_m: float, high_m: float, radius_m: float = 0.0) -> Leg:
    return Leg(at, at, min(low_m, high_m), max(low_m, high_m), radius_m)


def return_ceiling_m(altitude_m: float, rtl: ReturnSettings | None) -> float:
    """Highest altitude of a return started at ``altitude_m``. ArduPilot climbs
    to RTL_ALT, or by RTL_CLIMB_MIN if that ends higher (less close to home),
    and never descends to it. Unread = unbounded."""
    if rtl is None:
        return math.inf
    return max(altitude_m + max(0.0, rtl.climb_min_m), rtl.altitude_m)


def way_home(start: Point, low_m: float, high_m: float, home: Point,
             rtl: ReturnSettings | None) -> tuple[Leg, ...]:
    ceiling = return_ceiling_m(high_m, rtl)
    return (Leg(start, home, low_m, ceiling), column(home, 0.0, ceiling))


def there_and_back(
    start: Point, start_altitude_m: float, target: Point, lowest_m: float, altitude_m: float,
    home: Point, rtl: ReturnSettings | None, *, level_first: bool = False, radius_m: float = 0.0,
) -> tuple[Leg, ...]:
    """Everything a flight to ``target`` and home may occupy. ``level_first``:
    it changes altitude straight up or down before leaving (always so from the
    ground); otherwise the whole leg may be at any altitude in between."""
    if level_first:
        out = (column(start, start_altitude_m, altitude_m),
               Leg(start, target, altitude_m, altitude_m))
    else:
        out = (Leg(start, target, min(start_altitude_m, altitude_m),
                   max(start_altitude_m, altitude_m)),)
    return (*out, column(target, lowest_m, altitude_m, radius_m),
            *way_home(target, altitude_m, altitude_m, home, rtl))


def conflict(mine: Flight, other: Flight, *, horizontal_m: float,
             vertical_m: float) -> str | None:
    """Why the two flights may meet; None when they are shown apart."""
    for f in (mine, other):
        if f.unknown:
            return f"{f.drone_id}: {f.unknown}"
    limit = horizontal_m
    if other.holding and mine.legs:
        # A neighbour holding next to where this aircraft is, or next to the pad
        # it must come back to anyway (adjacent pads): waiting would not help.
        for end in (mine.legs[0].a, mine.legs[-1].b):
            for o in other.legs:
                limit = min(limit, max(0.0, segment_distance_m(end, end, o.a, o.b) - 0.5))
    for m in mine.legs:
        for o in other.legs:
            gap = max(m.low_m - o.high_m, o.low_m - m.high_m)
            if gap >= vertical_m - 1e-6:
                continue
            distance = segment_distance_m(m.a, m.b, o.a, o.b) - m.radius_m - o.radius_m
            if distance < limit:
                return (f"its flight would pass {max(0.0, distance):.0f} m from "
                        f"{other.drone_id}'s with less than {vertical_m:g} m of height "
                        "between them")
    return None


def first_conflict(mine: Flight, others: Iterable[Flight], *, horizontal_m: float,
                   vertical_m: float) -> tuple[str, str] | None:
    """(aircraft, reason) of the first conflict."""
    for other in others:
        why = conflict(mine, other, horizontal_m=horizontal_m, vertical_m=vertical_m)
        if why is not None:
            return other.drone_id, why
    return None


def altitude_steps(base_m: float, step_m: float, count: int,
                   search_altitude_m: float | None) -> list[float]:
    """The reviewed altitude first, then higher ones. Never lower: the
    reviewed altitude is what was judged clear of the ground and obstacles.
    A raised one also stays off the search altitude, where scouts may be sent
    while the delivery is in the air."""
    raised = [base_m + step_m * n for n in range(1, count + 1)]
    return [base_m, *(a for a in raised if search_altitude_m is None
                      or abs(a - search_altitude_m) >= step_m - 1e-6)]

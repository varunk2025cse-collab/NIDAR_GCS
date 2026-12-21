"""Stage E4: automatic re-look of an unconfirmed survivor (pure rules).

A survivor seen once (one counted sighting), or located worse than the
confirmation limit, stays ``VALIDATING``. Instead of asking a person to
confirm it, the orchestrator creates one ``VERIFY_DETECTION`` task: another
aircraft (preferred) or the same one after the independence gap flies a small
pattern over the fused position, and the companion reports what it sees. Only
a new *counted* sighting (Stage E1 rules) can change the survivor; the re-look
itself never confirms anything.

This module holds the geometry and the bounded-attempt rules, with no I/O, so
D2's cost estimate (``eligibility_facts.task_facts``) and the dispatched plan
(``MissionOrchestrator._build_plan``) use exactly the same pattern.

The pattern: the fused position, then the four corners of a square centred on
it, closing on the first corner. The square's half-side follows the location
uncertainty (clamped), so a poor fix is covered by a wider box. When the fix
is worse than the confirmation limit (or unknown), the pattern is flown lower
than the search altitude, for a closer look and a tighter geolocation.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.geo import destination_point, haversine_m

RELOOK_POLICY_VERSION = "E4-relook-1"


@dataclass(frozen=True, slots=True)
class PatternGeometry:
    """Fixed geometry of the verification pattern (code constants, reviewed with
    the policy; not operator settings)."""

    min_half_side_m: float = 10.0
    max_half_side_m: float = 60.0
    #: Pattern altitude for a poor fix: this fraction of the search altitude...
    low_altitude_factor: float = 2.0 / 3.0
    #: ...but never below this (relative to home).
    min_altitude_m: float = 15.0
    speed_mps: float = 4.0
    acceptance_radius_m: float = 3.0


DEFAULT_GEOMETRY = PatternGeometry()


@dataclass(frozen=True, slots=True)
class VerificationPattern:
    points: tuple[tuple[float, float], ...]
    half_side_m: float
    path_m: float
    speed_mps: float
    acceptance_radius_m: float
    #: True when the fix is worse than the limit or unknown: flown lower.
    poor_fix: bool

    @property
    def start(self) -> tuple[float, float]:
        return self.points[0]

    @property
    def end(self) -> tuple[float, float]:
        return self.points[-1]


def verification_pattern(
    latitude: float, longitude: float, accuracy_m: float | None, max_accuracy_m: float,
    geometry: PatternGeometry = DEFAULT_GEOMETRY,
) -> VerificationPattern:
    """The pattern over a fused position. An unknown accuracy is treated as the
    worst case (widest box, poor fix), never as a good one."""
    poor = accuracy_m is None or accuracy_m > max_accuracy_m
    size = geometry.max_half_side_m if accuracy_m is None else accuracy_m
    half = max(geometry.min_half_side_m, min(geometry.max_half_side_m, float(size)))
    corner = half * math.sqrt(2.0)
    corners = [destination_point(latitude, longitude, bearing, corner).as_tuple()
               for bearing in (45.0, 135.0, 225.0, 315.0)]
    points = ((latitude, longitude), *corners, corners[0])
    path = sum(haversine_m(a[0], a[1], b[0], b[1])
               for a, b in zip(points, points[1:], strict=False))
    return VerificationPattern(points=points, half_side_m=half, path_m=path,
                               speed_mps=geometry.speed_mps,
                               acceptance_radius_m=geometry.acceptance_radius_m,
                               poor_fix=poor)


def pattern_altitude_m(
    search_altitude_m: float | None, poor_fix: bool,
    geometry: PatternGeometry = DEFAULT_GEOMETRY,
) -> float | None:
    """Search altitude for a good fix; lower for a poor one, but not below the
    minimum and never above the search altitude. None when the mission has no
    search altitude: no altitude is invented."""
    if search_altitude_m is None or search_altitude_m <= 0:
        return None
    if not poor_fix:
        return float(search_altitude_m)
    low = max(geometry.min_altitude_m, search_altitude_m * geometry.low_altitude_factor)
    return float(min(search_altitude_m, low))


def new_sightings(
    before: Iterable[Iterable[str]], now: Iterable[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Counted sightings (aircraft, track) present now and not when the re-look
    task was created."""
    seen = {tuple(x) for x in before}
    return [key for key in now if tuple(key) not in seen]


@dataclass(frozen=True, slots=True)
class RelookPolicy:
    #: Re-look tasks per survivor (per reopening after LOST). After the last
    #: one ends without confirmation the survivor is recorded LOST.
    max_attempts: int = 2
    #: A re-look task not resolved within this time from its creation ends
    #: FAILED, whatever its state (bounded wait for an aircraft, the gate,
    #: the flight).
    timeout_s: float = 900.0
    #: After the pattern is flown, wait this long for the companion's report
    #: (tracks need several frames; the link may lag) before ending FAILED.
    grace_s: float = 30.0
    geometry: PatternGeometry = DEFAULT_GEOMETRY

    def timed_out(self, created_at: datetime | None, now: datetime) -> bool:
        return created_at is not None and now - created_at > timedelta(seconds=self.timeout_s)

    def grace_over(self, flown_at: datetime | None, now: datetime) -> bool:
        return flown_at is not None and now - flown_at > timedelta(seconds=self.grace_s)


def choose_relook_aircraft(ranking: Iterable[object], seen_by: Iterable[str]) -> object | None:
    """From D2's ranked *eligible* candidates (best first), prefer an aircraft
    that has not already sighted this survivor; otherwise the best one (a
    revisit by the same aircraft, which counts only after the independence
    gap). Eligibility itself is D2's alone: nothing here can add an aircraft."""
    ranked = list(ranking)
    if not ranked:
        return None
    seen = {str(s) for s in seen_by}
    fresh = next((r for r in ranked if str(getattr(r, "drone_uuid", "")) not in seen), None)
    return fresh if fresh is not None else ranked[0]

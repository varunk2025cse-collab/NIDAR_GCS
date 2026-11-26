"""Detection evidence: location quality and independent-sighting policy.

Two questions the survivor workflow asks of every detection, kept here as pure
functions so they are testable without a database:

* **How good is this location?** VALID / APPROXIMATE / UNCERTAIN / UNAVAILABLE,
  from the position error estimate -- never from the classifier confidence.
* **How many *independent* sightings support this survivor?** Thirty frames
  of the same person from one scout a second apart are one sighting, not
  thirty. Sightings are independent when they come from different aircraft,
  or from the same aircraft at least ``gap_s`` apart (a revisit).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum


class LocationQuality(StrEnum):
    VALID = "VALID"                # well enough located to fly to
    APPROXIMATE = "APPROXIMATE"    # usable for search, not for a delivery drop
    UNCERTAIN = "UNCERTAIN"        # error too large, or not known
    UNAVAILABLE = "UNAVAILABLE"    # no ground position at all


def location_quality(accuracy_m: float | None, *, has_position: bool,
                     valid_max_m: float, approximate_max_m: float) -> LocationQuality:
    if not has_position:
        return LocationQuality.UNAVAILABLE
    if accuracy_m is None:
        return LocationQuality.UNCERTAIN  # a position without an error bar is not trusted
    if accuracy_m <= valid_max_m:
        return LocationQuality.VALID
    if accuracy_m <= approximate_max_m:
        return LocationQuality.APPROXIMATE
    return LocationQuality.UNCERTAIN


def independent_sightings(sightings: Iterable[tuple[str, datetime]], gap_s: float) -> int:
    """Count independent sightings among (aircraft id, detected_at) pairs.

    Per aircraft, a sighting counts only if it is at least ``gap_s`` after
    that aircraft's previous *counted* sighting. Different aircraft always
    count separately. Track ids are deliberately not used: a tracker that
    splits one person into two tracks would otherwise double the evidence.
    """
    last_counted: dict[str, datetime] = {}
    count = 0
    for drone, at in sorted(sightings, key=lambda s: s[1]):
        previous = last_counted.get(drone)
        if previous is None or (at - previous).total_seconds() >= gap_s:
            last_counted[drone] = at
            count += 1
    return count

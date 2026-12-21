"""Stage F2: the geometry of an orchestrated delivery flight.

Three waypoints over the survivor's estimated position, then return to
launch (added by the adapter):

    0  transit   -- above the survivor at the delivery (transit) altitude
    1  drop      -- straight down to the drop height, then HOLD for hold_s:
                    the only window in which the GCS may release (F3)
    2  climb     -- back up to the transit altitude
    (RTL)

Indices are positions among the plan's NAV waypoints, the numbering mission
progress reports. Pure: no I/O, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.config import DeliveryFlightConfig
from app.drone.types import MissionItemSpec

#: Offsets of the three waypoints within the delivery segment.
TRANSIT, DROP, CLIMB = 0, 1, 2
ITEM_COUNT = 3


@dataclass(frozen=True, slots=True)
class DeliveryPlan:
    latitude: float
    longitude: float
    transit_altitude_m: float
    drop_height_m: float
    hold_s: float
    items: tuple[MissionItemSpec, ...]

    def segment(self, start: int) -> dict[str, Any]:
        """Where the delivery sits in a dispatched plan (for verification)."""
        return {"start": start, "end": start + ITEM_COUNT, "drop_index": start + DROP,
                "offset": 0, "total": ITEM_COUNT,
                "target": {"latitude": self.latitude, "longitude": self.longitude},
                "transit_altitude_m": self.transit_altitude_m,
                "drop_height_m": self.drop_height_m, "hold_s": self.hold_s}


def delivery_plan(latitude: float, longitude: float, transit_altitude_m: float | None,
                  cfg: DeliveryFlightConfig, cruise_speed_mps: float) -> DeliveryPlan | None:
    """None when there is no transit altitude, or it would not be above the
    drop height: no altitude is invented."""
    if transit_altitude_m is None or transit_altitude_m <= cfg.drop_height_m:
        return None
    transit = MissionItemSpec(latitude=latitude, longitude=longitude,
                              relative_altitude_m=float(transit_altitude_m),
                              speed_mps=float(cruise_speed_mps), acceptance_radius_m=3.0)
    drop = MissionItemSpec(latitude=latitude, longitude=longitude,
                           relative_altitude_m=float(cfg.drop_height_m),
                           speed_mps=float(cfg.approach_speed_mps),
                           acceptance_radius_m=float(cfg.drop_acceptance_radius_m),
                           is_fly_through=False, loiter_time_s=float(cfg.hold_s))
    climb = MissionItemSpec(latitude=latitude, longitude=longitude,
                            relative_altitude_m=float(transit_altitude_m),
                            speed_mps=float(cfg.approach_speed_mps), acceptance_radius_m=3.0)
    return DeliveryPlan(latitude, longitude, float(transit_altitude_m), cfg.drop_height_m,
                        cfg.hold_s, (transit, drop, climb))

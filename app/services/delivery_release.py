"""The conditions for releasing a kit (Stage F3).

One pure function, two callers: the orchestrator, when it decides to release,
and the command service, as the precondition of RELEASE_PAYLOAD immediately
before anything is transmitted. Both therefore apply the same rule to the
telemetry of their own moment.

A condition that cannot be shown is not met: missing or stale telemetry
refuses the release. Nothing here estimates where the kit lands.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.core.enums import TelemetryStatus
from app.core.geo import haversine_m
from app.drone.flight_modes import ModeMeaning, meaning

MIN_GPS_FIX_TYPE = 3  # a 3D fix


@dataclass(frozen=True, slots=True)
class ReleaseWindow:
    """Where the aircraft must be, and how still, for a release."""

    latitude: float
    longitude: float
    height_m: float
    radius_m: float
    height_tolerance_m: float
    max_ground_speed_mps: float
    max_vertical_speed_mps: float

    def as_parameters(self) -> dict[str, float]:
        return {"latitude": self.latitude, "longitude": self.longitude,
                "height_m": self.height_m, "radius_m": self.radius_m,
                "height_tolerance_m": self.height_tolerance_m,
                "max_ground_speed_mps": self.max_ground_speed_mps,
                "max_vertical_speed_mps": self.max_vertical_speed_mps}

    @classmethod
    def from_parameters(cls, value: Any) -> ReleaseWindow | None:
        """None unless every limit is present, finite and usable."""
        if not isinstance(value, dict):
            return None
        try:
            window = cls(**{k: float(value[k]) for k in cls.__dataclass_fields__})
        except (KeyError, TypeError, ValueError):
            return None
        limits = (window.height_m, window.radius_m, window.height_tolerance_m,
                  window.max_ground_speed_mps, window.max_vertical_speed_mps)
        if (not all(map(math.isfinite, (window.latitude, window.longitude, *limits)))
                or min(limits) <= 0):
            return None
        return window


@dataclass(frozen=True, slots=True)
class ReleaseReport:
    failures: tuple[str, ...]
    observed: dict[str, Any]

    @property
    def ok(self) -> bool:
        return not self.failures


@dataclass(frozen=True, slots=True)
class PositionSample:
    latitude: float
    longitude: float
    height_m: float | None
    at: datetime

    @classmethod
    def latest(cls, state: Any) -> PositionSample | None:
        value, at = state.position.value, state.position.wall_at
        if value is None or at is None:
            return None
        return cls(value.latitude, value.longitude, value.relative_altitude_m, at)

    @classmethod
    def from_observed(cls, observed: Any) -> PositionSample | None:
        """The position recorded when the release was decided (F3)."""
        try:
            at = datetime.fromisoformat(observed["position_at"])
            return cls(float(observed["latitude"]), float(observed["longitude"]),
                       float(observed["height_m"]), at)
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class DeliveryEvidence:
    shown: bool
    detail: str
    evidence: dict[str, Any]


def delivery_evidence(
    window: ReleaseWindow, accepted_at: datetime | None, before: PositionSample | None,
    after: PositionSample | None, max_offset_s: float,
) -> DeliveryEvidence:
    """Was the aircraft at the drop point when the release was accepted? (F4)

    Decided on the one position nearest in time that may be used: the first
    received after the acceptance, else the one the release was decided on.
    Either counts only within ``max_offset_s`` of the acceptance. A later
    position that shows the aircraft elsewhere is never overruled by the
    earlier one."""
    if accepted_at is None:
        return DeliveryEvidence(False, "the time of the acceptance is not known", {})
    limit = timedelta(seconds=max_offset_s)
    source, sample = next(
        ((name, s) for name, s in (("AFTER_ACCEPTANCE", after), ("BEFORE_COMMAND", before))
         if s is not None and abs(s.at - accepted_at) <= limit), (None, None))
    if sample is None:
        return DeliveryEvidence(
            False, f"no position within {max_offset_s:g} s of the acceptance", {})
    distance = haversine_m(sample.latitude, sample.longitude,
                           window.latitude, window.longitude)
    evidence = {
        "position_source": source, "position_at": sample.at.isoformat(),
        "position_offset_s": round((sample.at - accepted_at).total_seconds(), 2),
        "latitude": sample.latitude, "longitude": sample.longitude,
        "height_m": sample.height_m, "distance_m": round(distance, 2),
        "radius_m": window.radius_m, "drop_height_m": window.height_m,
        "height_tolerance_m": window.height_tolerance_m,
    }
    inside = (sample.height_m is not None and distance <= window.radius_m
              and abs(sample.height_m - window.height_m) <= window.height_tolerance_m)
    where = f"{distance:.1f} m from the drop point at height " + (
        f"{sample.height_m:.1f} m" if sample.height_m is not None else "unknown")
    return DeliveryEvidence(inside, where if inside else f"the aircraft was {where}", evidence)


def release_report(state: Any, policy: Any, window: ReleaseWindow) -> ReleaseReport:
    """Every condition on live telemetry, with what was observed."""
    failures: list[str] = []
    observed: dict[str, Any] = {"flight_mode": state.flight_mode.value}
    if not state.is_commandable:
        failures.append(f"link is {state.connection_state}")
    if state.in_air.value is not True:
        failures.append("the aircraft does not report being in the air")
    # AUTO: still holding inside the plan that takes it home afterwards.
    if meaning(state.flight_mode.value) is not ModeMeaning.PLAN:
        failures.append(f"not flying its plan (mode {state.flight_mode.value})")

    position = state.position.value
    if (position is None or position.relative_altitude_m is None
            or policy.status("position", state.position) is not TelemetryStatus.FRESH):
        failures.append("no fresh position")
    else:
        distance = haversine_m(position.latitude, position.longitude,
                               window.latitude, window.longitude)
        height = position.relative_altitude_m
        observed.update(latitude=position.latitude, longitude=position.longitude,
                        height_m=height, distance_m=round(distance, 2),
                        position_at=state.position.wall_at.isoformat()
                        if state.position.wall_at else None)
        if not distance <= window.radius_m:
            failures.append(f"{distance:.1f} m from the drop point "
                            f"(limit {window.radius_m:g} m)")
        if not abs(height - window.height_m) <= window.height_tolerance_m:
            failures.append(f"height {height:.1f} m, drop height {window.height_m:g} m "
                            f"(limit ±{window.height_tolerance_m:g} m)")

    # An autopilot goes on reporting an estimated position for a while after its
    # GPS is lost. Only a position that rests on a fix counts.
    gps = state.gps.value
    if gps is None or policy.status("gps", state.gps) is not TelemetryStatus.FRESH:
        failures.append("no fresh GPS report")
    else:
        observed["gps_fix_type"] = gps.fix_type
        if gps.fix_type < MIN_GPS_FIX_TYPE:
            failures.append(f"no 3D GPS fix ({gps.fix_type_name})")

    velocity = state.velocity.value
    if (velocity is None
            or policy.status("velocity", state.velocity) is not TelemetryStatus.FRESH):
        failures.append("no fresh velocity")
    else:
        ground, vertical = velocity.ground_speed_mps, abs(velocity.vertical_speed_mps)
        observed.update(ground_speed_mps=round(ground, 2), vertical_speed_mps=round(vertical, 2))
        if not ground <= window.max_ground_speed_mps:
            failures.append(f"ground speed {ground:.1f} m/s "
                            f"(limit {window.max_ground_speed_mps:g} m/s)")
        if not vertical <= window.max_vertical_speed_mps:
            failures.append(f"vertical speed {vertical:.1f} m/s "
                            f"(limit {window.max_vertical_speed_mps:g} m/s)")
    return ReleaseReport(tuple(failures), observed)

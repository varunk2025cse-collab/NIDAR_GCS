"""Plausibility checks on telemetry before it is believed.

MAVSDK reports a value it does not have as NaN, and a flight controller with
no GPS fix may report a position of (0, 0). Stored as-is, either would be
rendered as a measurement -- an aircraft "at" Null Island, a battery at "nan
%". These checks sit between the transport and :class:`DroneState`:

* A sample whose essential content is unusable is **rejected**: it is not
  stored, the previous value keeps ageing toward STALE / NO_DATA, and the
  rejection is counted so a misbehaving stream is visible.
* An optional field that is unusable inside an otherwise good sample is set to
  ``None`` -- never to zero.

The bounds are deliberately wide. Their job is to catch encodings that cannot
be physical, not to second-guess a real reading; safety thresholds live in the
safety engine.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from app.drone.types import (
    Attitude,
    Battery,
    GpsInfo,
    HealthReport,
    MissionProgress,
    Position,
    Velocity,
)

#: Altitude envelope (m). Relative: below the home point to well above any
#: rescue flight. Absolute (AMSL): Dead Sea shore to above any ArduPilot multirotor.
RELATIVE_ALTITUDE_M = (-1000.0, 10000.0)
ABSOLUTE_ALTITUDE_M = (-500.0, 12000.0)
#: Any velocity component beyond this is an encoding fault for these airframes.
MAX_SPEED_COMPONENT_MPS = 150.0
MAX_BATTERY_VOLTAGE_V = 100.0
MAX_BATTERY_CURRENT_A = 1000.0
MAX_SATELLITES = 100
#: MAVLink GPS_FIX_TYPE runs 0 (no GPS) to 8 (PPP).
GPS_FIX_TYPES = range(0, 9)


@dataclass(frozen=True, slots=True)
class Checked:
    """A validated sample, or the reason it was refused."""

    value: Any | None
    rejected: str | None = None

    @property
    def ok(self) -> bool:
        return self.rejected is None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _is_int(value: Any) -> bool:
    # bool is an int subclass; True is not a satellite count.
    return isinstance(value, int) and not isinstance(value, bool)


def _within(value: Any, low: float, high: float) -> float | None:
    f = _finite(value)
    return f if f is not None and low <= f <= high else None


def check_position(p: Any) -> Checked:
    if not isinstance(p, Position):
        return Checked(None, f"not a position: {type(p).__name__}")
    lat = _within(p.latitude, -90.0, 90.0)
    lon = _within(p.longitude, -180.0, 180.0)
    if lat is None or lon is None:
        return Checked(None, f"latitude/longitude invalid: {p.latitude!r}, {p.longitude!r}")
    if lat == 0.0 and lon == 0.0:
        # What an autopilot without a fix commonly reports. Not a place.
        return Checked(None, "position is exactly (0, 0); no valid fix")
    return Checked(
        Position(
            latitude=lat,
            longitude=lon,
            relative_altitude_m=_within(p.relative_altitude_m, *RELATIVE_ALTITUDE_M),
            absolute_altitude_m=_within(p.absolute_altitude_m, *ABSOLUTE_ALTITUDE_M),
        )
    )


def check_velocity(v: Any) -> Checked:
    if not isinstance(v, Velocity):
        return Checked(None, f"not a velocity: {type(v).__name__}")
    parts = [_within(c, -MAX_SPEED_COMPONENT_MPS, MAX_SPEED_COMPONENT_MPS)
             for c in (v.north_mps, v.east_mps, v.down_mps)]
    if any(c is None for c in parts):
        return Checked(None, f"velocity component invalid: {v!r}")
    return Checked(Velocity(*parts))  # type: ignore[arg-type]


def check_attitude(a: Any) -> Checked:
    if not isinstance(a, Attitude):
        return Checked(None, f"not an attitude: {type(a).__name__}")
    roll = _within(a.roll_deg, -180.0, 180.0)
    pitch = _within(a.pitch_deg, -90.0, 90.0)
    yaw = _within(a.yaw_deg, -360.0, 360.0)
    if roll is None or pitch is None or yaw is None:
        return Checked(None, f"attitude invalid: {a!r}")
    return Checked(Attitude(roll, pitch, yaw))


def check_heading(h: Any) -> Checked:
    f = _finite(h)
    if f is None or not -360.0 <= f <= 720.0:
        return Checked(None, f"heading invalid: {h!r}")
    return Checked(f % 360.0)


def check_battery(b: Any) -> Checked:
    if not isinstance(b, Battery):
        return Checked(None, f"not a battery report: {type(b).__name__}")
    # Never refused as a whole: a report with no usable charge is the autopilot
    # saying "battery present, charge unknown". Refusing it would leave the
    # previous percentage on screen until it aged out; storing it with None
    # fields lets the safety engine raise BATTERY_NO_PERCENT instead.
    percent = _within(b.remaining_percent, 0.0, 100.0)
    voltage = _within(b.voltage_v, 0.0, MAX_BATTERY_VOLTAGE_V)
    return Checked(
        replace(
            b,
            remaining_percent=percent,
            voltage_v=voltage,
            current_a=_within(b.current_a, -MAX_BATTERY_CURRENT_A, MAX_BATTERY_CURRENT_A),
            temperature_c=_within(b.temperature_c, -60.0, 150.0),
            capacity_consumed_ah=_within(b.capacity_consumed_ah, 0.0, 1000.0),
        )
    )


def check_gps(g: Any) -> Checked:
    if not isinstance(g, GpsInfo):
        return Checked(None, f"not a GPS report: {type(g).__name__}")
    if not _is_int(g.fix_type) or g.fix_type not in GPS_FIX_TYPES:
        return Checked(None, f"GPS fix type invalid: {g.fix_type!r}")
    if not _is_int(g.satellites) or not 0 <= g.satellites <= MAX_SATELLITES:
        return Checked(None, f"satellite count invalid: {g.satellites!r}")
    return Checked(
        replace(
            g,
            horizontal_accuracy_m=_within(g.horizontal_accuracy_m, 0.0, 100000.0),
            vertical_accuracy_m=_within(g.vertical_accuracy_m, 0.0, 100000.0),
        )
    )


def check_health(h: Any) -> Checked:
    if not isinstance(h, HealthReport):
        return Checked(None, f"not a health report: {type(h).__name__}")
    return Checked(h)


def check_flag(value: Any) -> Checked:
    """armed / in_air: a real boolean, nothing coerced from a number or string."""
    if not isinstance(value, bool):
        return Checked(None, f"expected a boolean, got {value!r}")
    return Checked(value)


def check_label(value: Any) -> Checked:
    """flight_mode / landed_state: a non-empty enum name as MAVSDK reports it."""
    if not isinstance(value, str) or not value.strip():
        return Checked(None, f"expected a non-empty state name, got {value!r}")
    return Checked(value.strip())


def check_mission_progress(m: Any) -> Checked:
    if not isinstance(m, MissionProgress):
        return Checked(None, f"not mission progress: {type(m).__name__}")
    if m.total < 0 or m.current < 0 or (m.total > 0 and m.current > m.total):
        return Checked(None, f"mission progress invalid: {m.current}/{m.total}")
    return Checked(m)

"""Transport-neutral value types that cross the adapter boundary.

Nothing above :mod:`app.drone` ever imports MAVSDK. The adapter converts
MAVSDK/MAVLink structures into these dataclasses, which means the service
layer, the API and the tests all speak one vocabulary and a change of
transport library stays contained.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class TelemetryStream(StrEnum):
    """Named telemetry streams a drone adapter can expose."""

    POSITION = "position"
    VELOCITY = "velocity"
    ATTITUDE = "attitude"
    HEADING = "heading"
    BATTERY = "battery"
    GPS = "gps"
    HEALTH = "health"
    ARMED = "armed"
    IN_AIR = "in_air"
    FLIGHT_MODE = "flight_mode"
    LANDED_STATE = "landed_state"
    MISSION_PROGRESS = "mission_progress"
    HOME = "home"
    STATUS_TEXT = "status_text"
    AIRSPEED = "airspeed"
    BATTERY_STATUS = "battery_status"
    SENSORS = "sensors"
    EKF = "ekf"


@dataclass(frozen=True, slots=True)
class Position:
    latitude: float
    longitude: float
    relative_altitude_m: float | None
    absolute_altitude_m: float | None


class AirspeedSource(StrEnum):
    """Where an autopilot's reported airspeed comes from.

    ArduPilot fills VFR_HUD.airspeed from an airspeed sensor when one is fitted
    and in use. Without one it sends its own estimate, which can be the GPS
    ground speed. That must never be shown as a measured airspeed.
    """

    SENSOR = "SENSOR"          # differential-pressure sensor present, enabled, healthy
    ESTIMATE = "ESTIMATE"      # no sensor in use: autopilot estimate, may equal ground speed
    UNVERIFIED = "UNVERIFIED"  # sensor state not yet reported, or reported unhealthy


@dataclass(frozen=True, slots=True)
class Airspeed:
    airspeed_mps: float
    source: AirspeedSource


@dataclass(frozen=True, slots=True)
class BatteryStatus:
    """One battery pack as MAVLink BATTERY_STATUS reports it. ``None``: not reported.

    ``cell_voltages_v`` is set only when the autopilot reports individual
    cells. Without a cell monitor ArduPilot puts the pack total in the cell
    fields; that is returned as ``pack_voltage_v`` and never as a cell.
    """

    battery_id: int
    pack_voltage_v: float | None
    cell_voltages_v: tuple[float, ...] | None
    current_a: float | None
    consumed_mah: float | None
    consumed_wh: float | None
    remaining_percent: float | None
    temperature_c: float | None
    time_remaining_s: float | None
    charge_state: str | None
    function: str | None
    battery_type: str | None
    mode: str | None
    faults: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SensorBit:
    """One SYS_STATUS sensor bit, exactly as the three masks report it.

    ``healthy`` is the raw health bit; it only means something when
    ``present`` is set. Nothing here is a calibration result.
    """

    name: str
    bit: int
    present: bool
    enabled: bool
    healthy: bool


@dataclass(frozen=True, slots=True)
class SensorStatus:
    """SYS_STATUS onboard_control_sensors_present / _enabled / _health, raw and decoded.

    ``sensors`` lists every bit the MAVLink enum names, so an absent sensor
    reads ``present=False`` rather than being left out. The extended masks are
    ``None`` when the message did not carry them (MAVLink 1 or an older dialect).
    """

    present_mask: int
    enabled_mask: int
    health_mask: int
    sensors: tuple[SensorBit, ...]
    present_extended_mask: int | None = None
    enabled_extended_mask: int | None = None
    health_extended_mask: int | None = None
    sensors_extended: tuple[SensorBit, ...] = ()


@dataclass(frozen=True, slots=True)
class EkfStatus:
    """EKF_STATUS_REPORT as sent: the flags word, each named flag, and the
    autopilot's own variance figures.

    The variances are ArduPilot's normalised innovation test ratios (unitless;
    about 0.5 is its warning line and 0.8 its failure line), not metres and
    not derived from the flags. ``None``: not reported.
    """

    flags: int
    flag_states: tuple[tuple[str, bool], ...]
    velocity_variance: float | None
    pos_horiz_variance: float | None
    pos_vert_variance: float | None
    compass_variance: float | None
    terrain_alt_variance: float | None
    airspeed_variance: float | None = None


@dataclass(frozen=True, slots=True)
class Velocity:
    north_mps: float
    east_mps: float
    down_mps: float

    @property
    def ground_speed_mps(self) -> float:
        return (self.north_mps**2 + self.east_mps**2) ** 0.5

    @property
    def vertical_speed_mps(self) -> float:
        """Positive up, which is what an operator expects to read."""
        return -self.down_mps


@dataclass(frozen=True, slots=True)
class Attitude:
    roll_deg: float
    pitch_deg: float
    yaw_deg: float


@dataclass(frozen=True, slots=True)
class Battery:
    """Battery telemetry exactly as reported.

    ``remaining_percent`` is 0-100. ``None`` means the autopilot did not
    report it -- it is never defaulted to a number.
    """

    remaining_percent: float | None
    voltage_v: float | None
    current_a: float | None
    battery_id: int | None = None
    temperature_c: float | None = None
    capacity_consumed_ah: float | None = None


@dataclass(frozen=True, slots=True)
class GpsInfo:
    fix_type: int
    fix_type_name: str
    satellites: int
    horizontal_accuracy_m: float | None = None
    vertical_accuracy_m: float | None = None


@dataclass(frozen=True, slots=True)
class HealthReport:
    gyrometer_calibration_ok: bool
    accelerometer_calibration_ok: bool
    magnetometer_calibration_ok: bool
    local_position_ok: bool
    global_position_ok: bool
    home_position_ok: bool
    armable: bool
    #: Compass usable as a heading reference: present AND enabled AND healthy
    #: (ArduPilot SYS_STATUS). ``None`` = the autopilot link does not report
    #: it, which is treated as unverified -- never as a good compass. Not part
    #: of ``all_ok``/``as_dict``, which keep their existing seven checks.
    compass_ok: bool | None = None

    @property
    def all_ok(self) -> bool:
        return all(
            (
                self.gyrometer_calibration_ok,
                self.accelerometer_calibration_ok,
                self.magnetometer_calibration_ok,
                self.local_position_ok,
                self.global_position_ok,
                self.home_position_ok,
                self.armable,
            )
        )

    def as_dict(self) -> dict[str, bool]:
        return {
            "gyrometer_calibration_ok": self.gyrometer_calibration_ok,
            "accelerometer_calibration_ok": self.accelerometer_calibration_ok,
            "magnetometer_calibration_ok": self.magnetometer_calibration_ok,
            "local_position_ok": self.local_position_ok,
            "global_position_ok": self.global_position_ok,
            "home_position_ok": self.home_position_ok,
            "armable": self.armable,
            "all_ok": self.all_ok,
        }


@dataclass(frozen=True, slots=True)
class MissionProgress:
    current: int
    total: int

    @property
    def fraction(self) -> float:
        if self.total <= 0:
            return 0.0
        return max(0.0, min(1.0, self.current / self.total))


@dataclass(frozen=True, slots=True)
class StatusText:
    severity: str
    text: str


@dataclass(frozen=True, slots=True)
class VehicleIdentity:
    """Identity as observed on the wire, not as configured.

    ``system_id``/``component_id`` come from an actual MAVLink heartbeat;
    ``hardware_uid`` from the autopilot itself.
    """

    system_id: int
    component_id: int
    autopilot: str | None = None
    vehicle_type: str | None = None
    hardware_uid: str | None = None
    firmware_version: str | None = None
    firmware_vendor: str | None = None
    product_name: str | None = None
    observed_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MissionItemSpec:
    """One planned mission item, in adapter-neutral terms."""

    latitude: float
    longitude: float
    relative_altitude_m: float
    speed_mps: float | None = None
    is_fly_through: bool = True
    acceptance_radius_m: float | None = None
    yaw_deg: float | None = None
    loiter_time_s: float | None = None


@dataclass(frozen=True, slots=True)
class GeofencePolygonSpec:
    #: [(lat, lon), ...] in order; the ring is closed implicitly.
    points: list[tuple[float, float]]
    inclusion: bool = True


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of one adapter call.

    ``acknowledged`` means the flight controller returned a result for the
    command. It does not mean the aircraft has done anything yet -- the
    caller verifies that separately by watching telemetry.
    """

    acknowledged: bool
    success: bool
    result_code: str
    detail: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(cls, code: str = "OK", detail: str | None = None, **raw: Any) -> CommandResult:
        return cls(acknowledged=True, success=True, result_code=code, detail=detail, raw=raw)

    @classmethod
    def rejected(cls, code: str, detail: str | None = None, **raw: Any) -> CommandResult:
        return cls(acknowledged=True, success=False, result_code=code, detail=detail, raw=raw)

    @classmethod
    def no_ack(cls, code: str = "NO_ACKNOWLEDGEMENT", detail: str | None = None) -> CommandResult:
        return cls(acknowledged=False, success=False, result_code=code, detail=detail)

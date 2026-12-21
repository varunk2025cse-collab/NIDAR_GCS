"""ArduPilot safety configuration: which parameters to read and how to judge them.

Read-only. This module never writes a parameter; it only interprets values
read from the aircraft (PARAM_REQUEST_READ) against ArduCopter 4.x semantics
and RescueSwarm's fleet policy.

Every row carries one status:

  MISSING        NOT READ: the parameter was not returned (absent in this
                 firmware, or no answer) -- the GCS does not know
  DISABLED       the safety feature it controls is switched off
  MISMATCH       configured, but conflicts with RescueSwarm's configuration
                 or policy
  NOT_VALIDATED  configured as RescueSwarm expects, but the behaviour has not
                 been demonstrated on this aircraft -- never "healthy"
  MATCHES        an identity value equal to the fleet configuration
  INFO           read and shown for context; no rule applies

A successfully read parameter is never reported as a working safety feature.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class ConfigStatus(StrEnum):
    MISSING = "MISSING"
    DISABLED = "DISABLED"
    MISMATCH = "MISMATCH"
    NOT_VALIDATED = "NOT_VALIDATED"
    MATCHES = "MATCHES"
    INFO = "INFO"


@dataclass(frozen=True, slots=True)
class Context:
    fleet_system_id: int
    gcs_system_id: int


Rule = Callable[[float, Context, dict[str, float | None]], tuple[ConfigStatus, str]]

# ArduCopter action enumerations (4.x) ---------------------------------------
_BATT_FS_ACTIONS = {
    0: "none (warning only)",
    1: "Land",
    2: "RTL",
    3: "SmartRTL, else RTL",
    4: "SmartRTL, else Land",
    5: "Terminate (motors stop)",
    6: "Auto DO_LAND_START, else RTL",
    7: "Brake, else Land",
}
_GCS_FS_ACTIONS = {
    0: "disabled",
    1: "RTL",
    2: "continue mission in AUTO (deprecated)",
    3: "SmartRTL, else RTL",
    4: "SmartRTL, else Land",
    5: "Land",
    6: "Auto DO_LAND_START, else RTL",
    7: "Brake, else Land",
}
_THR_FS_ACTIONS = {
    0: "disabled",
    1: "RTL",
    2: "continue mission in AUTO, else RTL",
    3: "Land",
    4: "SmartRTL, else RTL",
    5: "SmartRTL, else Land",
    6: "Auto DO_LAND_START, else RTL",
    7: "Brake, else Land",
}
_FENCE_ACTIONS = {
    0: "report only (no action)",
    1: "RTL, else Land",
    2: "Land",
    3: "SmartRTL, else RTL, else Land",
    4: "Brake, else Land",
    5: "SmartRTL, else Land",
}
_EKF_FS_ACTIONS = {0: "disabled", 1: "Land", 2: "AltHold", 3: "Land even in Stabilize"}


#: Parameters ArduCopter 4.7 renamed *and* rescaled (cm to m, cm/s to m/s):
#: new name -> (old name, factor to the old unit). The rules work in old units.
#: Source: convert_params() in ArduPilot's mode_rtl.cpp.
RESCALED: dict[str, tuple[str, float]] = {
    "RTL_ALT_M": ("RTL_ALT", 100.0),
    "RTL_ALT_FINAL_M": ("RTL_ALT_FINAL", 100.0),
    "RTL_CLIMB_MIN_M": ("RTL_CLIMB_MIN", 100.0),
    "RTL_SPEED_MS": ("RTL_SPEED", 100.0),
}


def _i(v: float) -> int:
    return int(round(v))


def _action(table: dict[int, str], v: float) -> str:
    return table.get(_i(v), f"unknown action {_i(v)}")


def _batt_monitor(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, (
            "No battery monitor: no voltage/percentage, so battery failsafes cannot trigger "
            "and the GCS shows battery NO DATA."
        )
    return (
        ConfigStatus.NOT_VALIDATED,
        f"Monitor type {_i(v)} configured; readings not yet calibrated/verified.",
    )


def _batt_fs(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "No action: ArduPilot only warns."
    if _i(v) == 5:
        return (
            ConfigStatus.MISMATCH,
            "Terminate stops the motors in flight; not acceptable for this fleet.",
        )
    note = _action(_BATT_FS_ACTIONS, v)
    if p.get("BATT_MONITOR") in (None, 0.0):
        return (
            ConfigStatus.MISMATCH,
            f"Action '{note}', but BATT_MONITOR is off, so it can never trigger.",
        )
    return ConfigStatus.NOT_VALIDATED, f"Action: {note}."


def _batt_threshold(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if v <= 0:
        return ConfigStatus.DISABLED, "Threshold 0: this battery failsafe level is off."
    if p.get("BATT_MONITOR") in (None, 0.0):
        return (
            ConfigStatus.MISMATCH,
            f"{v:g} set, but BATT_MONITOR is off, so it is never measured.",
        )
    return ConfigStatus.NOT_VALIDATED, f"Threshold {v:g}."


def _watched_gcs(p: dict[str, float | None]) -> tuple[int, int] | None:
    """The range of GCS ids the link-loss failsafe watches; None = not known.

    One id (SYSID_MYGCS) up to ArduCopter 4.6. From 4.7 MAV_GCS_SYSID, up to
    MAV_GCS_SYSID_HI when that is higher: another GCS in the range can then
    keep the failsafe from acting when RescueSwarm is lost."""
    old = p.get("SYSID_MYGCS")
    if old is not None:
        return _i(old), _i(old)
    low, high = p.get("MAV_GCS_SYSID"), p.get("MAV_GCS_SYSID_HI")
    if low is None or high is None:
        return None
    return _i(low), max(_i(low), _i(high))


def _ids(watched: tuple[int, int]) -> str:
    low, high = watched
    return f"{low}" if low == high else f"{low} to {high}"


def _fs_gcs_enable(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "GCS-loss failsafe off."
    note = _action(_GCS_FS_ACTIONS, v)
    watched = _watched_gcs(p)
    if watched is None:
        return ConfigStatus.MISSING, (
            f"Action: {note}, but the GCS id it watches was not read: losing "
            "RescueSwarm's link may not trigger it."
        )
    if watched != (ctx.gcs_system_id, ctx.gcs_system_id):
        return ConfigStatus.MISMATCH, (
            f"Action: {note}. It watches GCS id {_ids(watched)}, not RescueSwarm "
            f"({ctx.gcs_system_id}) alone, and RescueSwarm sends no heartbeat yet: losing "
            "RescueSwarm's link would not trigger it."
        )
    return ConfigStatus.NOT_VALIDATED, f"Action: {note}."


def _info(text: str) -> Rule:
    def rule(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
        return ConfigStatus.INFO, text.format(v=v, i=_i(v))

    rule.informational = True  # type: ignore[attr-defined]
    return rule


def _sysid_thismav(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == ctx.fleet_system_id:
        return ConfigStatus.MATCHES, f"Equals fleet.yaml system_id {ctx.fleet_system_id}."
    return ConfigStatus.MISMATCH, f"fleet.yaml expects {ctx.fleet_system_id}."


def _sysid_mygcs(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    watched = _watched_gcs(p)
    if watched is None:
        return ConfigStatus.MISSING, (
            f"{_i(v)}, but the end of the id range (MAV_GCS_SYSID_HI) was not read."
        )
    if watched == (ctx.gcs_system_id, ctx.gcs_system_id):
        return ConfigStatus.MATCHES, f"Equals RescueSwarm's GCS id {ctx.gcs_system_id}."
    return ConfigStatus.MISMATCH, (
        f"RescueSwarm identifies as {ctx.gcs_system_id}; the GCS failsafe watches "
        f"{_ids(watched)} "
        "(the default of Mission Planner/QGroundControl). See GCS_SYSTEM_ID_DECISION.md."
    )


def _sysid_enforce(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return (
            ConfigStatus.INFO,
            "0: commands are accepted from any system id (any GCS on the link).",
        )
    return ConfigStatus.NOT_VALIDATED, "1: only SYSID_MYGCS may command this aircraft."


def _fence_enable(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "Onboard fence off: an uploaded fence would not be enforced."
    return ConfigStatus.NOT_VALIDATED, "Onboard fence enabled."


def _fence_type(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    bits = _i(v)
    parts = [
        n
        for b, n in ((1, "max altitude"), (2, "circle"), (4, "polygon"), (8, "min altitude"))
        if bits & b
    ]
    text = ", ".join(parts) or "none"
    if not bits & 4:
        return (
            ConfigStatus.MISMATCH,
            f"Types: {text}. Polygon (4) is required for the mission fence.",
        )
    return ConfigStatus.NOT_VALIDATED, f"Types: {text}."


def _fence_action(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "Report only: a breach causes no action."
    return ConfigStatus.NOT_VALIDATED, f"Breach action: {_action(_FENCE_ACTIONS, v)}."


def _fence_alt_max(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    return ConfigStatus.INFO, (
        f"{v:g} m. A search altitude above this would breach the fence; compare with the "
        "mission's search altitude before flight."
    )


def _rtl_alt(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if v <= 0:
        return ConfigStatus.MISMATCH, (
            "0: RTL returns at the current altitude. Fleet policy requires a set return "
            "altitude (with separation between aircraft)."
        )
    return ConfigStatus.NOT_VALIDATED, f"Returns at {v / 100:g} m."


def _fs_ekf_action(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "EKF failsafe off."
    return ConfigStatus.NOT_VALIDATED, f"Action: {_action(_EKF_FS_ACTIONS, v)}."


def _fs_ekf_thresh(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if v <= 0:
        return ConfigStatus.DISABLED, "Threshold 0: EKF failsafe disabled."
    return ConfigStatus.INFO, f"Variance threshold {v:g}."


def _fs_thr_enable(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "RC/throttle failsafe off."
    return ConfigStatus.NOT_VALIDATED, (
        f"Action: {_action(_THR_FS_ACTIONS, v)}. Needs an RC receiver to be meaningful "
        "(D1 currently reports 'RC not found')."
    )


def _arming_check(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if p.get("ARMING_CHECK") is None:
        # 4.7: ARMING_SKIPCHK, a list of checks to skip instead of to run.
        if _i(v) == 0:
            return ConfigStatus.NOT_VALIDATED, "No pre-arm check is skipped."
        if _i(v) == -1:
            return ConfigStatus.DISABLED, "All pre-arm checks are skipped."
        return (
            ConfigStatus.MISMATCH,
            f"Bitmask {_i(v)}: some pre-arm checks are skipped; policy is 0 (none).",
        )
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "All pre-arm checks disabled."
    if _i(v) == 1:
        return ConfigStatus.NOT_VALIDATED, "All pre-arm checks enabled."
    return (
        ConfigStatus.MISMATCH,
        f"Bitmask {_i(v)}: some pre-arm checks are skipped; policy is 1 (all).",
    )


def _compass_use(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "Primary compass not used for yaw."
    dev_id = p.get("COMPASS_DEV_ID")
    if dev_id is not None and _i(dev_id) == 0:
        return ConfigStatus.MISMATCH, (
            "Used for yaw, but COMPASS_DEV_ID is 0: no compass is recorded in slot 1 "
            "(not detected, disconnected or never calibrated on this board). Matches "
            "ArduPilot's 'Compass not healthy'."
        )
    offsets = [p.get(f"COMPASS_OFS_{a}") for a in "XYZ"]
    if all(o is not None and abs(o) < 1e-6 for o in offsets):
        return ConfigStatus.MISMATCH, (
            "Used for yaw, but offsets are all 0: the compass looks uncalibrated "
            "(D1 also reports 'Compass not healthy')."
        )
    return ConfigStatus.NOT_VALIDATED, "Used for yaw; calibration not verified by the GCS."


def _gps_type(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    if _i(v) == 0:
        return ConfigStatus.DISABLED, "No GPS configured."
    return (
        ConfigStatus.NOT_VALIDATED,
        f"GPS type {_i(v)} configured; fix quality is shown in telemetry.",
    )


#: Failsafe action values that choose SmartRTL, per parameter.
_SMART_RTL_ACTIONS = {
    "BATT_FS_LOW_ACT": {3, 4}, "BATT_FS_CRT_ACT": {3, 4}, "FS_GCS_ENABLE": {3, 4},
    "FS_THR_ENABLE": {4, 5}, "FENCE_ACTION": {3, 5},
}


def _srtl_points(v: float, ctx: Context, p: dict[str, float | None]) -> tuple[ConfigStatus, str]:
    users = sorted(
        name for name, actions in _SMART_RTL_ACTIONS.items()
        if p.get(name) is not None and _i(float(p[name])) in actions  # type: ignore[arg-type]
    )
    if _i(v) == 0:
        if users:
            return ConfigStatus.MISMATCH, (
                f"SmartRTL is disabled (0 points) but {', '.join(users)} choose it; "
                "ArduPilot falls back to RTL/Land."
            )
        return ConfigStatus.INFO, "SmartRTL disabled (0 points); no failsafe here selects it."
    return ConfigStatus.NOT_VALIDATED, (
        f"{_i(v)} path points stored"
        + (f"; used by {', '.join(users)}" if users else "; no failsafe here selects it")
        + ". Return-along-path not demonstrated on this aircraft."
    )


# Not returned = not blocking: SmartRTL only matters when a failsafe selects
# it, and that conflict (MISMATCH) still blocks.
_srtl_points.informational = True  # type: ignore[attr-defined]


#: (group, parameter names to try in order, rule). The first name that is
#: present is used, so renamed parameters across firmware versions are covered.
RULES: tuple[tuple[str, tuple[str, ...], Rule], ...] = (
    ("Identity", ("SYSID_THISMAV", "MAV_SYSID"), _sysid_thismav),
    ("Identity", ("SYSID_MYGCS", "MAV_GCS_SYSID"), _sysid_mygcs),
    ("Identity", ("SYSID_ENFORCE",), _sysid_enforce),
    ("Battery", ("BATT_MONITOR",), _batt_monitor),
    ("Battery", ("BATT_CAPACITY",), _info("{v:g} mAh.")),
    ("Battery", ("BATT_LOW_VOLT",), _batt_threshold),
    ("Battery", ("BATT_CRT_VOLT",), _batt_threshold),
    ("Battery", ("BATT_LOW_MAH",), _info("{v:g} mAh (0 = not used).")),
    ("Battery", ("BATT_CRT_MAH",), _info("{v:g} mAh (0 = not used).")),
    ("Battery", ("BATT_FS_LOW_ACT",), _batt_fs),
    ("Battery", ("BATT_FS_CRT_ACT",), _batt_fs),
    ("GCS link loss", ("FS_GCS_ENABLE",), _fs_gcs_enable),
    ("GCS link loss", ("FS_GCS_TIMEOUT",), _info("{v:g} s without a heartbeat from SYSID_MYGCS.")),
    (
        "GCS link loss",
        ("FS_OPTIONS",),
        _info("Bitmask {i} (16 = continue in pilot-controlled modes on GCS failsafe)."),
    ),
    ("RC link loss", ("FS_THR_ENABLE",), _fs_thr_enable),
    ("RC link loss", ("FS_THR_VALUE",), _info("PWM {v:g} counts as RC loss.")),
    ("Geofence", ("FENCE_ENABLE",), _fence_enable),
    ("Geofence", ("FENCE_TYPE",), _fence_type),
    ("Geofence", ("FENCE_ACTION",), _fence_action),
    ("Geofence", ("FENCE_ALT_MAX",), _fence_alt_max),
    ("Geofence", ("FENCE_RADIUS",), _info("Circle fence radius {v:g} m.")),
    ("Return (RTL)", ("RTL_ALT", "RTL_ALT_M"), _rtl_alt),
    ("Return (RTL)", ("RTL_ALT_FINAL", "RTL_ALT_FINAL_M"), _info("{v:g} cm (0 = land at home).")),
    (
        "Return (RTL)",
        ("RTL_CLIMB_MIN", "RTL_CLIMB_MIN_M"),
        _info("{v:g} cm minimum climb before return."),
    ),
    ("Return (RTL)", ("RTL_SPEED", "RTL_SPEED_MS"), _info("{v:g} cm/s (0 = WPNAV speed).")),
    ("Return (RTL)", ("SRTL_POINTS",), _srtl_points),
    ("Return (RTL)", ("SRTL_ACCURACY",), _info("{v:g} m path simplification accuracy.")),
    ("EKF / navigation", ("FS_EKF_ACTION",), _fs_ekf_action),
    ("EKF / navigation", ("FS_EKF_THRESH",), _fs_ekf_thresh),
    ("EKF / navigation", ("AHRS_EKF_TYPE",), _info("EKF type {i}.")),
    ("EKF / navigation", ("GPS1_TYPE", "GPS_TYPE"), _gps_type),
    ("EKF / navigation", ("ARMING_CHECK", "ARMING_SKIPCHK"), _arming_check),
    # Informational here: it matters only for an aircraft that carries a kit,
    # and the kit checklist refuses one whose gripper is not enabled (F5).
    ("Payload release", ("GRIP_ENABLE",), _info("{i} (1 = gripper enabled).")),
    ("Compass", ("COMPASS_USE",), _compass_use),
    ("Compass", ("COMPASS_ENABLE",), _info("{i} (1 = compasses enabled).")),
    ("Compass", ("COMPASS_DEV_ID",), _info("Device id {i} (0 = no compass detected).")),
)

#: Read only to support other rules (shown with them).
SUPPORT_PARAMS = ("COMPASS_OFS_X", "COMPASS_OFS_Y", "COMPASS_OFS_Z")


def first_names() -> list[str]:
    """What to ask the aircraft for first: one name per setting."""
    return list(dict.fromkeys([c[0] for _, c, _ in RULES] + list(SUPPORT_PARAMS)))


def fallback_names(values: dict[str, float | None]) -> list[str]:
    """Other firmware versions' names for the settings not returned. Asked for
    separately: every name the firmware lacks costs a full timeout."""
    names: list[str] = []
    for _, candidates, _ in RULES:
        if all(values.get(n) is None for n in candidates):
            names.extend(candidates[1:])
    if "MAV_GCS_SYSID" in names:
        names.append("MAV_GCS_SYSID_HI")
    return list(dict.fromkeys(names))


@dataclass(frozen=True, slots=True)
class ReturnSettings:
    """What decides how high a return to launch climbs, in metres."""

    altitude_m: float
    climb_min_m: float


def return_settings(config: dict[str, Any] | None) -> ReturnSettings | None:
    """From an ``evaluate`` result, under either set of names. None = not read."""
    read = {i.get("param"): i.get("value") for i in (config or {}).get("items", [])}

    def metres(old: str, new: str) -> float | None:
        if read.get(old) is not None:
            return float(read[old]) / 100.0
        return None if read.get(new) is None else float(read[new])

    altitude = metres("RTL_ALT", "RTL_ALT_M")
    climb = metres("RTL_CLIMB_MIN", "RTL_CLIMB_MIN_M")
    if altitude is None or climb is None:
        return None
    return ReturnSettings(altitude, climb)


def parameter_names() -> list[str]:
    """Every name the GCS knows, over all supported firmware versions."""
    names: list[str] = []
    for _, candidates, _ in RULES:
        names.extend(candidates)
    names.extend(SUPPORT_PARAMS)
    return list(dict.fromkeys(names))


def evaluate(values: dict[str, float | None], ctx: Context) -> dict[str, Any]:
    """Judge read values. ``None`` means the parameter was not returned."""
    rows: list[dict[str, Any]] = []
    for group, candidates, rule in RULES:
        name = next((n for n in candidates if values.get(n) is not None), candidates[0])
        value = values.get(name)
        if value is None:
            status, meaning = (
                ConfigStatus.MISSING,
                ("Not returned by the autopilot (absent in this firmware, or no answer)."),
            )
        else:
            in_old_unit = float(value) * RESCALED.get(name, ("", 1.0))[1]
            status, meaning = rule(in_old_unit, ctx, values)
            value = round(float(value), 4)  # float32 noise: 0.800000011920929 -> 0.8
        required = not getattr(rule, "informational", False)
        rows.append(
            {
                "group": group,
                "param": name,
                "value": value,
                "required": required,
                "read": value is not None,
                "status": str(status),
                "meaning": meaning,
            }
        )
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {
        "read_at": datetime.now(UTC).isoformat(),
        "items": rows,
        "counts": counts,
        # Launch-blocking: a safety feature off, a conflict, or a required
        # safety parameter the GCS could not read.
        "blocking": [
            r["param"]
            for r in rows
            if r["status"] in (ConfigStatus.DISABLED, ConfigStatus.MISMATCH)
            or (r["status"] == ConfigStatus.MISSING and r["required"])
        ],
        "note": "Read-only inspection. NOT_VALIDATED means configured as expected but not "
        "demonstrated on this aircraft; nothing here is reported as healthy.",
    }

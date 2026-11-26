"""Flight-mode names and what they mean to the GCS.

RescueSwarm flies ArduPilot (ArduCopter). Operators see ArduPilot's own mode
names -- STABILIZE, LOITER, AUTO, RTL, SMART_RTL ... -- exactly as Mission
Planner or QGroundControl show them.

The GCS logic does not compare raw names. It works with a small set of
*meanings* (holding position, flying a plan, returning, landing ...), so a
command is verified by what the aircraft is doing, not by one spelling of a
mode. The MAVSDK/PX4-style names some older code and the test doubles use
(HOLD, MISSION, RETURN_TO_LAUNCH ...) map onto the same meanings, so both
vocabularies verify identically.
"""

from __future__ import annotations

from enum import StrEnum


class ModeMeaning(StrEnum):
    MANUAL = "MANUAL"            # pilot-controlled (STABILIZE, ACRO, ALT_HOLD, ...)
    HOLDING = "HOLDING"          # holding position (LOITER, POSHOLD, BRAKE)
    PLAN = "PLAN"                # flying an uploaded mission (AUTO)
    GUIDED = "GUIDED"            # flying to GCS-given targets
    RETURNING = "RETURNING"      # going home (RTL, SMART_RTL, AUTO_RTL)
    LANDING = "LANDING"          # LAND
    TAKEOFF = "TAKEOFF"
    OTHER = "OTHER"              # a named mode with no GCS meaning
    UNKNOWN = "UNKNOWN"          # not a mode name the GCS knows


#: ArduCopter custom_mode numbers -> ArduPilot's own names (ArduCopter 4.x).
ARDUCOPTER_MODES: dict[int, str] = {
    0: "STABILIZE",
    1: "ACRO",
    2: "ALT_HOLD",
    3: "AUTO",
    4: "GUIDED",
    5: "LOITER",
    6: "RTL",
    7: "CIRCLE",
    9: "LAND",
    11: "DRIFT",
    13: "SPORT",
    14: "FLIP",
    15: "AUTOTUNE",
    16: "POSHOLD",
    17: "BRAKE",
    18: "THROW",
    19: "AVOID_ADSB",
    20: "GUIDED_NOGPS",
    21: "SMART_RTL",
    22: "FLOWHOLD",
    23: "FOLLOW",
    24: "ZIGZAG",
    25: "SYSTEMID",
    26: "AUTOROTATE",
    27: "AUTO_RTL",
    28: "TURTLE",
}

_MEANINGS: dict[str, ModeMeaning] = {
    # ArduCopter
    "STABILIZE": ModeMeaning.MANUAL,
    "ACRO": ModeMeaning.MANUAL,
    "ALT_HOLD": ModeMeaning.MANUAL,
    "SPORT": ModeMeaning.MANUAL,
    "DRIFT": ModeMeaning.MANUAL,
    "FLOWHOLD": ModeMeaning.MANUAL,
    "LOITER": ModeMeaning.HOLDING,
    "POSHOLD": ModeMeaning.HOLDING,
    "BRAKE": ModeMeaning.HOLDING,
    "AUTO": ModeMeaning.PLAN,
    "GUIDED": ModeMeaning.GUIDED,
    "GUIDED_NOGPS": ModeMeaning.GUIDED,
    "RTL": ModeMeaning.RETURNING,
    "SMART_RTL": ModeMeaning.RETURNING,
    "AUTO_RTL": ModeMeaning.RETURNING,
    "LAND": ModeMeaning.LANDING,
    "CIRCLE": ModeMeaning.OTHER,
    "FLIP": ModeMeaning.OTHER,
    "AUTOTUNE": ModeMeaning.OTHER,
    "THROW": ModeMeaning.OTHER,
    "AVOID_ADSB": ModeMeaning.OTHER,
    "FOLLOW": ModeMeaning.OTHER,
    "ZIGZAG": ModeMeaning.OTHER,
    "SYSTEMID": ModeMeaning.OTHER,
    "AUTOROTATE": ModeMeaning.OTHER,
    "TURTLE": ModeMeaning.OTHER,
    # MAVSDK / PX4-style names (legacy code paths and test doubles)
    "HOLD": ModeMeaning.HOLDING,
    "PAUSED": ModeMeaning.HOLDING,
    "MISSION": ModeMeaning.PLAN,
    "RETURN_TO_LAUNCH": ModeMeaning.RETURNING,
    "TAKEOFF": ModeMeaning.TAKEOFF,
    "STABILIZED": ModeMeaning.MANUAL,
    "ALTCTL": ModeMeaning.MANUAL,
    "POSCTL": ModeMeaning.MANUAL,
    "MANUAL": ModeMeaning.MANUAL,
    "OFFBOARD": ModeMeaning.GUIDED,
}

#: Modes an autopilot (or a safety pilot's RC) switches to when something has
#: gone wrong. Entering one without a GCS command raises a critical alert.
FAILSAFE_MEANINGS = frozenset({ModeMeaning.RETURNING, ModeMeaning.LANDING})
#: ArduPilot uses BRAKE as a fence/failsafe action too; treated the same way.
FAILSAFE_MODE_NAMES = frozenset({"BRAKE"})


def arducopter_mode_name(custom_mode: int) -> str:
    """ArduPilot's name for a Copter custom_mode, never hiding unknown ones."""
    return ARDUCOPTER_MODES.get(int(custom_mode), f"MODE_{int(custom_mode)}")


def meaning(mode: str | None) -> ModeMeaning:
    if not mode:
        return ModeMeaning.UNKNOWN
    return _MEANINGS.get(mode.strip().upper(), ModeMeaning.UNKNOWN)


def is_failsafe_mode(mode: str | None) -> bool:
    return meaning(mode) in FAILSAFE_MEANINGS or (mode or "").upper() in FAILSAFE_MODE_NAMES


#: ArduPilot mode name -> custom_mode number, for MAV_CMD_DO_SET_MODE.
ARDUCOPTER_MODE_NUMBERS: dict[str, int] = {name: num for num, name in ARDUCOPTER_MODES.items()}


def arducopter_mode_number(name: str) -> int:
    """custom_mode number for an ArduCopter mode name. KeyError if unknown."""
    return ARDUCOPTER_MODE_NUMBERS[name.upper()]

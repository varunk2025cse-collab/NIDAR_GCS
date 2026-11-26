"""Which commands an aircraft can accept right now, independent of telemetry.

Two static gates, enforced by the command service and shown in the console
so a blocked button is greyed out with the same reason the backend gives:

* **Link support** -- the aircraft's link may not be able to carry commands
  at all. A real aircraft's pymavlink link is telemetry-only; only a link to
  ArduPilot SITL (``commands: sitl`` in fleet.yaml, loopback endpoints only)
  carries commands.
* **Autopilot support** -- on a real ArduPilot aircraft, a command is refused
  until it has been validated on hardware. On a SITL link this gate is lifted:
  SITL is where the ArduPilot implementation is validated first.

Telemetry-dependent checks (link up, identity, freshness, battery, GPS) stay
in the command service; they change second by second.
"""

from __future__ import annotations

from collections.abc import Iterable

from app.core.enums import CommandType

ARDUPILOT_HEARTBEAT_NAME = "MAV_AUTOPILOT_ARDUPILOTMEGA"

#: The command scope a SITL link reports (DroneState.command_scope).
SITL_SCOPE = "SITL"

#: Refused on real ArduPilot aircraft until validated there
#: (docs/ARDUPILOT_MIGRATION_PLAN.md).
NOT_VALIDATED_ON_ARDUPILOT = frozenset(
    {
        CommandType.ARM,
        CommandType.TAKEOFF,
        CommandType.START_MISSION,
        CommandType.RESUME_MISSION,
        CommandType.PAUSE_MISSION,
        CommandType.GOTO,
        CommandType.UPLOAD_MISSION,
        CommandType.CLEAR_MISSION,
        CommandType.UPLOAD_GEOFENCE,
        CommandType.CLEAR_GEOFENCE,
        CommandType.RELEASE_PAYLOAD,
    }
)


def link_block_reason(drone_id: str, command: CommandType,
                      supported: Iterable[CommandType] | None) -> str | None:
    if supported is None:
        return None
    supported_set = set(supported)
    if command in supported_set:
        return None
    if not supported_set:
        return (f"{drone_id}'s link is telemetry-only; {command} cannot be sent over it yet. "
                "Use the RC transmitter.")
    return f"{command} is not implemented on {drone_id}'s link."


def autopilot_block_reason(command: CommandType, autopilot: str | None,
                           scope: str | None = None) -> str | None:
    if scope == SITL_SCOPE:
        return None
    if autopilot == ARDUPILOT_HEARTBEAT_NAME and command in NOT_VALIDATED_ON_ARDUPILOT:
        return (f"{command} has not been validated on ArduPilot hardware yet; only recovery "
                "commands and DISARM are enabled")
    return None


def command_blocks(drone_id: str, supported: Iterable[CommandType] | None,
                   autopilot: str | None, scope: str | None = None) -> dict[str, str]:
    """{command: reason} for every command a static gate refuses."""
    supported_list = list(supported) if supported is not None else None
    blocks: dict[str, str] = {}
    for command in CommandType:
        reason = link_block_reason(drone_id, command, supported_list) or autopilot_block_reason(
            command, autopilot, scope
        )
        if reason:
            blocks[str(command)] = reason
    return blocks

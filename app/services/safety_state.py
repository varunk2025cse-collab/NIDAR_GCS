"""The safety facts every console workspace must show at all times.

One authoritative answer to "what environment is this, can this station move
an aircraft, and which aircraft can it see". The console's safety strip
renders exactly this; it must never infer or hard-code any of it.

* **environment** is the configured deployment profile. It says what this
  station was set up as, not what is on the other end of a link.
* **aircraft_source** is *evidence* about what is on the other end, and is
  UNVERIFIED unless every enabled aircraft has a verified identity.
* **execution** is obtained by asking the real execution gate, so the display
  cannot drift from what the backend would actually do.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.core.enums import CommandType, ConnectionState
from app.core.exceptions import ExecutionAuthorizationError

#: Probed to read the gate. ARM is the first command of every flight; if it is
#: refused, no flight can begin from this station.
_PROBE_COMMAND = CommandType.ARM

_EXECUTION_TEXT = {
    "EXECUTION_AUTHORIZATION_UNAVAILABLE": (
        "No execution authorization can be issued in this build. Arming, take-off, "
        "mission and geofence upload, go-to and payload release are refused for "
        "every aircraft. Use the RC transmitter."
    ),
}


def execution_state(commands: Any) -> dict[str, Any]:
    """Read the execution gate by asking it, never by assuming."""
    try:
        commands.require_execution_authorization(_PROBE_COMMAND, None)
    except ExecutionAuthorizationError as exc:
        reason = str(exc.details.get("reason", "UNKNOWN"))
        return {
            "state": "DISABLED",
            "reason_code": reason,
            "reason": _EXECUTION_TEXT.get(reason, f"Execution refused: {reason}"),
        }
    return {
        "state": "AVAILABLE",
        "reason_code": None,
        "reason": "The execution gate did not refuse a protected command.",
    }


def aircraft_source(states: list[Any]) -> str:
    """Evidence about the aircraft on the links, from verified identities only."""
    linked = [s for s in states if s.connection_state is ConnectionState.CONNECTED]
    if not states or not linked:
        return "NO AIRCRAFT LINKED"
    if not all(s.identity_verified for s in linked):
        return "UNVERIFIED"
    scopes = {s.command_scope for s in linked}
    if scopes == {"SITL"}:
        return "ARDUPILOT SITL"
    if "SITL" in scopes:
        return "MIXED: SITL AND NON-SITL"
    return "IDENTITY-VERIFIED AIRCRAFT"


def build_safety_state(settings: Settings, fleet: Any, commands: Any) -> dict[str, Any]:
    states = fleet.states
    configured = fleet.configured_drones()
    aircraft = []
    for config in configured:
        state = states.get(config.drone_id)
        aircraft.append(
            {
                "drone_id": config.drone_id,
                "role": str(config.role),
                "enabled": bool(config.enabled),
                "connection_state": str(state.connection_state) if state else None,
                "identity_verified": bool(state.identity_verified) if state else False,
            }
        )
    live = list(states.values())
    return {
        "environment": settings.environment,
        "drone_connections_enabled": settings.enable_drone_connections,
        "aircraft_source": aircraft_source(live),
        "execution": execution_state(commands),
        "fleet": {
            "configured": len(configured),
            "enabled": sum(1 for c in configured if c.enabled),
            "linked": sum(1 for s in live if s.connection_state is ConnectionState.CONNECTED),
            "identity_verified": sum(1 for s in live if s.identity_verified),
        },
        "aircraft": aircraft,
        "generated_at": datetime.now(UTC),
    }

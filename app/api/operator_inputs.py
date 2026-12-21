"""Record operator inputs made while a mission is executing.

Attached as a router-level dependency to every router through which an
operator can change mission or aircraft state. For each *mutating* request
carrying an operator bearer token it:

1. finds the mission concerned -- the ``mission_id`` path parameter, else the
   active mission;
2. classifies the request (start, ABORT, RECALL, or any other input, which in
   EXECUTION mode is an intervention) -- see :mod:`app.services.mission_mode`;
3. appends one ``OPERATOR_INPUT`` event to that mission's timeline in its own
   transaction, before the endpoint runs.

Recording before the endpoint means an *attempted* intervention is counted
even if the endpoint then refuses it. Requests without an operator token
(companion-computer reports authenticated by API key) are machine inputs and
are not counted. Read-only requests are never counted.

This dependency never authenticates or authorises anything: it decodes the
token only to attribute the record, and the endpoint's own dependencies still
decide whether the request is allowed.
"""

from __future__ import annotations

import uuid

from fastapi import Request

from app.core.enums import AlertSeverity
from app.core.logging import get_logger
from app.core.security import decode_access_token
from app.database.session import session_scope_optional
from app.services.mission_mode import (
    OPERATOR_INPUT_EVENT,
    InputCategory,
    classify_input,
    operating_mode,
)

logger = get_logger(__name__)

_READ_ONLY = frozenset({"GET", "HEAD", "OPTIONS"})


async def track_operator_input(request: Request) -> None:
    if request.method in _READ_ONLY:
        return
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return
    try:
        principal = decode_access_token(auth[7:].strip())
    except Exception:  # noqa: BLE001 - the endpoint reports the auth failure
        return

    route = request.scope.get("route")
    route_name = getattr(route, "name", "") or ""
    container = request.app.state.container
    raw_mission = request.path_params.get("mission_id")

    async with session_scope_optional() as session:
        if session is None:
            logger.error("operator_input_not_recorded", route=route_name,
                         reason="database unreachable")
            return
        mission = None
        if raw_mission:
            try:
                mission = await container.missions.get(session, uuid.UUID(str(raw_mission)))
            except Exception:  # noqa: BLE001 - unknown mission: the endpoint answers 404
                return
        else:
            mission = await container.missions.active_mission(session)
        if mission is None:
            return
        mode = operating_mode(mission.state)
        category = classify_input(route_name, mode)
        if category is None:
            return
        await container.events.record(
            event_type=OPERATOR_INPUT_EVENT,
            message=f"Operator input {category}: {request.method} {route_name}",
            severity=(
                AlertSeverity.WARNING
                if category is InputCategory.INTERVENTION
                else AlertSeverity.INFO
            ),
            mission_id=mission.id,
            operator_id=principal.operator_id,
            session=session,
            data={
                "category": str(category),
                "route": route_name,
                "method": request.method,
                "path": request.url.path,
                "mode": str(mode),
                "mission_state": str(mission.state),
            },
        )

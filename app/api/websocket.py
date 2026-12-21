"""WebSocket endpoints.

Four channels, all read-only. The socket carries state *out*; anything that
changes the state of an aircraft goes through the audited REST endpoints, so
there is no path by which a WebSocket frame can command a drone.

Authentication
--------------
The client sends its bearer token in the **first frame**::

    {"action": "authenticate", "token": "<access token>"}

It is never accepted in the URL: query strings are written to access logs,
proxy logs and browser history, which is how a live token leaked during the
UI audit. The account behind the token is checked against the database on
connect and re-checked every ``websocket_session_recheck_s`` seconds; a
deactivated or deleted account, or an expired token, ends the session with a
``SESSION_ENDED`` frame and close code 1008.

If the database cannot be reached the session is kept on the strength of the
token's signature and expiry. The socket is read-only, and cutting an
operator's live view of the aircraft during a database outage is the more
dangerous failure; the account is checked as soon as the database returns.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.api.deps import confirm_account, get_container
from app.container import Container
from app.core.exceptions import AuthenticationError
from app.core.logging import get_logger
from app.core.security import TokenPrincipal, decode_access_token
from app.database.session import session_scope_optional
from app.realtime.event_bus import Channel
from app.realtime.websocket_manager import Client

logger = get_logger(__name__)
router = APIRouter(tags=["websocket"])

#: Close code for authentication failure and ended sessions.
WS_POLICY_VIOLATION = 1008


class _DatabaseUnavailable(Exception):
    """The account could not be checked because the database is unreachable."""


async def _check_account(principal: TokenPrincipal) -> TokenPrincipal:
    async with session_scope_optional() as session:
        if session is None:
            raise _DatabaseUnavailable
        return await confirm_account(session, principal)


async def _authenticate(websocket: WebSocket, container: Container) -> TokenPrincipal:
    """Read the authentication frame and validate the token and account."""
    try:
        frame = await asyncio.wait_for(
            websocket.receive_json(), timeout=container.settings.websocket_auth_timeout_s
        )
    except TimeoutError as exc:
        raise AuthenticationError("No authentication frame was received in time") from exc
    except ValueError as exc:
        raise AuthenticationError("The authentication frame must be JSON") from exc

    token = frame.get("token") if isinstance(frame, dict) else None
    if not isinstance(frame, dict) or frame.get("action") != "authenticate" or not token:
        raise AuthenticationError(
            'The first frame must be {"action": "authenticate", "token": "..."}'
        )
    principal = decode_access_token(str(token), container.settings)
    try:
        return await _check_account(principal)
    except _DatabaseUnavailable:
        logger.warning(
            "websocket_account_unverified",
            operator=principal.username,
            reason="database unavailable; token signature and expiry accepted",
        )
        return principal


async def _end_session(container: Container, client: Client, message: str) -> None:
    logger.warning(
        "websocket_session_ended", operator=client.principal.username, reason=message
    )
    with contextlib.suppress(Exception):
        await client.websocket.send_json(
            {"type": "ERROR", "payload": {"code": "SESSION_ENDED", "message": message}}
        )
        await client.websocket.close(code=WS_POLICY_VIOLATION)
    await container.websockets.disconnect(client, reason=message)


async def _watch_session(container: Container, client: Client) -> None:
    """Re-check the account periodically and end the session when it lapses."""
    interval = container.settings.websocket_session_recheck_s
    while True:
        remaining = (client.principal.expires_at - datetime.now(UTC)).total_seconds()
        await asyncio.sleep(max(0.0, min(interval, remaining)))
        if datetime.now(UTC) >= client.principal.expires_at:
            await _end_session(container, client, "Access token expired")
            return
        try:
            client.principal = await _check_account(client.principal)
        except AuthenticationError as exc:
            await _end_session(container, client, exc.message)
            return
        except _DatabaseUnavailable:
            continue


async def _serve(websocket: WebSocket, channels: set[str], initial: Any = None) -> None:
    container = get_container(websocket)  # type: ignore[arg-type]
    await websocket.accept()
    try:
        principal = await _authenticate(websocket, container)
    except WebSocketDisconnect:
        return
    except AuthenticationError as exc:
        with contextlib.suppress(Exception):
            await websocket.send_json(
                {"type": "ERROR", "payload": {"code": "AUTHENTICATION_FAILED",
                                              "message": exc.message}}
            )
            await websocket.close(code=WS_POLICY_VIOLATION)
        return

    client = await container.websockets.connect(websocket, principal, channels)
    watcher = asyncio.create_task(
        _watch_session(container, client), name=f"ws-session-{client.client_id[:8]}"
    )
    try:
        first = initial() if callable(initial) else initial
        if first is not None:
            await container.websockets.send_to(client, first)

        while True:
            message = await websocket.receive_json()
            reply = await container.websockets.handle_client_message(client, message)
            if reply is not None:
                await container.websockets.send_to(client, reply)
    except WebSocketDisconnect:
        await container.websockets.disconnect(client, reason="client disconnected")
    except asyncio.CancelledError:
        await container.websockets.disconnect(client, reason="server shutdown")
        raise
    except Exception as exc:
        logger.warning("websocket_error", client_id=client.client_id, error=str(exc))
        with contextlib.suppress(Exception):
            await container.websockets.disconnect(client, reason=f"error: {exc}")
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watcher


@router.websocket("/ws/fleet")
async def ws_fleet(websocket: WebSocket) -> None:
    """Live fleet state: connection, telemetry, alerts, health.

    Sends a full fleet frame once authenticated so a client is immediately
    correct, then updates as they happen plus a periodic full frame.
    """
    container = get_container(websocket)  # type: ignore[arg-type]
    await _serve(
        websocket,
        {Channel.FLEET, Channel.EVENTS},
        lambda: {"type": "FLEET_SNAPSHOT", "payload": container.fleet.fleet_payload()},
    )


@router.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    """Every event on the bus: survivors, deliveries, missions, alerts."""
    await _serve(websocket, {Channel.EVENTS})


@router.websocket("/ws/mission/{mission_id}")
async def ws_mission(websocket: WebSocket, mission_id: str) -> None:
    """Events scoped to one mission."""
    await _serve(websocket, {Channel.mission(mission_id), Channel.EVENTS})


@router.websocket("/ws/drone/{drone_id}")
async def ws_drone(websocket: WebSocket, drone_id: str) -> None:
    """Telemetry and events for one aircraft."""
    container = get_container(websocket)  # type: ignore[arg-type]
    drone_id = drone_id.upper()

    def snapshot() -> dict[str, Any] | None:
        if not container.fleet.connection_manager.has(drone_id):
            return None
        return {"type": "DRONE_SNAPSHOT", "payload": container.fleet.snapshot(drone_id)}

    await _serve(websocket, {Channel.drone(drone_id)}, snapshot)

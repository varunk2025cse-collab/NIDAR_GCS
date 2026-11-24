"""Command completion must be proven by evidence that post-dates the command.

FakeDroneAdapter (tests/fakes.py) is a scripted test double; these tests pin
the GCS's reasoning about evidence, not real PX4 behaviour.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import DroneRole
from app.core.enums import CommandState, CommandType, ConnectionState, OperatorRole
from app.core.exceptions import DroneNotConnectedError
from app.core.security import TokenPrincipal
from app.drone.state import DroneState
from app.realtime.event_bus import EventType


@pytest.fixture
def principal() -> TokenPrincipal:
    return TokenPrincipal(
        operator_id=uuid.uuid4(), username="bench-operator", role=OperatorRole.OPERATOR,
        token_id="test", expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def _quiet_state() -> DroneState:
    """A connected aircraft state with no live stream behind it, so the test
    alone decides when each reading arrives."""
    state = DroneState(
        drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
        endpoint="udpin://0.0.0.0:14541",
    )
    state.set_connection_state(ConnectionState.CONNECTED)
    return state


async def test_reading_from_before_the_command_is_not_evidence(command_service) -> None:
    """The aircraft was already reporting RETURN_TO_LAUNCH when an RTL was
    sent. That old reading must not mark the new RTL COMPLETED -- including
    when it shares the send's clock tick (15.6 ms on Windows)."""
    state = _quiet_state()
    state.flight_mode.set("RETURN_TO_LAUNCH")
    sent = time.monotonic()  # same tick as the reading, or later

    command_service._settings.command.verification_timeout_s = 0.2
    verified, observed = await command_service._verify(
        state, lambda s: s.flight_mode.value == "RETURN_TO_LAUNCH", ("flight_mode",), sent
    )
    assert verified is False
    assert observed["fresh_evidence"] is False


async def test_reading_after_the_command_is_evidence(command_service) -> None:
    state = _quiet_state()
    sent = time.monotonic()
    await asyncio.sleep(0.05)  # several clock ticks later
    state.flight_mode.set("RETURN_TO_LAUNCH")
    command_service._settings.command.verification_timeout_s = 0.5
    verified, observed = await command_service._verify(
        state, lambda s: s.flight_mode.value == "RETURN_TO_LAUNCH", ("flight_mode",), sent
    )
    assert verified is True
    assert observed["flight_mode"] == "RETURN_TO_LAUNCH"


async def test_full_command_still_completes_on_fresh_evidence(
    command_service, principal, live_fleet
) -> None:
    outcome = await command_service.execute(
        drone_id="D1", command_type=CommandType.RTL, principal=principal
    )
    assert outcome.state is CommandState.COMPLETED
    assert outcome.verified is True


async def test_link_loss_during_verification_is_reported_as_unknown(
    command_service, principal, adapters, monkeypatch
) -> None:
    fake = adapters.get("D1")
    fake.commands_change_state = False  # PX4 says yes; nothing changes
    monkeypatch.setattr(command_service._settings.command, "verification_timeout_s", 5.0)

    async def drop_link() -> None:
        await asyncio.sleep(0.1)
        fake.stop_streaming()  # telemetry stops; the watchdog declares loss

    dropper = asyncio.create_task(drop_link())
    started = asyncio.get_running_loop().time()
    outcome = await command_service.execute(
        drone_id="D1", command_type=CommandType.RTL, principal=principal
    )
    await dropper

    assert outcome.acknowledged is True
    assert outcome.state is CommandState.UNKNOWN
    assert outcome.verified is False
    assert outcome.verification["link_lost"] is True
    assert "link was lost" in outcome.detail
    # It stopped when the link went, not at the 5 s verification timeout.
    assert asyncio.get_running_loop().time() - started < 3.0


async def test_link_lost_before_dispatch_closes_the_command(
    command_service, principal, live_fleet, collected_events, monkeypatch
) -> None:
    def gone(drone_id: str):
        raise DroneNotConnectedError(f"{drone_id} has no live transport")

    monkeypatch.setattr(live_fleet.connection_manager, "require_adapter", gone)
    with pytest.raises(DroneNotConnectedError):
        await command_service.execute(
            drone_id="D1", command_type=CommandType.LAND, principal=principal
        )
    await asyncio.sleep(0.05)

    updates = [e.payload for e in collected_events if e.type == EventType.COMMAND_UPDATED]
    assert updates, "the command lifecycle must be published even when it fails early"
    assert updates[-1]["state"] == "FAILED"
    assert updates[-1]["result_code"] == "LINK_LOST"

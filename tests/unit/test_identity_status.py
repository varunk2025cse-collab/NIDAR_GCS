"""Explicit identity status (Phase 2.1).

``identity_verified`` answered "may this aircraft be commanded". The operator
also needs to know *why not*: a different airframe answered (REJECTED), nothing
answered yet (UNVERIFIED), or the probe was switched off for bench work
(NOT_PROBED). The identity probe is patched here and the transport is the
FakeDroneAdapter test double; neither is evidence about a real aircraft.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.core.config import ConnectionConfig, DroneConfig, DroneRole, Settings, TelemetryRatesConfig
from app.core.enums import ConnectionState
from app.drone.connection import DroneConnection
from app.drone.identity import ProbeResult
from app.drone.types import VehicleIdentity


@pytest.fixture
def d3() -> DroneConfig:
    return DroneConfig(
        drone_id="D3", role=DroneRole.DELIVERY, system_id=3,
        connection_endpoint="udpin://0.0.0.0:14543", mavsdk_server_port=50053,
    )


def _config(probe: bool = True) -> ConnectionConfig:
    return ConnectionConfig(
        heartbeat_degraded_s=0.3, heartbeat_lost_s=0.8, connect_timeout_s=2.0,
        identity_probe_timeout_s=0.5, reconnect_initial_delay_s=0.05, reconnect_max_delay_s=0.1,
        require_identity_probe=probe, fail_closed_on_identity=True,
    )


def _probe(system_id: int | None):
    async def fake_probe(endpoint, timeout_s, expected_system_id=None):
        if system_id is None:
            return None
        return ProbeResult(
            identity=VehicleIdentity(system_id=system_id, component_id=1,
                                     autopilot="MAV_AUTOPILOT_ARDUPILOTMEGA",
                                     observed_at=datetime.now(UTC)),
            heartbeats_seen=3,
        )
    return fake_probe


async def _connect(connection: DroneConnection, seconds: float = 0.4) -> None:
    await connection.start()
    await asyncio.sleep(seconds)


async def test_matching_identity_is_verified(monkeypatch, d3, bus, adapters) -> None:
    monkeypatch.setattr("app.drone.connection.probe_identity", _probe(3))
    connection = DroneConnection(d3, _config(), TelemetryRatesConfig(), bus, adapters)
    await _connect(connection)
    try:
        assert connection.state.identity_status == "VERIFIED"
        assert connection.state.identity_verified is True
    finally:
        await connection.stop()


async def test_different_airframe_is_rejected_and_alerted(
    monkeypatch, d3, bus, adapters, live_fleet, geofence_service, settings
) -> None:
    from app.services.safety_engine import SafetyEngine

    monkeypatch.setattr("app.drone.connection.probe_identity", _probe(1))
    connection = DroneConnection(d3, _config(), TelemetryRatesConfig(), bus, adapters)
    await _connect(connection)
    await connection.stop()

    state = connection.state
    assert state.identity_status == "REJECTED"
    assert state.identity_verified is False
    assert "expected 3, observed 1" in state.identity_reason
    assert state.card(live_fleet.policy)["identity_status"] == "REJECTED"

    engine = SafetyEngine(live_fleet, geofence_service, bus, settings)
    conditions = engine._check_connection(state)
    assert [c.code for c in conditions] == ["IDENTITY_REJECTED"]
    assert "unexpected aircraft" in conditions[0].message


async def test_silence_is_unverified_not_rejected(
    monkeypatch, d3, bus, adapters, collected_events
) -> None:
    from app.realtime.event_bus import EventType

    monkeypatch.setattr("app.drone.connection.probe_identity", _probe(None))
    connection = DroneConnection(d3, _config(), TelemetryRatesConfig(), bus, adapters)
    await _connect(connection)
    await connection.stop()
    assert connection.state.identity_status == "UNVERIFIED"
    assert "no vehicle heartbeat" in connection.state.identity_reason
    # Nobody answered, so nothing may tell the operator a wrong aircraft did.
    assert not [e for e in collected_events if e.type == EventType.DRONE_IDENTITY_MISMATCH]


async def test_probe_disabled_is_labelled_not_probed(d3, bus, adapters) -> None:
    connection = DroneConnection(d3, _config(probe=False), TelemetryRatesConfig(), bus, adapters)
    await _connect(connection)
    try:
        assert connection.state.connection_state is ConnectionState.CONNECTED
        assert connection.state.identity_status == "NOT_PROBED"
        assert "not observed" in connection.state.identity_reason
    finally:
        await connection.stop()


async def test_link_loss_requires_reverification(monkeypatch, d3, bus, adapters) -> None:
    monkeypatch.setattr("app.drone.connection.probe_identity", _probe(3))
    connection = DroneConnection(d3, _config(), TelemetryRatesConfig(), bus, adapters)
    await _connect(connection)
    try:
        assert connection.state.identity_status == "VERIFIED"
        connection.state.set_connection_state(ConnectionState.DISCONNECTED, "test: link dropped")
        assert connection.state.identity_status == "UNVERIFIED"
        assert connection.state.identity_verified is False
    finally:
        await connection.stop()


@pytest.mark.parametrize("environment", ["field", "production"])
def test_field_configuration_refuses_a_disabled_probe(environment: str) -> None:
    with pytest.raises(ValidationError, match="REQUIRE_IDENTITY_PROBE"):
        Settings(environment=environment, connection=ConnectionConfig(require_identity_probe=False))


def test_bench_may_disable_the_probe() -> None:
    settings = Settings(
        environment="bench",
        # Bench refuses placeholder secrets (see config); this test is about the probe.
        secret_key="bench-test-secret-key-0123456789abcdef",
        connection=ConnectionConfig(require_identity_probe=False),
    )
    assert settings.connection.require_identity_probe is False


def test_receive_only_can_be_enabled_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("CONNECTION__RECEIVE_ONLY", "true")
    settings = Settings(_env_file=None)
    assert settings.connection.receive_only is True


async def test_receive_only_blocks_autopilot_parameter_refresh(d3, bus, adapters) -> None:
    connection = DroneConnection(
        d3, ConnectionConfig(receive_only=True), TelemetryRatesConfig(), bus, adapters
    )
    assert await connection.read_autopilot_config() is None


async def test_reconnect_attempt_keeps_link_lost_alert(
    d3, live_fleet, geofence_service, bus, settings
) -> None:
    """Retrying the link is not a recovery; the alert must not clear and
    re-raise on every attempt. State is set by hand -- no aircraft involved."""
    from app.core.enums import ConnectionState
    from app.drone.state import DroneState
    from app.services.safety_engine import SafetyEngine

    engine = SafetyEngine(live_fleet, geofence_service, bus, settings)
    state = DroneState(drone_id=d3.drone_id, role=d3.role, system_id=d3.system_id,
                       component_id=1, endpoint=d3.connection_endpoint)
    state.set_connection_state(ConnectionState.IDENTIFYING)
    assert engine._check_connection(state) == []  # first attempt: nothing failed yet

    state.set_connection_state(ConnectionState.ERROR, "no vehicle heartbeat")
    state.reconnect_attempts = 1
    # Never heard from: a configured aircraft that is not connected -- a
    # warning, not a lost link.
    never = engine._check_connection(state)
    assert [(c.code, str(c.severity)) for c in never] == [("NOT_CONNECTED", "WARNING")]
    assert "lost" not in never[0].message

    state.mark_contact()  # it answered once, so from here on the link was lost
    for retry in (ConnectionState.CONNECTING, ConnectionState.IDENTIFYING):
        state.set_connection_state(retry)
        conditions = engine._check_connection(state)
        assert [(c.code, str(c.severity)) for c in conditions] == [("LINK_LOST", "CRITICAL")]

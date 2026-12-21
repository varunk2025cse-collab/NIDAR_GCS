"""The safety strip's data: environment, execution gate, fleet counts.

Audit findings UX-01..04: the console showed no execution state, showed
ENVIRONMENT UNKNOWN while the backend knew it was a bench station, and counted
only enabled aircraft. These tests pin the backend answer the strip renders.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.core.config import FleetConfig, Settings
from app.core.enums import ConnectionState
from app.drone.manager import DroneConnectionManager
from app.realtime.event_bus import EventBus
from app.services.command_service import CommandService
from app.services.event_service import EventService
from app.services.fleet_manager import FleetManager
from app.services.safety_state import aircraft_source, build_safety_state, execution_state
from tests.fakes import FakeAdapterRegistry


def _commands(fleet: FleetManager, events: EventService, bus: EventBus, settings: Settings):
    # The real service, with its real (deny-all) execution gate.
    return CommandService(fleet, events, bus, settings)


def test_execution_is_read_from_the_real_gate(
    offline_fleet: FleetManager, events_service: EventService, bus: EventBus, settings: Settings
) -> None:
    state = execution_state(_commands(offline_fleet, events_service, bus, settings))
    assert state["state"] == "DISABLED"
    assert state["reason_code"] == "EXECUTION_AUTHORIZATION_UNAVAILABLE"
    assert "RC transmitter" in state["reason"]


def test_execution_state_reflects_the_gate_not_a_constant() -> None:
    permissive = SimpleNamespace(require_execution_authorization=lambda _c, _m: None)
    assert execution_state(permissive)["state"] == "AVAILABLE"


def test_offline_bench_station(
    offline_fleet: FleetManager, events_service: EventService, bus: EventBus, settings: Settings
) -> None:
    bench = settings.model_copy(update={"environment": "bench"})
    state = build_safety_state(
        bench, offline_fleet, _commands(offline_fleet, events_service, bus, bench)
    )
    assert state["environment"] == "bench"
    assert state["drone_connections_enabled"] is False
    assert state["fleet"] == {"configured": 3, "enabled": 3, "linked": 0, "identity_verified": 0}
    assert state["aircraft_source"] == "NO AIRCRAFT LINKED"
    assert state["execution"]["state"] == "DISABLED"


async def test_disabled_aircraft_are_still_counted_and_listed(
    settings: Settings, fleet_config: FleetConfig, bus: EventBus, events_service: EventService,
) -> None:
    for drone in fleet_config.drones[1:]:
        drone.enabled = False
    manager = DroneConnectionManager(
        fleet_config=fleet_config, connection_config=settings.connection,
        telemetry_rates=settings.telemetry_rates, event_bus=bus,
        adapter_factory=FakeAdapterRegistry(),
    )
    fleet = FleetManager(manager, fleet_config, settings)
    state = build_safety_state(settings, fleet, _commands(fleet, events_service, bus, settings))

    assert state["fleet"]["configured"] == 3
    assert state["fleet"]["enabled"] == 1
    by_id = {a["drone_id"]: a for a in state["aircraft"]}
    assert set(by_id) == {"D1", "D2", "D3"}
    assert by_id["D2"]["enabled"] is False and by_id["D2"]["connection_state"] is None
    await manager.stop()


async def test_live_links_never_open_the_execution_gate(
    live_fleet: FleetManager, events_service: EventService, bus: EventBus, settings: Settings
) -> None:
    state = build_safety_state(
        settings, live_fleet, _commands(live_fleet, events_service, bus, settings)
    )
    assert state["fleet"]["linked"] == 3
    assert state["execution"]["state"] == "DISABLED"


def _link(verified: bool, scope: str | None = None, connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        connection_state=ConnectionState.CONNECTED if connected else ConnectionState.DISCOVERING,
        identity_verified=verified, command_scope=scope,
    )


def test_aircraft_source_needs_verified_identity_on_every_link() -> None:
    assert aircraft_source([]) == "NO AIRCRAFT LINKED"
    assert aircraft_source([_link(True, connected=False)]) == "NO AIRCRAFT LINKED"
    assert aircraft_source([_link(True, "SITL"), _link(False, "SITL")]) == "UNVERIFIED"
    assert aircraft_source([_link(True, "SITL"), _link(True, "SITL")]) == "ARDUPILOT SITL"
    assert aircraft_source([_link(True, "SITL"), _link(True)]) == "MIXED: SITL AND NON-SITL"
    assert aircraft_source([_link(True)]) == "IDENTITY-VERIFIED AIRCRAFT"

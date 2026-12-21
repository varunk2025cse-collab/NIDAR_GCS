"""Stage F5: what an attempt history says, and that the availability service
really follows delivery aircraft (the integration suite stubs that source)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import DeliveryFlightConfig, DroneConfig, DroneRole
from app.core.enums import ConnectionState
from app.drone.ardupilot_config import Context, evaluate, parameter_names
from app.drone.state import DroneState
from app.realtime.event_bus import EventBus
from app.services.delivery_kits import attempt_history, tried_by
from app.services.scout_availability import Availability
from app.services.sector_reassignment import SectorReassignmentService
from tests.unit.test_sector_reassignment import Fence, MemoryStore

A, B = uuid.uuid4(), uuid.uuid4()


def test_the_history_keeps_every_ended_attempt_and_only_those() -> None:
    first = {"drone_id": "D1", "drone_uuid": str(A), "outcome": "RELEASE_OUTCOME_UNKNOWN",
             "release_commanded_at": "t", "kit_approval_id": "k", "arrival": {"not": "kept"}}
    [kept] = attempt_history(first)
    assert kept["release_commanded_at"] == "t" and "arrival" not in kept
    second = {"history": [kept], "drone_id": "D2", "drone_uuid": str(B)}
    assert attempt_history(second) == [kept], "still being flown"
    assert tried_by(second) == (A,)
    assert tried_by({**second, "outcome": "AIRCRAFT_LOST"}) == (A, B)
    assert tried_by({**second, "again": str(A)}) == ()
    assert tried_by({}) == ()


def test_limits_have_safe_defaults() -> None:
    cfg = DeliveryFlightConfig()
    assert (cfg.max_flights_per_survivor, cfg.max_kits_per_survivor) == (3, 2)


def test_a_disabled_gripper_is_shown_but_does_not_block_a_scout() -> None:
    assert "GRIP_ENABLE" in parameter_names()
    for value in (None, 0.0):
        result = evaluate({"GRIP_ENABLE": value}, Context(1, 245))
        assert "GRIP_ENABLE" not in result["blocking"]
        [row] = [r for r in result["items"] if r["param"] == "GRIP_ENABLE"]
        assert row["value"] == value


@pytest.fixture
def service(settings, energy_model):
    def state(drone_id: str, role: DroneRole, system_id: int) -> DroneState:
        s = DroneState.from_config(DroneConfig(
            drone_id=drone_id, role=role, system_id=system_id,
            connection_endpoint="udpin://127.0.0.1:65000"))
        s.connection_state = ConnectionState.CONNECTED
        s.identity_verified = True
        s.in_air.set(True)
        s.flight_mode.set("AUTO")
        return s

    from app.core.freshness import FreshnessPolicy

    states = {"S1": state("S1", DroneRole.SCOUT, 1), "D1": state("D1", DroneRole.DELIVERY, 2)}
    fleet = SimpleNamespace(states=states, state=lambda d: states[d],
                            policy=FreshnessPolicy(settings.freshness))
    svc = SectorReassignmentService(fleet, None, Fence(), MemoryStore(), EventBus(), settings,
                                    energy_model)
    svc.proposed = []  # type: ignore[attr-defined]

    async def propose(drone_id: str, reason: str) -> Any:
        svc.proposed.append(drone_id)  # type: ignore[attr-defined]

    svc._propose = propose  # type: ignore[method-assign]
    return svc


async def test_a_delivery_aircraft_is_followed_and_its_airspace(service, monkeypatch) -> None:
    age = {"S1": 0.1, "D1": 0.1}
    monkeypatch.setattr(DroneState, "contact_age_s", lambda self: age[self.drone_id])
    await service.tick()
    assert service.tracker("D1").state is Availability.AVAILABLE
    assert str(service.airspace_check("D1").status) == "WARN", "airborne: not clear"

    service._fleet.states["D1"].in_air.set(False)
    await service.tick()
    assert str(service.airspace_check("D1").status) == "PASS", "seen on the ground"

    age.update(S1=9999.0, D1=9999.0)
    await service.tick()
    assert service.tracker("D1").state is Availability.UNAVAILABLE
    assert service.proposed == ["S1"], "no sector reassignment for a delivery aircraft"
    assert [a["drone_id"] for a in service.availability()] == ["S1"]

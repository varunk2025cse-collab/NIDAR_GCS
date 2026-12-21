from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.api.system import _active_alert_responses, dashboard
from app.core.enums import MissionState
from app.core.exceptions import ExecutionAuthorizationError


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = 0

    async def execute(self, _statement):
        self.calls += 1
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_dashboard_returns_full_mission_record() -> None:
    mission_id = uuid.uuid4()
    created = datetime(2026, 12, 1, tzinfo=UTC)
    started = datetime(2026, 12, 2, tzinfo=UTC)
    mission = SimpleNamespace(
        id=mission_id,
        name="Flood sector search",
        description="North river bank",
        state=MissionState.SEARCHING,
        created_at=created,
        started_at=started,
        ended_at=None,
        state_changed_at=started,
        search_altitude_m=35.0,
        delivery_altitude_m=18.0,
        max_duration_s=1800,
        abort_reason=None,
        failure_reason=None,
    )

    class Missions:
        async def active_mission(self, _session):
            return mission

        def timing(self, _mission):
            return {"elapsed_s": 60.0, "remaining_s": 1740.0}

    class Survivors:
        async def summary(self, _session, _mission_id):
            return {"found": 2, "delivered": 0}

    class Events:
        async def timeline(self, *_args, **_kwargs):
            return []

    class Health:
        async def check_all(self):
            return {
                "status": "OK",
                "checked_at": datetime.now(UTC),
                "uptime_s": 10.0,
                "environment": "test",
                "components": [],
            }

    def deny(_command: object, _mission: object) -> None:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_UNAVAILABLE")

    services = SimpleNamespace(
        missions=Missions(),
        fleet=SimpleNamespace(
            summary=lambda: {"online": 1, "total": 3}, cards=lambda: [],
            states={}, configured_drones=lambda: [],
        ),
        survivors=Survivors(),
        events=Events(),
        health=Health(),
        safety=SimpleNamespace(active_alerts=lambda: []),
        settings=SimpleNamespace(environment="bench", enable_drone_connections=False),
        commands=SimpleNamespace(require_execution_authorization=deny),
    )
    response = await dashboard(None, services, _Session())

    assert response.safety.environment == "bench"
    assert response.safety.execution.state == "DISABLED"
    assert response.mission is not None
    assert response.mission.id == mission_id
    assert response.mission.description == "North river bank"
    assert response.mission.created_at == created
    assert response.mission.search_altitude_m == 35.0
    assert response.mission.state == MissionState.SEARCHING


@pytest.mark.asyncio
async def test_active_alert_acknowledgement_is_additive_and_does_not_clear_alert() -> None:
    alert_id = uuid.uuid4()
    acknowledged_at = datetime(2026, 12, 10, tzinfo=UTC)
    alert = {
        "alert_id": str(alert_id),
        "code": "BATTERY_LOW",
        "category": "BATTERY",
        "severity": "WARNING",
        "message": "Battery is low",
        "drone_id": "D1",
        "mission_id": None,
        "evidence": {},
        "raised_at": acknowledged_at.isoformat(),
        "last_seen_at": acknowledged_at.isoformat(),
    }
    session = _Session([(alert_id, acknowledged_at)])
    services = SimpleNamespace(safety=SimpleNamespace(active_alerts=lambda: [alert]))

    response = await _active_alert_responses(session, services)

    assert len(response) == 1
    assert response[0].alert_id == alert_id
    assert response[0].acknowledged_at == acknowledged_at
    assert response[0].code == "BATTERY_LOW"
    assert session.calls == 1


@pytest.mark.asyncio
async def test_unpersisted_active_alert_remains_visible_without_acknowledgement() -> None:
    alert = {
        "alert_id": None,
        "code": "TELEMETRY_STALE",
        "category": "TELEMETRY",
        "severity": "WARNING",
        "message": "Telemetry is stale",
        "drone_id": "D2",
        "mission_id": None,
        "evidence": {},
        "raised_at": "2026-12-10T00:00:00+00:00",
        "last_seen_at": "2026-12-10T00:00:00+00:00",
    }
    session = _Session()
    services = SimpleNamespace(safety=SimpleNamespace(active_alerts=lambda: [alert]))

    response = await _active_alert_responses(session, services)

    assert len(response) == 1
    assert response[0].acknowledged_at is None
    assert session.calls == 0

"""Regression tests: execution evidence for sector completion and delivery arrival.

Aircraft are FakeDroneAdapters (test doubles); the database is replaced by
small fakes. Software verification only -- not PX4 or hardware validation.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.core.enums import DeliveryState, SectorState, TelemetryStatus
from app.drone.types import MissionProgress
from app.services.delivery_manager import DeliveryManager
from app.services.fleet_manager import FleetManager
from app.services.search_manager import SearchSectorManager


@dataclass
class Sector:
    sector_code: str
    assigned_drone_uuid: uuid.UUID
    state: SectorState = SectorState.IN_PROGRESS
    progress: float = 0.0
    progress_observed_at: Any = None
    completion_time: Any = None
    id: uuid.UUID = field(default_factory=uuid.uuid4)


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows


class SectorSession:
    def __init__(self, sectors: list[Sector]) -> None:
        self.sectors = sectors

    async def execute(self, _stmt: Any) -> _Rows:
        return _Rows(self.sectors)


@pytest.fixture
def search(live_fleet: FleetManager, command_service, geofence_service, events_service,
           bus, settings, monkeypatch) -> tuple[SearchSectorManager, list[str]]:
    manager = SearchSectorManager(live_fleet, command_service, geofence_service,
                                  events_service, bus, settings)
    d1 = uuid.uuid4()
    monkeypatch.setattr(live_fleet, "drone_id_for_uuid", lambda u: "D1" if u == d1 else None)
    transitions: list[str] = []

    async def transition(session: Any, sector: Sector, to: SectorState) -> None:
        sector.state = to
        transitions.append(str(to))

    async def emit(*a: Any, **k: Any) -> None:
        return None

    async def uploaded(session: Any, sector: Sector) -> int:
        return 12  # the plan this GCS uploaded had 12 items

    monkeypatch.setattr(manager, "_transition", transition)
    monkeypatch.setattr(manager, "_emit_update", emit)
    monkeypatch.setattr(manager, "_uploaded_item_count", uploaded)
    manager.d1_uuid = d1  # type: ignore[attr-defined]
    return manager, transitions


async def test_sector_completes_only_on_progress_for_the_uploaded_plan(search, adapters) -> None:
    manager, transitions = search
    sector = Sector("S1", manager.d1_uuid)  # type: ignore[attr-defined]

    # The aircraft reports a *different* mission finishing (5/5): not evidence.
    adapters.get("D1").current_mission_progress = MissionProgress(5, 5)
    await asyncio.sleep(0.1)
    await manager.sync_progress(SectorSession([sector]), uuid.uuid4())
    assert sector.state is SectorState.IN_PROGRESS and transitions == []

    # Our 12-item plan, half done: progress, not completion.
    adapters.get("D1").current_mission_progress = MissionProgress(6, 12)
    await asyncio.sleep(0.1)
    await manager.sync_progress(SectorSession([sector]), uuid.uuid4())
    assert sector.progress == pytest.approx(0.5) and transitions == []

    adapters.get("D1").current_mission_progress = MissionProgress(12, 12)
    await asyncio.sleep(0.1)
    await manager.sync_progress(SectorSession([sector]), uuid.uuid4())
    assert transitions == ["COMPLETED"]


async def test_progress_loop_runs_without_an_operator(search, monkeypatch) -> None:
    manager, _ = search
    calls: list[int] = []

    async def sync_all(session: Any) -> int:
        calls.append(1)
        return 0

    @contextlib.asynccontextmanager
    async def scope():  # noqa: ANN202
        yield object()

    import app.database.session as session_module

    monkeypatch.setattr(session_module, "session_scope_optional", scope)
    monkeypatch.setattr(manager, "sync_all_progress", sync_all)
    manager._progress_interval_s = 0.02
    await manager.start()
    await asyncio.sleep(0.15)
    await manager.stop()
    assert len(calls) >= 2


# ---------------------------------------------------------------------------
# delivery arrival needs a current position
# ---------------------------------------------------------------------------
@dataclass
class Task:
    state: DeliveryState = DeliveryState.EN_ROUTE
    arrived_at: Any = None


@pytest.fixture
def arrival(delivery_manager: DeliveryManager, monkeypatch) -> tuple[DeliveryManager, list[str]]:
    task = Task()
    transitions: list[str] = []

    class TaskSession:
        async def get(self, _model: Any, _id: Any) -> Task:
            return task

    @contextlib.asynccontextmanager
    async def scope():  # noqa: ANN202
        yield TaskSession()

    async def transition(session: Any, t: Task, to: DeliveryState, **k: Any) -> None:
        t.state = to
        transitions.append(str(to))

    import app.database.session as session_module

    monkeypatch.setattr(session_module, "session_scope_optional", scope)
    monkeypatch.setattr(delivery_manager, "_transition", transition)
    return delivery_manager, transitions


async def test_arrival_is_recorded_from_a_fresh_position(arrival, adapters) -> None:
    manager, transitions = arrival
    here = adapters.get("D3").current_position
    await asyncio.wait_for(
        manager._monitor_arrival(uuid.uuid4(), "D3", here.latitude, here.longitude), 5
    )
    assert transitions == ["AT_TARGET"]


async def test_stale_position_at_the_target_is_not_arrival(arrival, adapters, live_fleet,
                                                           monkeypatch) -> None:
    manager, transitions = arrival
    here = adapters.get("D3").current_position
    monkeypatch.setattr(live_fleet.policy, "status",
                        lambda stream, value, now=None: TelemetryStatus.STALE)
    task = asyncio.create_task(
        manager._monitor_arrival(uuid.uuid4(), "D3", here.latitude, here.longitude)
    )
    await asyncio.sleep(2.5)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert transitions == []


# ---------------------------------------------------------------------------
# deployment: placeholder secrets are refused next to aircraft
# ---------------------------------------------------------------------------
def test_bench_and_field_refuse_placeholder_secrets() -> None:
    from pydantic import ValidationError

    from app.core.config import Settings

    strong = "x" * 40
    ok = Settings(environment="bench", secret_key=strong,
                  companion_api_keys={"D1": "k" * 32}, video_gateway_api_password="p" * 20)
    assert ok.environment == "bench"
    for bad in (
        {"secret_key": "CHANGE-ME-IN-PRODUCTION"},
        {"secret_key": "short-but-valid-length"},
        {"secret_key": strong, "companion_api_keys": {"D1": "REPLACE-WITH-D1-KEY"}},
        {"secret_key": strong, "video_gateway_api_password": "REPLACE-WITH-A-RANDOM-SECRET"},
    ):
        with pytest.raises(ValidationError, match="refused"):
            Settings(environment="bench", **bad)
    # Development keeps working with the defaults.
    assert Settings(environment="development").secret_key

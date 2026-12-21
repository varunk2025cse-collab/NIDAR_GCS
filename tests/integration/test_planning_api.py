"""Mission planning through the HTTP API, against a real PostGIS database.

This is the contract the Planning workspace is built on: every request the
console makes while an operator plans a mission, with the role checks and the
refusals it has to surface. No aircraft is connected, so preflight and launch
must refuse -- which is itself part of the contract.

Run with a throwaway database (the fixtures drop and recreate every table):

    TEST_DATABASE_URL=postgresql+asyncpg://gcs:gcs@localhost:5432/nidar_gcs_test \\
        pytest tests/integration/test_planning_api.py
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_session
from app.container import Container
from app.core.config import get_fleet_config
from app.core.enums import OperatorRole, SectorState
from app.core.security import hash_password
from app.models.operator import Operator
from app.models.search_sector import SearchSector
from app.realtime.event_bus import EventBus, set_event_bus

PASSWORD = "planning-test-password"

#: ~600 m x 500 m, in the operator's (latitude, longitude) order.
AREA = [(12.9700, 77.5900), (12.9700, 77.5955), (12.9655, 77.5955), (12.9655, 77.5900)]
SHIFTED = [(lat + 0.001, lon) for lat, lon in AREA]
BOWTIE = [AREA[0], AREA[2], AREA[1], AREA[3]]


def points(ring: list[tuple[float, float]]) -> dict:
    return {"points": [{"latitude": lat, "longitude": lon} for lat, lon in ring]}


@pytest.fixture
async def api(engine, wired_database, settings, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    import app.core.security as security
    from app.main import app

    # Login signs with the container's settings; the token decoder looks them
    # up by name. In production they are the same object -- make them so here.
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Operator(username="planner", password_hash=hash_password(PASSWORD),
                         role=OperatorRole.OPERATOR, is_active=True),
                Operator(username="watcher", password_hash=hash_password(PASSWORD),
                         role=OperatorRole.VIEWER, is_active=True),
            ]
        )
        await session.commit()

    async def session_dependency() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    # A fresh bus per test: the process-wide one is bound to the first test's
    # event loop and would carry its events into the next test's database.
    bus = EventBus()
    set_event_bus(bus)
    container = Container(settings=settings, fleet_config=get_fleet_config(), event_bus=bus)
    await container.startup()
    app.state.container = container
    app.dependency_overrides[get_session] = session_dependency
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://gcs/api/v1") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_session, None)
        await container.shutdown()
        set_event_bus(None)


async def login(api: httpx.AsyncClient, username: str) -> dict[str, str]:
    response = await api.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def create_mission(api: httpx.AsyncClient, headers: dict[str, str]) -> str:
    response = await api.post(
        "/missions",
        headers=headers,
        json={
            "name": "Planning API test",
            "search_area": points(AREA),
            "search_altitude_m": 40,
            "delivery_altitude_m": 20,
            "max_duration_s": 1800,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def ring_of(feature: dict) -> list[tuple[float, float]]:
    """(lat, lon) pairs from a GeoJSON polygon, without the closing point."""
    coords = feature["geometry"]["coordinates"][0]
    return [(lat, lon) for lon, lat in coords[:-1]]


async def test_viewer_cannot_plan(api) -> None:
    viewer = await login(api, "watcher")
    response = await api.post("/missions", headers=viewer, json={"name": "nope"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "NOT_AUTHORIZED"


async def test_self_intersecting_search_area_is_refused(api) -> None:
    operator = await login(api, "planner")
    response = await api.post(
        "/missions", headers=operator, json={"name": "Bow-tie", "search_area": points(BOWTIE)}
    )
    assert response.status_code == 422
    assert "cross" in str(response.json()["error"]["details"])


async def test_search_area_round_trips_in_geojson_order(api) -> None:
    operator = await login(api, "planner")
    mission_id = await create_mission(api, operator)
    response = await api.get(f"/missions/{mission_id}/map", headers=operator)
    assert response.status_code == 200
    # Stored and served as GeoJSON [lon, lat]; the console converts back.
    assert ring_of(response.json()["search_area"]) == pytest.approx(AREA)


async def test_full_planning_workflow(api) -> None:
    operator = await login(api, "planner")
    mission_id = await create_mission(api, operator)
    base = f"/missions/{mission_id}"

    # Details edit.
    response = await api.patch(
        base, headers=operator, json={"name": "Renamed", "search_altitude_m": 45}
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Renamed"

    # Aircraft assignment, read back through the mission state.
    response = await api.post(f"{base}/drones", headers=operator, json={"drone_ids": ["D1", "D2"]})
    assert response.status_code == 200
    state = (await api.get(f"{base}/state", headers=operator)).json()
    assert {d["drone_id"] for d in state["drones"]} == {"D1", "D2"}

    # Sectors: partition once; a second partition is a conflict, not a crash.
    partition = f"{base}/sectors/auto-partition"
    response = await api.post(partition, headers=operator, json={"sector_count": 2})
    assert response.status_code == 200
    sectors = response.json()
    assert [s["sector_code"] for s in sectors] == ["S1", "S2"]
    assert all(s["progress"] is None and s["progress_status"] == "NOT_STARTED" for s in sectors)
    response = await api.post(partition, headers=operator, json={"sector_count": 3})
    assert response.status_code == 409

    # The area cannot change under existing sectors.
    response = await api.patch(base, headers=operator, json={"search_area": points(SHIFTED)})
    assert response.status_code == 409

    # Waypoints from the camera footprint, read back with coordinates.
    s1 = sectors[0]["id"]
    response = await api.post(
        f"{base}/sectors/{s1}/waypoints", headers=operator,
        json={"horizontal_fov_deg": 62.2, "overlap_fraction": 0.2},
    )
    assert response.status_code == 200
    generated = response.json()
    assert len(generated) >= 2
    listed = (await api.get(f"{base}/sectors/{s1}/waypoints", headers=operator)).json()
    assert [w["sequence"] for w in listed] == list(range(len(generated)))
    lats = [lat for lat, _ in AREA]
    lons = [lon for _, lon in AREA]
    for w in listed:
        assert min(lats) - 1e-6 <= w["latitude"] <= max(lats) + 1e-6
        assert min(lons) - 1e-6 <= w["longitude"] <= max(lons) + 1e-6
        assert w["relative_altitude_m"] == 45

    # Sector assignment resolves to the registered airframe.
    registry_rows = (await api.get("/drones/registry", headers=operator)).json()
    registry = {r["drone_id"]: r["id"] for r in registry_rows}
    response = await api.post(
        f"{base}/sectors/{s1}/assign", headers=operator, json={"drone_id": "D1"}
    )
    assert response.status_code == 200
    assert response.json()["state"] == "ASSIGNED"
    assert response.json()["assigned_drone_uuid"] == registry["D1"]

    # Re-plan: clearing an unflown plan frees the area for editing.
    response = await api.delete(f"{base}/sectors", headers=operator)
    assert response.status_code == 200
    assert response.json()["detail"]["deleted"] == 2
    response = await api.patch(base, headers=operator, json={"search_area": points(SHIFTED)})
    assert response.status_code == 200
    stored = (await api.get(f"{base}/map", headers=operator)).json()["search_area"]
    assert ring_of(stored) == pytest.approx(SHIFTED)

    # Geofence: too small is refused; a real one attaches and is served.
    tiny = [(12.97, 77.59), (12.97, 77.59001), (12.96999, 77.59)]
    response = await api.post(
        "/geofences", headers=operator, json={"name": "tiny", "boundary": points(tiny)}
    )
    assert response.status_code == 422
    fence = [(12.9715, 77.5885), (12.9715, 77.5970), (12.9640, 77.5970), (12.9640, 77.5885)]
    response = await api.post(
        "/geofences", headers=operator,
        json={
            "name": "Test fence",
            "fence_type": "INCLUSION",
            "boundary": points(fence),
            "max_altitude_m": 120,
        },
    )
    assert response.status_code == 201
    fence_id = response.json()["id"]
    response = await api.post(f"/geofences/{fence_id}/attach/{mission_id}", headers=operator)
    assert response.status_code == 200
    served = (await api.get(f"{base}/map", headers=operator)).json()["geofences"]["features"]
    assert [f["properties"]["name"] for f in served] == ["Test fence"]

    # Preflight reads the (absent) aircraft and reports, without sending anything.
    await api.post(partition, headers=operator, json={"sector_count": 2})
    response = await api.post(f"{base}/preflight", headers=operator)
    assert response.status_code == 200
    report = response.json()
    assert report["ready"] is False
    checks = {(c["check"], c["drone"]): c["status"] for c in report["checks"]}
    assert checks[("GEOFENCE", None)] == "PASS"
    assert checks[("CONNECTION", "D1")] == "FAIL"

    # Launch is refused by the backend for the same reasons. There is no override.
    start_headers = {**operator, "Idempotency-Key": "planning-api-start"}
    response = await api.post(f"{base}/start", headers=start_headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "EXECUTION_AUTHORIZATION_DENIED"
    assert response.json()["error"]["details"]["reason"] == "PREFLIGHT_FAILED"


async def test_started_sectors_cannot_be_cleared(api, engine) -> None:
    operator = await login(api, "planner")
    mission_id = await create_mission(api, operator)
    await api.post(
        f"/missions/{mission_id}/sectors/auto-partition",
        headers=operator,
        json={"sector_count": 2},
    )

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        await session.execute(
            update(SearchSector)
            .where(SearchSector.sector_code == "S1")
            .values(state=SectorState.IN_PROGRESS)
        )
        await session.commit()

    response = await api.delete(f"/missions/{mission_id}/sectors", headers=operator)
    assert response.status_code == 409
    assert response.json()["error"]["details"]["sectors"] == ["S1"]


async def test_viewer_cannot_change_a_plan(api) -> None:
    operator = await login(api, "planner")
    viewer = await login(api, "watcher")
    mission_id = await create_mission(api, operator)
    base = f"/missions/{mission_id}"
    partition = f"{base}/sectors/auto-partition"
    response = await api.post(partition, headers=viewer, json={"sector_count": 2})
    assert response.status_code == 403
    assert (await api.delete(f"{base}/sectors", headers=viewer)).status_code == 403
    assert (await api.patch(base, headers=viewer, json={"name": "x"})).status_code == 403
    # Reading the plan is allowed.
    assert (await api.get(f"{base}/map", headers=viewer)).status_code == 200

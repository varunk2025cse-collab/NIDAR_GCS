"""Stage D phase D2 against a real PostgreSQL + PostGIS database.

Runs only with TEST_DATABASE_URL pointing at a throwaway database (the
fixture refuses nidar_gcs_test, the bench and production databases). Every
aircraft is synthetic (SYN-*), its telemetry is set in memory on a real
DroneState, and nothing opens a socket or a serial port.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from geoalchemy2.shape import from_shape
from shapely.geometry import Point
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import DroneConfig, DroneRole, SafetyThresholds, TelemetryFreshnessConfig
from app.core.energy import EnergyModelConfig
from app.core.enums import ConnectionState, GeofenceStatus, MissionState, TaskState, TaskType
from app.core.freshness import FreshnessPolicy
from app.drone.state import DroneState
from app.drone.types import Battery, HealthReport, Position
from app.models.drone import Drone
from app.models.event import MissionEvent
from app.models.mission import Mission, MissionDroneAssignment
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector, Waypoint
from app.realtime.event_bus import EventBus
from app.services.assignment import AssignmentService
from app.services.decision_log import DECISION_EVENT, Provenance
from app.services.eligibility import EligibilityPolicy
from app.services.eligibility_facts import EligibilityFactsReader
from app.services.event_service import EventService
from app.services.task_service import TASK_EVENT, TaskService
from app.services.video_service import CameraDefinition, CameraKind

pytestmark = pytest.mark.integration

BASE = (10.0, 70.0)


# ---------------------------------------------------------------------------
# synthetic fleet (in memory) -- no links
# ---------------------------------------------------------------------------
class _Fleet:
    def __init__(self) -> None:
        self.policy = FreshnessPolicy(TelemetryFreshnessConfig())
        self.configs: dict[str, DroneConfig] = {}
        self.uuids: dict[str, uuid.UUID] = {}
        self.states: dict[str, DroneState] = {}

    def drone_config(self, drone_id):
        return self.configs.get(drone_id)

    def drone_uuid(self, drone_id):
        return self.uuids.get(drone_id)

    def state(self, drone_id):
        return self.states[drone_id]


class _Video:
    def __init__(self) -> None:
        self.by_drone: dict[str, list[CameraDefinition]] = {}

    def cameras(self, drone_id=None):
        return list(self.by_drone.get(drone_id, []))


class _Safety:
    def __init__(self) -> None:
        self.alerts: list[dict] = []

    def active_alerts(self):
        return list(self.alerts)


def _ready_state(config: DroneConfig, position=BASE, battery=90.0) -> DroneState:
    state = DroneState.from_config(config)
    state.connection_state = ConnectionState.CONNECTED
    state.identity_status = "VERIFIED"
    state.identity_verified = True
    state.battery.set(Battery(remaining_percent=battery, voltage_v=None, current_a=None))
    state.position.set(Position(position[0], position[1], 0.0, None))
    state.home.set(Position(BASE[0], BASE[1], 0.0, None))
    state.in_air.set(False)
    state.armed.set(False)  # every ArduPilot heartbeat reports it (Stage 1A reads it)
    state.health.set(HealthReport(True, True, True, True, True, True, False))
    state.geofence_status = GeofenceStatus.INSIDE
    return state


@pytest.fixture
def harness(engine):
    # Production-default thresholds, built without Settings so no .env is read.
    fleet, video, safety = _Fleet(), _Video(), _Safety()
    events = EventService(EventBus())
    tasks = TaskService(events, provenance=Provenance.TEST)
    facts = EligibilityFactsReader(fleet, video, safety)
    policy = EligibilityPolicy.from_settings(SimpleNamespace(safety=SafetyThresholds()),
                                             EnergyModelConfig())
    service = AssignmentService(tasks, facts, events, lambda: policy,
                                provenance=Provenance.TEST)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return type("H", (), dict(fleet=fleet, video=video, safety=safety, tasks=tasks,
                              service=service, factory=factory, events=events))


async def _add_drone(h, session, drone_id, *, scout=True, member_of=None, position=BASE,
                     battery=90.0) -> Drone:
    row = Drone(drone_id=drone_id, name=f"SYNTHETIC {drone_id}",
                role=DroneRole.SCOUT if scout else DroneRole.DELIVERY,
                system_id=200 + len(h.fleet.configs), component_id=1,
                connection_endpoint="udpin://127.0.0.1:65000",
                payload_capacity_g=None if scout else 1000, enabled=True)
    session.add(row)
    await session.flush()
    config = DroneConfig(drone_id=drone_id, role=row.role, system_id=row.system_id,
                         connection_endpoint=row.connection_endpoint,
                         payload_capacity_g=row.payload_capacity_g)
    h.fleet.configs[drone_id] = config
    h.fleet.uuids[drone_id] = row.id
    h.fleet.states[drone_id] = _ready_state(config, position, battery)
    if scout:
        h.video.by_drone[drone_id] = [CameraDefinition(
            camera_id=f"{drone_id}-cam", drone_id=drone_id, label="synthetic",
            kind=CameraKind.VISIBLE, ai_overlay=True)]
    for mission in member_of or []:
        session.add(MissionDroneAssignment(mission_id=mission.id, drone_uuid=row.id,
                                           assigned_role=str(row.role)))
    await session.flush()
    return row


async def _mission(session, name="SYNTHETIC — INTEGRATION ONLY") -> Mission:
    m = Mission(name=name, state=MissionState.DRAFT)
    session.add(m)
    await session.flush()
    return m


async def _sector_task(h, session, mission, code="S1") -> MissionTask:
    poly = ShapelyPolygon([(70.0, 10.001), (70.001, 10.001), (70.001, 10.002),
                           (70.0, 10.002)])
    sector = SearchSector(mission_id=mission.id, sector_code=code,
                          boundary=from_shape(poly, srid=4326), priority=0)
    session.add(sector)
    await session.flush()
    for i, (lon, lat) in enumerate([(70.0001, 10.0011), (70.0009, 10.0011),
                                    (70.0009, 10.0019)]):
        session.add(Waypoint(sector_id=sector.id, sequence=i, relative_altitude_m=30.0,
                             position=from_shape(Point(lon, lat), srid=4326)))
    await session.flush()
    task = await h.tasks.create(session, mission.id, TaskType.SEARCH_SECTOR,
                                reason="synthetic plan", sector=sector)
    await h.tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK, reason="evaluate")
    return task


async def _decisions(session, mission_id, kind=None):
    rows = (await session.execute(select(MissionEvent).where(
        MissionEvent.mission_id == mission_id,
        MissionEvent.event_type == DECISION_EVENT))).scalars().all()
    out = [r.data["decision"] for r in rows]
    return [d for d in out if kind is None or d["kind"] == kind]


# ---------------------------------------------------------------------------
# 1 / 9  preview evaluates candidates and writes nothing
# ---------------------------------------------------------------------------
async def test_preview_evaluates_members_and_writes_nothing(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        await _add_drone(h, s, "SYN-S2", member_of=[m], position=(10.0009, 70.0))
        await _add_drone(h, s, "SYN-X9")  # connected, not a member
        task = await _sector_task(h, s, m)
    async with h.factory() as s:
        before = (await s.execute(select(func.count()).select_from(MissionEvent))).scalar()
        rec = await h.service.preview(s, m.id, task.id)
        await s.rollback()
    async with h.factory() as s:
        after = (await s.execute(select(func.count()).select_from(MissionEvent))).scalar()
        stored = await s.get(MissionTask, task.id)
    assert [c.aircraft_id for c in rec.candidates] == ["SYN-S1", "SYN-S2"]  # members only
    assert rec.selected_aircraft_id == "SYN-S2" and rec.committed is False
    assert before == after and stored.state is TaskState.ELIGIBILITY_CHECK
    assert stored.assigned_drone_uuid is None


# ---------------------------------------------------------------------------
# 2 / 7 / 8  commit through TaskService, history and decisions persist
# ---------------------------------------------------------------------------
async def test_commit_assigns_records_and_persists(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        s1 = await _add_drone(h, s, "SYN-S1", member_of=[m])
        await _add_drone(h, s, "SYN-S2", member_of=[m], battery=40.0)  # below minimum
        task = await _sector_task(h, s, m)
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m.id, task.id)
        outcome = await h.service.commit(s, m.id, rec)
    assert outcome.committed and outcome.code == "ASSIGNED"
    async with h.factory() as s:
        stored = await s.get(MissionTask, task.id)
        assert stored.state is TaskState.ASSIGNED and stored.assigned_drone_uuid == s1.id
        kinds = [d["kind"] for d in await _decisions(s, m.id)]
        assert kinds.count("AIRCRAFT_SELECTED") == 1
        assert "AIRCRAFT_ELIGIBILITY_EVALUATED" in kinds and "AIRCRAFT_REJECTED" in kinds
        rejected = (await _decisions(s, m.id, "AIRCRAFT_REJECTED"))[0]
        assert rejected["drone_id"] == "SYN-S2"
        assert "BATTERY_BELOW_TASK_MINIMUM" in rejected["evidence"]["blockers"]
        moves = (await s.execute(select(MissionEvent).where(
            MissionEvent.event_type == TASK_EVENT).order_by(MissionEvent.occurred_at)
        )).scalars().all()
        assert [(e.data["from"], e.data["to"]) for e in moves][-1] == \
            ("ELIGIBILITY_CHECK", "ASSIGNED")
        assert moves[-1].data["owner"] == str(s1.id)


async def test_ownership_history_through_reassignment(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        s1 = await _add_drone(h, s, "SYN-S1", member_of=[m])
        s2 = await _add_drone(h, s, "SYN-S2", member_of=[m], position=(10.003, 70.0))
        task = await _sector_task(h, s, m)
        assert (await h.service.commit(s, m.id, await h.service.preview(s, m.id, task.id))
                ).committed
    h.fleet.states["SYN-S1"].connection_state = ConnectionState.DISCONNECTED
    async with h.factory() as s, s.begin():
        t = await s.get(MissionTask, task.id)
        await h.tasks.transition(s, t, TaskState.REASSIGNED, reason="SYN-S1 link lost")
        out = await h.service.commit(s, m.id, await h.service.preview(s, m.id, task.id))
        assert out.committed and out.task.assigned_drone_uuid == s2.id
    async with h.factory() as s:
        moves = (await s.execute(select(MissionEvent).where(
            MissionEvent.event_type == TASK_EVENT).order_by(MissionEvent.occurred_at)
        )).scalars().all()
        owners = [(e.data["to"], e.data["previous_owner"], e.data["owner"]) for e in moves]
        assert owners[-2:] == [("REASSIGNED", str(s1.id), None),
                               ("ASSIGNED", None, str(s2.id))]


# ---------------------------------------------------------------------------
# 3  ineligible aircraft is refused at commit (evidence changed / forged)
# ---------------------------------------------------------------------------
async def test_commit_refuses_an_aircraft_that_became_ineligible(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        task = await _sector_task(h, s, m)
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m.id, task.id)
        h.fleet.states["SYN-S1"].battery.clear()  # evidence disappears before commit
        out = await h.service.commit(s, m.id, rec)
    assert not out.committed and out.code == "ELIGIBILITY_CHANGED"
    async with h.factory() as s:
        assert (await s.get(MissionTask, task.id)).state is TaskState.ELIGIBILITY_CHECK
        d = (await _decisions(s, m.id, "AIRCRAFT_REJECTED"))[-1]
        assert d["outcome"] == "REJECTED" and "BATTERY_UNKNOWN" in d["evidence"]["blockers"]
        assert not await _decisions(s, m.id, "AIRCRAFT_SELECTED")  # no success record


async def test_commit_refuses_a_stale_recommendation(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        task = await _sector_task(h, s, m)
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m.id, task.id)
        old = type(rec)(**{**{f: getattr(rec, f) for f in rec.__dataclass_fields__},
                           "evaluated_at": rec.evaluated_at - timedelta(seconds=60)})
        out = await h.service.commit(s, m.id, old)
    assert out.code == "EVALUATION_STALE"


# ---------------------------------------------------------------------------
# 4  cross-mission assignment is refused
# ---------------------------------------------------------------------------
async def test_cross_mission_assignment_is_refused(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m1, m2 = await _mission(s, "SYNTHETIC A"), await _mission(s, "SYNTHETIC B")
        await _add_drone(h, s, "SYN-S1", member_of=[m2])  # member of the *other* mission
        task = await _sector_task(h, s, m1)
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m1.id, task.id)
        assert rec.selected_aircraft_id is None
        assert "MEMBER_OF_OTHER_MISSION" not in rec.as_dict()["blocker_summary"]  # not a candidate
        out = await h.service.commit(s, m2.id, rec)
    assert out.code == "ASSIGNMENT_CROSS_MISSION"
    async with h.factory() as s:
        assert (await s.get(MissionTask, task.id)).assigned_drone_uuid is None


# ---------------------------------------------------------------------------
# 5  incompatible simultaneous assignment (engine + database backstop)
# ---------------------------------------------------------------------------
async def test_second_task_for_a_busy_aircraft_is_refused(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        s1 = await _add_drone(h, s, "SYN-S1", member_of=[m])
        a = await _sector_task(h, s, m, "S1")
        b = await _sector_task(h, s, m, "S2")
        assert (await h.service.commit(s, m.id, await h.service.preview(s, m.id, a.id))
                ).committed
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m.id, b.id)
        assert rec.selected_aircraft_id is None
        assert "AIRCRAFT_COMMITTED" in rec.as_dict()["blocker_summary"]
    # A path that skips the engine entirely still cannot double-book the aircraft.
    async with h.factory() as s:
        t = await s.get(MissionTask, b.id)
        with pytest.raises(IntegrityError):
            await h.tasks.transition(s, t, TaskState.ASSIGNED, reason="bypass",
                                     drone_uuid=s1.id)
            await s.flush()
        await s.rollback()


# ---------------------------------------------------------------------------
# 6  concurrent commits: exactly one wins
# ---------------------------------------------------------------------------
async def test_concurrent_commits_for_one_aircraft_only_one_succeeds(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        a = await _sector_task(h, s, m, "S1")
        b = await _sector_task(h, s, m, "S2")
    async with h.factory() as s:
        rec_a = await h.service.preview(s, m.id, a.id)
        rec_b = await h.service.preview(s, m.id, b.id)
    assert rec_a.selected_aircraft_id == rec_b.selected_aircraft_id == "SYN-S1"

    async def attempt(rec):
        async with h.factory() as s, s.begin():
            return await h.service.commit(s, m.id, rec)

    results = await asyncio.gather(attempt(rec_a), attempt(rec_b))
    assert sorted(r.committed for r in results) == [False, True]
    loser = next(r for r in results if not r.committed)
    assert loser.code in {"ELIGIBILITY_CHANGED", "ASSIGNMENT_CONFLICT"}
    async with h.factory() as s:
        held = (await s.execute(select(func.count()).select_from(MissionTask).where(
            MissionTask.state == TaskState.ASSIGNED))).scalar()
        assert held == 1


async def test_concurrent_commits_for_one_task_only_one_succeeds(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        await _add_drone(h, s, "SYN-S2", member_of=[m], position=(10.0009, 70.0))
        task = await _sector_task(h, s, m)
    async with h.factory() as s:
        rec = await h.service.preview(s, m.id, task.id)
    forged = type(rec)(**{**{f: getattr(rec, f) for f in rec.__dataclass_fields__},
                          "selected_aircraft_id": "SYN-S1",
                          "selected_drone_uuid": h.fleet.uuids["SYN-S1"]})

    async def attempt(r):
        async with h.factory() as s, s.begin():
            return await h.service.commit(s, m.id, r)

    results = await asyncio.gather(attempt(rec), attempt(forged))
    assert sorted(r.committed for r in results) == [False, True]
    assert next(r for r in results if not r.committed).code == "TASK_NOT_ASSIGNABLE"


# ---------------------------------------------------------------------------
# completed tasks and D1 lifecycle
# ---------------------------------------------------------------------------
async def test_completed_task_cannot_be_reassigned(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _add_drone(h, s, "SYN-S1", member_of=[m])
        task = await _sector_task(h, s, m)
        assert (await h.service.commit(s, m.id, await h.service.preview(s, m.id, task.id))
                ).committed
        t = await s.get(MissionTask, task.id)
        await h.tasks.transition(s, t, TaskState.IN_PROGRESS, reason="flying (synthetic)")
        await h.tasks.transition(s, t, TaskState.COMPLETED, reason="covered (synthetic)")
    async with h.factory() as s, s.begin():
        rec = await h.service.preview(s, m.id, task.id)
        assert rec.selected_aircraft_id is None
        assert "TASK_CLOSED" in rec.as_dict()["blocker_summary"]


async def test_d1_lifecycle_still_works_in_the_database(harness) -> None:
    h = harness
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        task = await _sector_task(h, s, m)
        await h.tasks.transition(s, task, TaskState.BLOCKED, reason="no aircraft yet")
        await h.tasks.transition(s, task, TaskState.PENDING, reason="retry")
    async with h.factory() as s:
        t = await s.get(MissionTask, task.id)
        assert t.state is TaskState.PENDING and t.attempt == 1
        kinds = [d["kind"] for d in await _decisions(s, m.id)]
        assert kinds[:2] == ["TASK_CREATED", "TASK_PRIORITISED"]
        assert {"TASK_BLOCKED", "TASK_RETRIED"} <= set(kinds)


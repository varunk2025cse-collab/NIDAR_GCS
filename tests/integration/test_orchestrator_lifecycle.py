"""Stage D phase D3 against a real PostgreSQL + PostGIS database.

Runs only with TEST_DATABASE_URL pointing at a throwaway database (the
fixture refuses nidar_gcs_test, the bench and production databases). Every
aircraft is synthetic (SYN-*), its telemetry is set in memory on a real
DroneState, and nothing opens a socket or a serial port. No survivor or
detection record is created: survivor work is tested only from the side of
"no valid record exists".
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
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
from app.core.enums import (
    ConnectionState,
    GeofenceStatus,
    MissionState,
    SectorState,
    TaskState,
    TaskType,
)
from app.core.exceptions import (
    DroneNotReadyError,
    GCSError,
    HandoverRefusedError,
    InvalidStateTransitionError,
    ValidationError,
)
from app.core.freshness import FreshnessPolicy
from app.drone.state import DroneState
from app.drone.types import Battery, HealthReport, Position
from app.models.drone import Drone
from app.models.event import MissionEvent
from app.models.mission import Mission, MissionDroneAssignment
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchAssignment, SearchSector, Waypoint
from app.realtime.event_bus import Event, EventBus, EventType
from app.services.assignment import AssignmentService
from app.services.decision_log import DECISION_EVENT, Provenance
from app.services.eligibility import EligibilityPolicy
from app.services.eligibility_facts import EligibilityFactsReader
from app.services.event_service import EventService
from app.services.orchestrator import ALLOCATION_PREFIX, WAIT_CODE, MissionOrchestrator
from app.services.reassignment_store import DbReassignmentStore
from app.services.search_manager import SearchSectorManager
from app.services.sector_reassignment import Proposal, ProposalState
from app.services.survivor_evidence import detection_confirmed
from app.services.task_service import TASK_EVENT, TaskService
from app.services.video_service import CameraDefinition, CameraKind

pytestmark = pytest.mark.integration

BASE = (10.0, 70.0)
NAME = "SYNTHETIC — INTEGRATION ONLY"


# ---------------------------------------------------------------------------
# synthetic fleet (in memory) -- no links
# ---------------------------------------------------------------------------
class _Links:
    def __init__(self, fleet: _Fleet) -> None:
        self._fleet = fleet

    def has(self, drone_id: str) -> bool:
        return drone_id in self._fleet.states


class _Fleet:
    def __init__(self) -> None:
        self.policy = FreshnessPolicy(TelemetryFreshnessConfig())
        self.configs: dict[str, DroneConfig] = {}
        self.uuids: dict[str, uuid.UUID] = {}
        self.states: dict[str, DroneState] = {}
        self.pointers: dict[str, str | None] = {}
        self.connection_manager = _Links(self)

    def drone_config(self, drone_id):
        return self.configs.get(drone_id)

    def drone_uuid(self, drone_id):
        return self.uuids.get(drone_id)

    def require_drone_uuid(self, drone_id):
        return self.uuids[drone_id]

    def drone_id_for_uuid(self, value):
        return next((d for d, u in self.uuids.items() if u == value), None)

    def state(self, drone_id):
        return self.states[drone_id]

    def scouts(self):
        return [s for s in self.states.values() if s.role is DroneRole.SCOUT]

    def assign_sector(self, drone_id, sector_id, code):
        self.pointers[drone_id] = sector_id

    def assign_delivery(self, drone_id, task_id):  # Stage F: runtime pointer only
        self.deliveries = {**getattr(self, "deliveries", {}), drone_id: task_id}

    def release_mission(self, mission_id):
        pass


class _Video:
    def __init__(self) -> None:
        self.by_drone: dict[str, list[CameraDefinition]] = {}

    def cameras(self, drone_id=None):
        return list(self.by_drone.get(drone_id, []))


class _Safety:
    def active_alerts(self):
        return []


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


def _build(engine, *, retry_cooldown_s: float = 0.0, journal=None, availability=None,
           lock_timeout_ms: int = 3000):
    fleet, video = _Fleet(), _Video()
    bus = EventBus()
    events = EventService(bus)
    tasks = TaskService(events, provenance=Provenance.TEST)
    facts = EligibilityFactsReader(fleet, video, _Safety())
    policy = EligibilityPolicy.from_settings(SimpleNamespace(safety=SafetyThresholds()),
                                             EnergyModelConfig())
    assignment = AssignmentService(tasks, facts, events, lambda: policy,
                                   provenance=Provenance.TEST)
    search = SearchSectorManager(fleet, None, None, events, bus, None)  # type: ignore[arg-type]
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def scope():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    orch = MissionOrchestrator(tasks, assignment, search, fleet, events, bus,
                               session_factory=scope, retry_cooldown_s=retry_cooldown_s,
                               provenance=Provenance.TEST, journal=journal,
                               availability=availability, lock_timeout_ms=lock_timeout_ms)
    store = DbReassignmentStore(fleet, session_factory=scope)
    store.bind_orchestrator(orch)
    return SimpleNamespace(fleet=fleet, video=video, events=events, tasks=tasks, bus=bus,
                           assignment=assignment, search=search, factory=factory, orch=orch,
                           engine=engine, scope=scope, store=store, journal=journal)


@pytest.fixture
def h(engine):
    return _build(engine)


async def _drone(h, session, drone_id, *, scout=True, member_of=(), position=BASE,
                 battery=90.0, camera=True) -> Drone:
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
    if scout and camera:
        h.video.by_drone[drone_id] = [CameraDefinition(
            camera_id=f"{drone_id}-cam", drone_id=drone_id, label="synthetic",
            kind=CameraKind.VISIBLE, ai_overlay=True)]
    for mission in member_of:
        session.add(MissionDroneAssignment(mission_id=mission.id, drone_uuid=row.id,
                                           assigned_role=str(row.role)))
    await session.flush()
    return row


async def _mission(session, state=MissionState.PRECHECK, name=NAME) -> Mission:
    m = Mission(name=name, state=state)
    session.add(m)
    await session.flush()
    return m


async def _sector(session, mission, code, *, offset=0.0, routed=True) -> SearchSector:
    lat = 10.001 + offset
    poly = ShapelyPolygon([(70.0, lat), (70.001, lat), (70.001, lat + 0.001), (70.0, lat + 0.001)])
    sector = SearchSector(mission_id=mission.id, sector_code=code,
                          boundary=from_shape(poly, srid=4326), priority=0)
    session.add(sector)
    await session.flush()
    if routed:
        for i, (lon, la) in enumerate([(70.0001, lat + 0.0001), (70.0009, lat + 0.0001),
                                       (70.0009, lat + 0.0009)]):
            session.add(Waypoint(sector_id=sector.id, sequence=i, relative_altitude_m=30.0,
                                 position=from_shape(Point(lon, la), srid=4326)))
        await session.flush()
    return sector


async def _prepare(h, mission_id):
    async with h.factory() as s, s.begin():
        mission = await s.get(Mission, mission_id)
        return await h.orch.prepare_execution(s, mission)


async def _set_mission_state(h, mission_id, state):
    # Test setup only: stands in for MissionManager.start's own transitions.
    async with h.factory() as s, s.begin():
        (await s.get(Mission, mission_id)).state = state


async def _tasks(h, mission_id):
    async with h.factory() as s:
        return list((await s.execute(select(MissionTask).where(
            MissionTask.mission_id == mission_id).order_by(MissionTask.created_at)))
            .scalars().all())


async def _sectors(h, mission_id):
    async with h.factory() as s:
        rows = (await s.execute(select(SearchSector).where(
            SearchSector.mission_id == mission_id))).scalars().all()
        return {r.sector_code: r for r in rows}


async def _decisions(h, mission_id, kind=None):
    async with h.factory() as s:
        rows = (await s.execute(select(MissionEvent).where(
            MissionEvent.mission_id == mission_id,
            MissionEvent.event_type == DECISION_EVENT))).scalars().all()
    out = [r.data["decision"] for r in rows]
    return [d for d in out if kind is None or d["kind"] == kind]


async def _event_count(h, mission_id=None):
    async with h.factory() as s:
        stmt = select(func.count()).select_from(MissionEvent)
        if mission_id is not None:
            stmt = stmt.where(MissionEvent.mission_id == mission_id)
        return (await s.execute(stmt)).scalar()


async def _sector_step(h, sector_id, fn):
    async with h.factory() as s, s.begin():
        sector = await s.get(SearchSector, sector_id)
        await fn(s, sector)


async def _two_scout_mission(h):
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _drone(h, s, "SYN-S2", member_of=[m], position=(10.0021, 70.0))
        s1 = await _sector(s, m, "S1")
        s2 = await _sector(s, m, "S2", offset=0.001)
        return m.id, s1.id, s2.id


# ---------------------------------------------------------------------------
# 1  execution creates search tasks for the planned sectors
# ---------------------------------------------------------------------------
async def test_execution_creates_and_assigns_a_task_per_planned_sector(h) -> None:
    mid, s1, s2 = await _two_scout_mission(h)
    summary = await _prepare(h, mid)
    tasks = await _tasks(h, mid)
    sectors = await _sectors(h, mid)
    assert summary.created == 2 and len(summary.assigned) == 2
    assert {t.sector_id for t in tasks} == {s1, s2}
    assert all(t.task_type is TaskType.SEARCH_SECTOR and t.state is TaskState.ASSIGNED
               for t in tasks)
    owners = {t.sector_id: t.assigned_drone_uuid for t in tasks}
    assert len(set(owners.values())) == 2, "one task per aircraft"
    for sector in sectors.values():
        assert sector.state is SectorState.ASSIGNED
        assert sector.assigned_drone_uuid == owners[sector.id], "task and sector agree"
    kinds = [d["kind"] for d in await _decisions(h, mid)]
    assert kinds.count("TASK_CREATED") == 2 and kinds.count("AIRCRAFT_SELECTED") == 2
    assert kinds.count("MISSION_SCHEDULED") == 1
    assert h.fleet.pointers == {h.fleet.drone_id_for_uuid(o): str(sid)
                                for sid, o in owners.items()}


async def test_planned_owner_is_kept_by_hysteresis(h) -> None:
    mid, s1, s2 = await _two_scout_mission(h)
    async with h.factory() as s, s.begin():
        await h.search.assign(s, await s.get(SearchSector, s1), "SYN-S1")
        await h.search.assign(s, await s.get(SearchSector, s2), "SYN-S2")
    await _prepare(h, mid)
    sectors = await _sectors(h, mid)
    assert sectors["S1"].assigned_drone_uuid == h.fleet.uuids["SYN-S1"]
    assert sectors["S2"].assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    async with h.factory() as s:
        history = (await s.execute(select(func.count()).select_from(SearchAssignment)))
        assert history.scalar() == 2, "a kept plan owner is not re-assigned"


# ---------------------------------------------------------------------------
# 2  repeated orchestration does not duplicate tasks
# ---------------------------------------------------------------------------
async def test_repeated_orchestration_creates_no_duplicates(h) -> None:
    mid, *_ = await _two_scout_mission(h)
    await _prepare(h, mid)
    again = await _prepare(h, mid)  # a second authorised start of the same mission
    assert again.created == 0 and again.existing == 2 and again.assigned == []
    assert len(await _tasks(h, mid)) == 2
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await h.orch.reconcile(mid)
    before = await _event_count(h, mid)
    for _ in range(3):
        summary = await h.orch.reconcile(mid)
        assert summary is not None and not summary.changed
    assert await _event_count(h, mid) == before, "idle passes write nothing"


async def test_open_sector_index_refuses_a_second_open_task(h) -> None:
    mid, s1, _ = await _two_scout_mission(h)
    await _prepare(h, mid)
    with pytest.raises(IntegrityError):
        async with h.factory() as s, s.begin():
            await h.tasks.create(s, mid, TaskType.SEARCH_SECTOR, reason="bypass",
                                 sector=await s.get(SearchSector, s1))


# ---------------------------------------------------------------------------
# 3  no tasks across missions
# ---------------------------------------------------------------------------
async def test_no_tasks_or_aircraft_cross_missions(h) -> None:
    async with h.factory() as s, s.begin():
        m1 = await _mission(s)
        m2 = await _mission(s, state=MissionState.DRAFT, name=NAME + " 2")
        await _drone(h, s, "SYN-S1", member_of=[m1])
        await _drone(h, s, "SYN-S9", member_of=[m2])
        a = await _sector(s, m1, "A1")
        b = await _sector(s, m2, "B1", offset=0.002)
        m1_id, m2_id, b_id = m1.id, m2.id, b.id
    await _prepare(h, m1_id)
    t1 = await _tasks(h, m1_id)
    assert len(t1) == 1 and t1[0].sector_id == a.id
    assert t1[0].assigned_drone_uuid == h.fleet.uuids["SYN-S1"]
    assert await _tasks(h, m2_id) == []
    assert (await _sectors(h, m2_id))["B1"].state is SectorState.UNASSIGNED
    with pytest.raises(ValidationError):
        async with h.factory() as s, s.begin():
            await h.tasks.create(s, m1_id, TaskType.SEARCH_SECTOR, reason="cross",
                                 sector=await s.get(SearchSector, b_id))


# ---------------------------------------------------------------------------
# 4  task transitions follow sector evidence
# ---------------------------------------------------------------------------
async def test_task_follows_sector_from_start_to_completion(h) -> None:
    mid, s1, _ = await _two_scout_mission(h)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    owner = next(t for t in await _tasks(h, mid) if t.sector_id == s1).assigned_drone_uuid
    owner_id = h.fleet.drone_id_for_uuid(owner)

    await _sector_step(h, s1, lambda s, sec: h.search.mark_started(s, sec, owner_id))
    await h.orch.reconcile(mid)
    task = next(t for t in await _tasks(h, mid) if t.sector_id == s1)
    assert task.state is TaskState.IN_PROGRESS and task.assigned_drone_uuid == owner

    await _sector_step(h, s1, lambda s, sec: h.search._transition(s, sec, SectorState.COMPLETED))
    await h.orch.reconcile(mid)
    task = next(t for t in await _tasks(h, mid) if t.sector_id == s1)
    assert task.state is TaskState.COMPLETED and task.assigned_drone_uuid == owner
    kinds = [d["kind"] for d in await _decisions(h, mid)]
    assert kinds.count("TASK_STARTED") == 1 and kinds.count("TASK_COMPLETED") == 1


async def test_released_sector_is_reassigned_to_a_free_member(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _drone(h, s, "SYN-S2", member_of=[m], position=(10.0021, 70.0))
        s1 = await _sector(s, m, "S1")
        mid, s1_id = m.id, s1.id
    await _prepare(h, mid)  # one sector, two scouts: SYN-S1 (closer) gets it
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    h.fleet.states["SYN-S1"].battery.set(Battery(remaining_percent=5.0, voltage_v=None,
                                                 current_a=None))
    await _sector_step(h, s1_id, lambda s, sec: h.search.release(s, sec, "scout dropped out"))
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.ASSIGNED
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    sector = (await _sectors(h, mid))["S1"]
    assert sector.state is SectorState.ASSIGNED
    assert sector.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    async with h.factory() as s:
        states = [e.data["to"] for e in (await s.execute(select(MissionEvent).where(
            MissionEvent.event_type == TASK_EVENT).order_by(MissionEvent.occurred_at)))
            .scalars().all()]
    assert states[-3:] == ["REASSIGNED", "ELIGIBILITY_CHECK", "ASSIGNED"]


# ---------------------------------------------------------------------------
# 5  invalid transitions are rejected; contradictions flagged once
# ---------------------------------------------------------------------------
async def test_invalid_transitions_are_rejected_and_contradictions_flagged_once(h) -> None:
    mid, s1, _ = await _two_scout_mission(h)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    with pytest.raises(InvalidStateTransitionError):
        async with h.factory() as s, s.begin():
            task = (await s.execute(select(MissionTask).where(
                MissionTask.sector_id == s1))).scalars().one()
            await h.tasks.transition(s, task, TaskState.COMPLETED, reason="skip ahead")
    with pytest.raises(InvalidStateTransitionError):
        await _sector_step(h, s1, lambda s, sec: h.search._transition(
            s, sec, SectorState.COMPLETED))

    # Evidence a task cannot truthfully follow: a PENDING task over a sector
    # that another aircraft is already flying.
    async with h.factory() as s, s.begin():
        m = await s.get(Mission, mid)
        extra = await _sector(s, m, "S3", offset=0.004)
        extra_id = extra.id
    async with h.factory() as s, s.begin():
        await _drone(h, s, "SYN-S3", member_of=[await s.get(Mission, mid)])
        sector = await s.get(SearchSector, extra_id)
        await h.search.assign(s, sector, "SYN-S3")
        await h.search.mark_started(s, sector, "SYN-S3")
        await h.tasks.create(s, mid, TaskType.SEARCH_SECTOR, reason="synthetic", sector=sector)
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    flagged = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
               if d["evidence"].get("code") == "TASK_SECTOR_INCONSISTENT"]
    assert len(flagged) == 1, "flagged once, not on every pass"
    task = next(t for t in await _tasks(h, mid) if t.sector_id == extra_id)
    assert task.state is TaskState.PENDING, "no transition was invented"


# ---------------------------------------------------------------------------
# 6  failed transactions leave no inconsistent records
# ---------------------------------------------------------------------------
async def test_failed_step_rolls_back_task_and_sector_together(h, monkeypatch) -> None:
    mid, s1, s2 = await _two_scout_mission(h)
    real_assign = h.search.assign

    async def flaky(session, sector, drone_id, principal=None, **kwargs):
        if sector.sector_code == "S1":
            raise DroneNotReadyError("synthetic failure while recording the sector")
        return await real_assign(session, sector, drone_id, principal, **kwargs)

    monkeypatch.setattr(h.search, "assign", flaky)
    summary = await _prepare(h, mid)
    tasks = {t.sector_id: t for t in await _tasks(h, mid)}
    sectors = await _sectors(h, mid)
    assert tasks[s1].state is TaskState.PENDING and tasks[s1].assigned_drone_uuid is None
    assert sectors["S1"].state is SectorState.UNASSIGNED
    assert sectors["S1"].assigned_drone_uuid is None
    assert tasks[s2].state is TaskState.ASSIGNED and sectors["S2"].state is SectorState.ASSIGNED
    assert any("assigning S1" in f for f in summary.step_failures)
    selected = [d for d in await _decisions(h, mid, "AIRCRAFT_SELECTED")
                if d["sector_code"] == "S1" or d["task_id"] == str(tasks[s1].id)]
    assert selected == [], "no success is recorded for a rolled-back step"
    failed = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
              if d["outcome"] == "FAILED" and "rolled back" in d["reason"]]
    assert len(failed) == 1, "the failure is recorded; the task waits for the next pass"
    assert failed[0]["task_id"] == str(tasks[s1].id), "the record names the task"


async def test_a_start_that_fails_later_rolls_every_task_back(h) -> None:
    mid, *_ = await _two_scout_mission(h)
    before = await _event_count(h)
    async with h.factory() as s:
        await h.orch.prepare_execution(s, await s.get(Mission, mid))
        await s.rollback()  # e.g. start raised after orchestration
    assert await _tasks(h, mid) == []
    assert await _event_count(h) == before
    assert all(x.state is SectorState.UNASSIGNED for x in (await _sectors(h, mid)).values())


# ---------------------------------------------------------------------------
# 7  only mission-assigned aircraft are considered
# ---------------------------------------------------------------------------
async def test_only_mission_members_receive_work(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m], position=(10.003, 70.0))
        await _drone(h, s, "SYN-X9", position=(10.0011, 70.0001))  # closer, not a member
        sector = await _sector(s, m, "S1")
        mid, sid = m.id, sector.id
    await _prepare(h, mid)
    task = (await _tasks(h, mid))[0]
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S1"]
    evaluated = {d["drone_id"] for d in await _decisions(h, mid)
                 if d["kind"] in ("AIRCRAFT_ELIGIBILITY_EVALUATED", "AIRCRAFT_REJECTED")}
    assert "SYN-X9" not in evaluated
    with pytest.raises(DroneNotReadyError):
        async with h.factory() as s, s.begin():
            sector = await s.get(SearchSector, sid)
            await h.search.release(s, sector, "test")
            await h.search.assign(s, sector, "SYN-X9")


async def test_planner_auto_assign_uses_only_members(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s, state=MissionState.DRAFT)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _drone(h, s, "SYN-X9")
        await _sector(s, m, "S1")
        await _sector(s, m, "S2", offset=0.001)
        assignments, _ = await h.search.auto_assign(s, m)
    assert {drone for _, drone in assignments} == {"SYN-S1"}


# ---------------------------------------------------------------------------
# 8  ineligible aircraft cannot receive tasks; bounded retry
# ---------------------------------------------------------------------------
async def test_temporarily_ineligible_scout_keeps_work_waiting_not_blocked(h) -> None:
    """D-1/finding 7: low battery is temporary; the delivery aircraft is not a
    search candidate at all. The work waits PENDING and is never failed."""
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m], battery=5.0)
        await _drone(h, s, "SYN-D1", scout=False, member_of=[m])
        await _sector(s, m, "S1")
        mid = m.id
    summary = await _prepare(h, mid)
    task = (await _tasks(h, mid))[0]
    sector = (await _sectors(h, mid))["S1"]
    assert summary.waiting == ["S1"] and summary.blocked == []
    assert task.state is TaskState.PENDING and task.assigned_drone_uuid is None
    assert sector.state is SectorState.UNASSIGNED and sector.assigned_drone_uuid is None
    rejected = {d["drone_id"] for d in await _decisions(h, mid, "AIRCRAFT_REJECTED")}
    assert rejected == {"SYN-S1", "SYN-D1"}
    wait = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
            if d["evidence"].get("code") == WAIT_CODE]
    assert len(wait) == 1
    assert wait[0]["evidence"]["capable"] == ["SYN-S1"]
    assert wait[0]["evidence"]["not_capable"] == ["SYN-D1"]
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    for _ in range(h.tasks.max_retries + 2):
        await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.PENDING and task.attempt == 0
    assert await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED") == []
    assert len(await _decisions(h, mid, "AIRCRAFT_REJECTED")) == 2, "explained once"


async def test_no_capable_aircraft_blocks_and_records_why(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-D1", scout=False, member_of=[m])
        await _sector(s, m, "S1")
        mid = m.id
    summary = await _prepare(h, mid)
    task = (await _tasks(h, mid))[0]
    sector = (await _sectors(h, mid))["S1"]
    assert summary.blocked == ["S1"] and task.state is TaskState.BLOCKED
    assert task.blocked_reason.startswith(ALLOCATION_PREFIX)
    assert sector.state is SectorState.BLOCKED and sector.assigned_drone_uuid is None
    assert {d["drone_id"] for d in await _decisions(h, mid, "AIRCRAFT_REJECTED")} == {"SYN-D1"}


async def test_blocked_work_is_retried_and_then_failed_for_recovery(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-D1", scout=False, member_of=[m])  # can never search
        await _sector(s, m, "S1")
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    for _ in range(h.tasks.max_retries):
        await h.orch.reconcile(mid)  # cooldown 0: retry, re-check, block again
    task = (await _tasks(h, mid))[0]
    assert task.attempt == h.tasks.max_retries and task.state is TaskState.BLOCKED
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    sector = (await _sectors(h, mid))["S1"]
    assert task.state is TaskState.FAILED and sector.state is SectorState.BLOCKED
    assert len(await _decisions(h, mid, "TASK_RETRIED")) == h.tasks.max_retries
    assert len(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")) == 1
    await h.orch.reconcile(mid)
    assert len(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")) == 1


async def test_waiting_work_is_assigned_once_the_aircraft_is_eligible(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m], battery=5.0)
        await _sector(s, m, "S1")
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    h.fleet.states["SYN-S1"].battery.set(Battery(remaining_percent=90.0, voltage_v=None,
                                                 current_a=None))
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.ASSIGNED and task.attempt == 0, "a wait is not a retry"
    assert (await _sectors(h, mid))["S1"].state is SectorState.ASSIGNED


async def test_a_busy_fleet_queues_work_quietly(h) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _sector(s, m, "S1")
        await _sector(s, m, "S2", offset=0.001)
        mid = m.id
    summary = await _prepare(h, mid)
    assert len(summary.assigned) == 1 and summary.waiting == ["S2"]
    queued = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
              if d["evidence"].get("code") == WAIT_CODE]
    assert len(queued) == 1, "the wait is explained once, at start"
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    before = await _event_count(h, mid)
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    assert await _event_count(h, mid) == before, "a queued task is not re-logged every pass"
    states = sorted(str(t.state) for t in await _tasks(h, mid))
    assert states == ["ASSIGNED", "PENDING"]


# ---------------------------------------------------------------------------
# 9  autonomous reassignment preserves ownership history
# ---------------------------------------------------------------------------
def _proposal(mission_id, sector_ids, failed, replacement) -> Proposal:
    plan = [{"index": i, "latitude": 10.0011, "longitude": 70.0001 + 0.0001 * i,
             "relative_altitude_m": 30.0} for i in range(3)]
    return Proposal(
        id=uuid.uuid4().hex[:12], mission_id=str(mission_id), failed_drone_id=failed,
        trigger="synthetic link loss", state=ProposalState.AWAITING_HANDOVER,
        created_at=datetime.now(UTC), replacement_drone_id=replacement, plan=plan,
        segments=[{"sector_id": str(sid), "start": 0, "end": 3, "offset": 1, "total": 3}
                  for sid in sector_ids])


async def _history(h, sector_id):
    async with h.factory() as s:
        return list((await s.execute(select(SearchAssignment).where(
            SearchAssignment.sector_id == sector_id)
            .order_by(SearchAssignment.assigned_at))).scalars().all())


async def _one_flying_sector(h, *, s2_battery=90.0):
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _drone(h, s, "SYN-S2", member_of=[m], position=(10.0021, 70.0),
                     battery=s2_battery)
        s1 = await _sector(s, m, "S1")
        mid, sid = m.id, s1.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await _sector_step(h, sid, lambda s, sec: h.search.mark_started(s, sec, "SYN-S1"))
    await h.orch.reconcile(mid)
    return mid, sid


async def test_verified_handover_moves_the_task_through_d2_and_keeps_history(h) -> None:
    """The real DbReassignmentStore.handover, through record_handover (D-2)."""
    mid, sid = await _one_flying_sector(h)
    await h.store.handover(_proposal(mid, [sid], "SYN-S1", "SYN-S2"))
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.IN_PROGRESS
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    rows = await _history(h, sid)
    assert [r.drone_uuid for r in rows] == [h.fleet.uuids["SYN-S1"], h.fleet.uuids["SYN-S2"]]
    assert rows[0].released_at is not None and rows[1].released_at is None
    assert rows[1].uploaded_item_count == 3
    async with h.factory() as s:
        changes = [e.data for e in (await s.execute(select(MissionEvent).where(
            MissionEvent.event_type == TASK_EVENT).order_by(MissionEvent.occurred_at)))
            .scalars().all()]
        sector = await s.get(SearchSector, sid)
    assert [c["to"] for c in changes][-4:] == ["REASSIGNED", "ELIGIBILITY_CHECK", "ASSIGNED",
                                               "IN_PROGRESS"]
    reassigned = next(c for c in changes if c["to"] == "REASSIGNED")
    assert reassigned["previous_owner"] == str(h.fleet.uuids["SYN-S1"])
    assert sector.attributes["reassignments"][-1]["to"] == "SYN-S2"
    assert await _decisions(h, mid, "SECTOR_REASSIGNED")
    assert {d["drone_id"] for d in await _decisions(h, mid, "AIRCRAFT_SELECTED")} >= {"SYN-S2"}
    before = await _event_count(h, mid)
    await h.orch.reconcile(mid)
    assert await _event_count(h, mid) == before, "task and sector agree: nothing to fix"


@pytest.mark.parametrize("why", ["busy", "low_battery", "stale_telemetry"])
async def test_handover_refused_by_d2_moves_nothing_and_requires_recovery(h, why) -> None:
    if why == "busy":
        mid, s1, s2 = await _two_scout_mission(h)
        await _prepare(h, mid)
        await _set_mission_state(h, mid, MissionState.SEARCHING)
        tasks = {t.sector_id: t for t in await _tasks(h, mid)}
        owner = h.fleet.drone_id_for_uuid(tasks[s1].assigned_drone_uuid)
        replacement = h.fleet.drone_id_for_uuid(tasks[s2].assigned_drone_uuid)
        await _sector_step(h, s1, lambda s, sec: h.search.mark_started(s, sec, owner))
        await h.orch.reconcile(mid)
        sid = s1
    else:
        mid, sid = await _one_flying_sector(h, s2_battery=5.0 if why == "low_battery" else 90)
        owner, replacement = "SYN-S1", "SYN-S2"
        if why == "stale_telemetry":
            for value in (h.fleet.states["SYN-S2"].battery, h.fleet.states["SYN-S2"].position):
                value.monotonic_at -= 3600.0  # last sample an hour old
    with pytest.raises(HandoverRefusedError):
        await h.store.handover(_proposal(mid, [sid], owner, replacement))
    task = next(t for t in await _tasks(h, mid) if t.sector_id == sid)
    assert task.state is TaskState.IN_PROGRESS, "nothing moved"
    assert task.assigned_drone_uuid == h.fleet.uuids[owner]
    rows = await _history(h, sid)
    assert [r.drone_uuid for r in rows if r.released_at is None] == [h.fleet.uuids[owner]]
    assert (await _sectors(h, mid))["S1"].assigned_drone_uuid == h.fleet.uuids[owner]
    flagged = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
               if d["evidence"]["code"].startswith("HANDOVER_REFUSED")]
    assert len(flagged) == 1
    refusals = [d for d in await _decisions(h, mid, "AIRCRAFT_REJECTED")
                if d["evidence"].get("source", "").startswith("handover")]
    assert len(refusals) == 1 and refusals[0]["drone_id"] == replacement


async def test_owner_changed_outside_the_task_service_is_flagged_never_adopted(h) -> None:
    """A raw ownership write (what the pre-remediation handover did) is a
    contradiction: reported once, the task is not moved to the new owner."""
    mid, sid = await _one_flying_sector(h)
    async with h.factory() as s, s.begin():  # deliberate bypass, for the test only
        (await s.get(SearchSector, sid)).assigned_drone_uuid = h.fleet.uuids["SYN-S2"]
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.IN_PROGRESS
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S1"]
    flagged = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
               if d["evidence"]["code"] == "TASK_SECTOR_INCONSISTENT"]
    assert len(flagged) == 1 and "outside the task service" in flagged[0]["reason"]
    assert await _decisions(h, mid, "SECTOR_REASSIGNED") == []


# ---------------------------------------------------------------------------
# 10 stale and duplicate events
# ---------------------------------------------------------------------------
async def test_stale_and_duplicate_events_change_nothing(h) -> None:
    mid, s1, _ = await _two_scout_mission(h)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await h.orch.reconcile(mid)
    before = await _event_count(h)
    stale = Event(type=EventType.SEARCH_SECTOR_UPDATED, mission_id=str(mid),
                  payload={"sector_id": str(s1), "state": "COMPLETED"})  # not true in the DB
    for _ in range(5):
        await h.orch._on_hint(stale)
    for mission_id in list(h.orch._dirty):
        await h.orch.reconcile(mission_id)
    assert await _event_count(h) == before
    task = next(t for t in await _tasks(h, mid) if t.sector_id == s1)
    assert task.state is TaskState.ASSIGNED, "a hint is never evidence"
    assert await h.orch.reconcile(uuid.uuid4()) is None, "unknown mission: nothing written"
    assert await _event_count(h) == before


# ---------------------------------------------------------------------------
# 11 concurrency: no double assignment of an aircraft or a task
# ---------------------------------------------------------------------------
async def test_concurrent_starts_of_one_mission_do_not_duplicate(engine) -> None:
    h = _build(engine)
    mid, *_ = await _two_scout_mission(h)
    other = MissionOrchestrator(h.tasks, h.assignment, h.search, h.fleet, h.events, h.bus,
                                provenance=Provenance.TEST)  # a second process

    async def start(orch):
        async with h.factory() as s, s.begin():
            return await orch.prepare_execution(s, await s.get(Mission, mid))

    first, second = await asyncio.gather(start(h.orch), start(other))
    assert first.created + second.created == 2
    tasks = await _tasks(h, mid)
    assert len(tasks) == 2
    assert len({t.assigned_drone_uuid for t in tasks}) == 2


async def test_concurrent_missions_cannot_share_an_aircraft(engine) -> None:
    h = _build(engine)
    async with h.factory() as s, s.begin():
        m1 = await _mission(s)
        m2 = await _mission(s, name=NAME + " 2")
        await _drone(h, s, "SYN-S1", member_of=[m1, m2])
        await _sector(s, m1, "A1")
        await _sector(s, m2, "B1", offset=0.001)
        ids = (m1.id, m2.id)
    other = MissionOrchestrator(h.tasks, h.assignment, h.search, h.fleet, h.events, h.bus,
                                provenance=Provenance.TEST)

    async def start(orch, mission_id):
        async with h.factory() as s, s.begin():
            return await orch.prepare_execution(s, await s.get(Mission, mission_id))

    await asyncio.gather(start(h.orch, ids[0]), start(other, ids[1]),
                         return_exceptions=False)
    async with h.factory() as s:
        held = (await s.execute(select(MissionTask).where(
            MissionTask.assigned_drone_uuid == h.fleet.uuids["SYN-S1"],
            MissionTask.state.in_((TaskState.ASSIGNED, TaskState.IN_PROGRESS)))))
        assert len(held.scalars().all()) == 1, "an aircraft holds one task at a time"


async def test_concurrent_reconciles_serialise_on_the_mission(engine) -> None:
    h = _build(engine)
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-D1", scout=False, member_of=[m])  # structural: retried
        await _sector(s, m, "S1")
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    other = MissionOrchestrator(h.tasks, h.assignment, h.search, h.fleet, h.events, h.bus,
                                session_factory=h.orch._session_factory, retry_cooldown_s=0,
                                provenance=Provenance.TEST)
    await asyncio.gather(h.orch.reconcile(mid), other.reconcile(mid))
    task = (await _tasks(h, mid))[0]
    retried = await _decisions(h, mid, "TASK_RETRIED")
    assert task.attempt == len(retried) and task.attempt in (1, 2)
    assert task.state is TaskState.BLOCKED
    assert (await _sectors(h, mid))["S1"].state is SectorState.BLOCKED


async def test_reconcile_skips_a_mission_another_workflow_holds(engine) -> None:
    h = _build(engine)
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m], battery=5.0)
        await _sector(s, m, "S1")
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    before = await _event_count(h, mid)
    async with h.factory() as holder, holder.begin():
        await holder.execute(select(Mission).where(Mission.id == mid).with_for_update())
        assert await h.orch.reconcile(mid) is None, "skipped, not blocked or duplicated"
    assert await _event_count(h, mid) == before
    assert (await h.orch.reconcile(mid)) is not None


# ---------------------------------------------------------------------------
# 12 no survivor-dependent task without a valid survivor record
# ---------------------------------------------------------------------------
async def test_no_survivor_work_without_a_valid_survivor_record(h) -> None:
    mid, *_ = await _two_scout_mission(h)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await h.orch._on_hint(Event(type=EventType.SURVIVOR_CONFIRMED, mission_id=str(mid),
                                survivor_id=str(uuid.uuid4()),
                                payload={"confirmation_source": "DETECTION_EVIDENCE"}))
    await h.orch.reconcile(mid)
    assert all(t.task_type is TaskType.SEARCH_SECTOR for t in await _tasks(h, mid))
    async with h.factory() as s:
        evidence = await detection_confirmed(s, uuid.uuid4(), mid)
    assert not evidence.valid and evidence.code == "SURVIVOR_NOT_FOUND"
    with pytest.raises(IntegrityError):  # the database refuses a dangling survivor
        async with h.factory() as s, s.begin():
            await h.tasks.create(s, mid, TaskType.DELIVER_SURVIVOR_KIT, reason="invented",
                                 survivor_id=uuid.uuid4())
    with pytest.raises(GCSError):
        async with h.factory() as s, s.begin():
            await h.tasks.create(s, mid, TaskType.DELIVER_SURVIVOR_KIT, reason="no survivor")


# ---------------------------------------------------------------------------
# 14 the mission state machine stays authoritative
# ---------------------------------------------------------------------------
async def test_orchestrator_never_moves_the_mission_and_ends_work_with_it(h) -> None:
    mid, s1, s2 = await _two_scout_mission(h)
    for state in (MissionState.DRAFT, MissionState.READY, MissionState.SEARCHING):
        await _set_mission_state(h, mid, state)
        with pytest.raises(GCSError):
            await _prepare(h, mid)
    assert await _tasks(h, mid) == []
    await _set_mission_state(h, mid, MissionState.PRECHECK)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await _sector_step(h, s1, lambda s, sec: h.search.mark_started(
        s, sec, h.fleet.drone_id_for_uuid(sec.assigned_drone_uuid)))
    await h.orch.reconcile(mid)
    await _set_mission_state(h, mid, MissionState.ABORTED)
    await h.orch.reconcile(mid)
    async with h.factory() as s:
        mission = await s.get(Mission, mid)
        state_changes = (await s.execute(select(func.count()).select_from(MissionEvent).where(
            MissionEvent.event_type == "MISSION_STATE_CHANGED"))).scalar()
    assert mission.state is MissionState.ABORTED and state_changes == 0
    assert {t.state for t in await _tasks(h, mid)} == {TaskState.CANCELLED}
    sectors = await _sectors(h, mid)
    assert {x.state for x in sectors.values()} == {SectorState.ABORTED}
    async with h.factory() as s:
        open_history = (await s.execute(select(func.count()).select_from(SearchAssignment)
                                        .where(SearchAssignment.released_at.is_(None))))
        assert open_history.scalar() == 0
    assert len(await _decisions(h, mid, "TASK_CANCELLED")) == 2

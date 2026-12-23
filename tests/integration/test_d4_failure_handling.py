"""Stage D4: failure handling and reassignment, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at a throwaway database (the
conftest refuses nidar_gcs_test, the bench and production databases). Every
aircraft is synthetic (SYN-*), with in-memory telemetry. No survivor or
detection record is created.

Two command stand-ins, neither with a link (no socket, serial port or MAVLink):

* ``_GatedCommands`` -- calls the production execution-gate refusal
  (``execution_authorization.unavailable_reason``), exactly what
  ``CommandService`` does in this build, and fails the test if anything is
  ever sent.
* ``_SyntheticCommands`` (from the D3 suite) -- records what *would* be sent
  and scripts acknowledgements, to exercise the journalled dispatch and the
  telemetry verification that the real gate never lets run in this build.

Covered (brief): detect unavailable aircraft, recover unfinished work from the
last trusted progress, select a replacement through D2, reassign safely
(airspace hold, gated + journalled dispatch, telemetry verification), preserve
ownership history, communication loss and battery restrictions, the ordered
follow-on queue, auto-rejoin without getting old work back.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import SafetyThresholds
from app.core.energy import EnergyModelConfig
from app.core.enums import (
    CommandType,
    ExecutionState,
    MissionState,
    SectorState,
    TaskState,
)
from app.core.exceptions import ConflictError
from app.drone.types import Battery, HealthReport, MissionItemSpec, MissionProgress, Position
from app.models.mission import Mission
from app.models.mission_execution import MissionExecution, MissionExecutionStep
from app.models.search_sector import SearchAssignment, SearchSector, Waypoint
from app.realtime.event_bus import EventBus
from app.services.assignment import AssignmentService
from app.services.decision_log import Provenance
from app.services.eligibility import EligibilityPolicy
from app.services.eligibility_facts import EligibilityFactsReader
from app.services.event_service import EventService
from app.services.execution_authorization import EXECUTION_COMMANDS, unavailable_reason
from app.services.execution_journal import ExecutionJournal
from app.services.orchestrator import (
    BATTERY_TRIGGER,
    DISPATCH_PREFIX,
    MissionOrchestrator,
    predict_endurance,
)
from app.services.search_manager import SearchSectorManager
from app.services.task_service import TaskService
from tests.integration.test_d3_remediation import OPERATOR, _manager, _SyntheticCommands
from tests.integration.test_orchestrator_lifecycle import (
    BASE,
    _decisions,
    _drone,
    _Fleet,
    _mission,
    _Safety,
    _sector,
    _sector_step,
    _sectors,
    _set_mission_state,
    _tasks,
    _Video,
)

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------
class _GatedCommands:
    """The production gate refusal, and proof that nothing is ever sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def require_execution_authorization(self, command, mission_id) -> None:
        if command in EXECUTION_COMMANDS:
            unavailable_reason(command, mission_id)

    async def execute(self, *, drone_id, command_type, **_kwargs):  # pragma: no cover
        self.sent.append((drone_id, str(command_type)))
        raise AssertionError("a command passed the execution gate")


class _Check:
    def __init__(self, status: str, reason: str) -> None:
        self.status, self.reason = status, reason


def _build(engine, *, calibrated=False, availability=None, airspace=None, endurance=None,
           commands=None, clock=None, retry_cooldown_s=0.0):
    fleet, video = _Fleet(), _Video()
    bus = EventBus()
    events = EventService(bus)
    tasks = TaskService(events, provenance=Provenance.TEST)
    states = availability if availability is not None else {}
    facts = EligibilityFactsReader(fleet, video, _Safety(),
                                   availability=lambda d: states.get(d, "AVAILABLE"))
    policy = EligibilityPolicy.from_settings(SimpleNamespace(safety=SafetyThresholds()),
                                             EnergyModelConfig())
    if calibrated:
        # Synthetic: stands in for a calibrated model (none exists on this bench).
        policy = dataclasses.replace(policy, energy_calibrated=True)
    assignment = AssignmentService(tasks, facts, events, lambda: policy,
                                   provenance=Provenance.TEST)
    search = SearchSectorManager(fleet, None, None, events, bus, None)  # type: ignore[arg-type]
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    journal = ExecutionJournal(events, provenance=Provenance.TEST)

    @contextlib.asynccontextmanager
    async def scope():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    airspace_state: dict[str, _Check] = {}

    def airspace_fn(drone_id):
        return airspace_state.get(drone_id, _Check("WARN", f"{drone_id} last seen airborne"))

    args = (tasks, assignment, search, fleet, events, bus)
    kwargs = dict(session_factory=scope, retry_cooldown_s=retry_cooldown_s,
                  provenance=Provenance.TEST, journal=journal,
                  availability=lambda d: states.get(d, "AVAILABLE"),
                  airspace=airspace_fn if airspace is None else airspace,
                  endurance=endurance, clock=clock, dispatch_timeout_s=60.0)
    h = SimpleNamespace(fleet=fleet, video=video, events=events, tasks=tasks, bus=bus,
                        assignment=assignment, search=search, factory=factory, orch=None,
                        engine=engine, scope=scope, journal=journal, states=states,
                        airspace=airspace_state, commands=commands, orch_args=args,
                        orch_kwargs=kwargs)
    _restart(h)
    return h


def _restart(h, *, replace=True):
    """A fresh orchestrator (and manager) over the same database and fleet:
    stands in for a process restart -- nothing is carried over in memory."""
    orch = MissionOrchestrator(*h.orch_args, **h.orch_kwargs)
    if replace:
        h.orch = orch
    if h.commands is not None:
        orch._missions = _manager(h, h.commands)  # the gated, journalled path
        orch.system_principal = OPERATOR
    return orch


async def _setup(h, scouts, sectors, *, positions=None):
    positions = positions or {}
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        m.started_at = datetime.now(UTC)
        m.max_duration_s = 3600
        m.search_altitude_m = 30.0
        for d in scouts:
            await _drone(h, s, d, member_of=[m], position=positions.get(d, BASE))
        ids = {}
        for i, code in enumerate(sectors):
            ids[code] = (await _sector(s, m, code, offset=0.002 * i)).id
        # Planned speed on every route (time estimates need one).
        await s.execute(update(Waypoint).where(Waypoint.sector_id.in_(list(ids.values())))
                        .values(speed_mps=5.0))
        mid = m.id
    async with h.factory() as s, s.begin():
        await h.orch.prepare_execution(s, await s.get(Mission, mid))
    return mid, ids


def _next_clock_tick() -> None:
    """Return once the wall clock has moved on. Windows' clock can tick only
    every ~15.6 ms, so telemetry set straight after a dispatch acknowledgement
    could carry the *same* timestamp -- and verification rightly accepts only
    progress received strictly after it. A real link keeps sending, so this is
    a test-timing concern, not a product one."""
    start = datetime.now(UTC)
    while datetime.now(UTC) <= start:
        pass


def _fly(h, drone_id, *, mode="AUTO", progress=None):
    _next_clock_tick()
    state = h.fleet.states[drone_id]
    state.in_air.set(True)
    state.armed.set(True)
    state.health.set(HealthReport(True, True, True, True, True, True, True))  # flying: armable
    state.flight_mode.set(mode)
    if progress is not None:
        state.mission_progress.set(MissionProgress(*progress))


def _lost_on_the_ground(h, drone_id):
    """UNAVAILABLE (it came down) and shown on the ground, disarmed: what the
    airspace check's "landed" stands for. Stage 1A: the aircraft's own
    telemetry must say so too, or it is still flying as far as the
    separation and launch-area checks can tell."""
    h.states[drone_id] = "UNAVAILABLE"
    h.airspace[drone_id] = _Check("PASS", "landed")
    h.fleet.states[drone_id].in_air.set(False)
    h.fleet.states[drone_id].armed.set(False)


async def _start_flying(h, mid, ids, owners):
    """Test setup only: stands in for start's confirmed search start."""
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    for code, drone in owners.items():
        await _sector_step(h, ids[code], lambda s, sec, d=drone: h.search.mark_started(s, sec, d))
        _fly(h, drone, progress=(0, 3))
    await h.orch.reconcile(mid)


async def _progress(h, sector_id, fraction):
    async def set_(s, sec):
        sec.progress = fraction
        sec.progress_observed_at = datetime.now(UTC)
    await _sector_step(h, sector_id, set_)


async def _history(h, sector_id):
    async with h.factory() as s:
        return list((await s.execute(select(SearchAssignment).where(
            SearchAssignment.sector_id == sector_id)
            .order_by(SearchAssignment.assigned_at))).scalars().all())


def _by_sector(tasks, ids):
    inverse = {v: k for k, v in ids.items()}
    return {inverse[t.sector_id]: t for t in tasks}


def _codes(decisions):
    return [d["evidence"].get("code") for d in decisions]


# ---------------------------------------------------------------------------
# 1  detect + recover: release on confirmation, from the last trusted progress
# ---------------------------------------------------------------------------
async def test_confirmed_loss_releases_work_keeping_history_and_resume_point(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    await _progress(h, ids["S1"], 2 / 3)  # 2 of 3 waypoints observed passed
    s1_uuid = h.fleet.uuids["SYN-S1"]

    h.states["SYN-S1"] = "SUSPECTED_FAILURE"  # not confirmed: nothing moves
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.IN_PROGRESS

    h.states["SYN-S1"] = "UNAVAILABLE"
    for _ in range(3):
        await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.REASSIGNED and task.assigned_drone_uuid is None
    sector = (await _sectors(h, mid))["S1"]
    assert sector.state is SectorState.UNASSIGNED and sector.assigned_drone_uuid is None
    assert sector.progress == pytest.approx(2 / 3), "progress kept, never reset"
    recovery = sector.attributes["recovery"]
    assert recovery["drone_id"] == "SYN-S1" and recovery["alive"] is False
    assert recovery["passed_waypoints"] == 2 and recovery["resume_index"] == 1
    assert recovery["uncertain_leg"] == [1, 2], "the leg in progress is re-flown"
    assert sector.attributes["released_by"] == [str(s1_uuid)]
    history = await _history(h, ids["S1"])
    assert len(history) == 1 and history[0].drone_uuid == s1_uuid
    assert history[0].released_at is not None
    assert history[0].release_reason.startswith("lost: SYN-S1")
    released = [d for d in await _decisions(h, mid, "AIRCRAFT_UNAVAILABLE")
                if d["evidence"]["code"] == "TASK_RELEASED"]
    assert len(released) == 1, "released once, never every pass"
    assert "2 of 3 waypoints remain" in released[0]["reason"]


# ---------------------------------------------------------------------------
# 2  select a replacement through D2, only once the airspace is clear
# ---------------------------------------------------------------------------
async def test_released_work_waits_for_airspace_then_goes_to_a_free_aircraft(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    tasks = await _tasks(h, mid)
    assert tasks[0].assigned_drone_uuid == h.fleet.uuids["SYN-S1"]  # nearer / first
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    for _ in range(3):
        await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.REASSIGNED, "no clearance: not re-allocated"
    waits = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
             if d["evidence"]["code"] == "AIRSPACE_NOT_CLEAR"]
    assert len(waits) == 1

    h.airspace["SYN-S1"] = _Check("PASS", "SYN-S1 was last seen on the ground")
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.ASSIGNED
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    assert task.evidence["dispatch"]["state"] == "REQUIRED", "in flight: must be dispatched"
    sector = (await _sectors(h, mid))["S1"]
    assert sector.attributes["recovery"]["airspace_clear"]["reason"].endswith("on the ground")
    history = await _history(h, ids["S1"])
    assert [r.drone_uuid for r in history] == [h.fleet.uuids["SYN-S1"],
                                               h.fleet.uuids["SYN-S2"]]
    assert history[0].released_at is not None and history[1].released_at is None
    assert "AIRSPACE_CLEAR" in _codes(await _decisions(h, mid, "RECOVERY_INITIATED"))


async def test_failing_airspace_source_is_never_treated_as_clear(engine) -> None:
    def broken(_drone_id):
        raise RuntimeError("synthetic evidence outage")

    h = _build(engine, airspace=broken)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.REASSIGNED


# ---------------------------------------------------------------------------
# 3  the lost aircraft never gets its old work back (auto-rejoin)
# ---------------------------------------------------------------------------
async def test_rejoined_aircraft_is_refused_its_old_work(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    await h.orch.reconcile(mid)
    h.airspace["SYN-S1"] = _Check("PASS", "landed")
    h.fleet.states["SYN-S1"].in_air.set(False)
    h.states["SYN-S1"] = "AVAILABLE"  # auto-rejoin: eligible for NEW work only
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.BLOCKED and task.blocked_reason.startswith(
        "NO_CAPABLE_AIRCRAFT")
    rejected = await _decisions(h, mid, "AIRCRAFT_REJECTED")
    assert any("PREVIOUS_OWNER_RELEASED" in d["evidence"].get("blockers", [])
               for d in rejected)


# ---------------------------------------------------------------------------
# 4  reassign safely: the real execution gate refuses; bounded retries
# ---------------------------------------------------------------------------
async def test_in_flight_dispatch_is_refused_by_the_gate_and_retries_are_bounded(engine) -> None:
    commands = _GatedCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    _lost_on_the_ground(h, "SYN-S1")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.ASSIGNED

    assert await h.orch.dispatch_pending(mid) == ["SYN-S2"]
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.BLOCKED
    assert task.blocked_reason.startswith(DISPATCH_PREFIX)
    assert "EXECUTION_AUTHORIZATION_DENIED" in task.blocked_reason
    assert task.evidence["dispatch"]["state"] == "FAILED"
    sector = (await _sectors(h, mid))["S1"]
    assert sector.state is SectorState.BLOCKED and sector.assigned_drone_uuid is None

    for _ in range(12):
        await h.orch.reconcile(mid)
        await h.orch.dispatch_pending(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.FAILED and task.attempt == 3
    exhausted = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
                 if d["evidence"]["code"] == "TASK_RETRY_EXHAUSTED"]
    assert len(exhausted) == 1
    assert commands.sent == [], "nothing ever passed the gate"
    async with h.factory() as s:
        count = (await s.execute(select(func.count()).select_from(MissionExecution)
                                 .where(MissionExecution.mission_id == mid))).scalar()
    assert count == 0, "a refused gate leaves no execution record"


# ---------------------------------------------------------------------------
# Stage 1A, LQ-14: a scout's follow-on search plan waits for an aircraft in its way
# ---------------------------------------------------------------------------
async def test_lq14_a_follow_on_search_waits_while_a_delivery_hovers_on_its_route(
        engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    async with h.factory() as s, s.begin():
        await _drone(h, s, "SYN-D1", scout=False, member_of=[await s.get(Mission, mid)])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    _lost_on_the_ground(h, "SYN-S1")
    # A delivery aircraft holds at 30 m (the search height) over the sector's
    # first lane, (10.0011, 70.0001) -> (10.0011, 70.0009): on the follow-on
    # scout's route wherever in the sector it resumes.
    _fly(h, "SYN-D1", mode="GUIDED")
    h.fleet.states["SYN-D1"].position.set(Position(10.0011, 70.0005, 30.0, 30.0))
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    waits = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
             if d["evidence"].get("code") == "WAITING_FOR_SEPARATION"]
    print(f"RECORDED LQ-14: {[d['reason'] for d in waits]}")
    assert commands.sent == [], "nothing sent to SYN-S2 while SYN-D1 is on its route"
    assert (await _tasks(h, mid))[0].state is TaskState.ASSIGNED, "it waits; not failed"
    assert waits and "SYN-D1" in waits[-1]["reason"] and "search plan" in waits[-1]["reason"]

    # SYN-D1 seen landed and disarmed: the follow-on search goes.
    h.fleet.states["SYN-D1"].in_air.set(False)
    h.fleet.states["SYN-D1"].armed.set(False)
    assert await h.orch.dispatch_pending(mid) == ["SYN-S2"]
    assert [c for _, c, _ in commands.sent] == [
        str(CommandType.UPLOAD_MISSION), str(CommandType.ARM), str(CommandType.TAKEOFF),
        str(CommandType.START_MISSION)]


# ---------------------------------------------------------------------------
# 5  journalled dispatch, counted only once telemetry shows that exact plan
# ---------------------------------------------------------------------------
async def test_dispatch_is_journalled_and_verified_from_telemetry(engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    await _progress(h, ids["S1"], 2 / 3)
    _lost_on_the_ground(h, "SYN-S1")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)

    assert await h.orch.dispatch_pending(mid) == ["SYN-S2"]
    sent = [c for _, c, _ in commands.sent]
    assert sent == [str(CommandType.UPLOAD_MISSION), str(CommandType.ARM),
                    str(CommandType.TAKEOFF), str(CommandType.START_MISSION)]
    async with h.factory() as s:
        execution = (await s.execute(select(MissionExecution).where(
            MissionExecution.mission_id == mid))).scalars().one()
        steps = (await s.execute(select(MissionExecutionStep).where(
            MissionExecutionStep.execution_id == execution.id))).scalars().all()
    assert execution.state is ExecutionState.COMPLETED
    assert execution.evidence["kind"] == "DISPATCH" and execution.evidence["plan_total"] == 2
    assert len(steps) == 4
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "ACKNOWLEDGED"
    assert task.state is TaskState.ASSIGNED
    assert task.evidence["dispatch"]["plan_fingerprint"] == execution.evidence[
        "plan_fingerprint"]

    # An acknowledgement is not evidence of flight.
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.ASSIGNED
    _fly(h, "SYN-S2", progress=(0, 2))  # reported after the send, plan length 2
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "VERIFIED"
    assert task.state is TaskState.IN_PROGRESS
    sector = (await _sectors(h, mid))["S1"]
    assert sector.state is SectorState.IN_PROGRESS
    assert sector.attributes["plan_segment"]["offset"] == 1  # resume point (leg re-flown)

    _fly(h, "SYN-S2", progress=(2, 2))
    async with h.factory() as s, s.begin():
        await h.search.sync_progress(s, mid)
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.COMPLETED


async def test_dispatch_never_seen_flying_requires_recovery(engine) -> None:
    now = [datetime.now(UTC)]
    h = _build(engine, commands=_SyntheticCommands(), clock=lambda: now[0])
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    _lost_on_the_ground(h, "SYN-S1")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    now[0] += timedelta(seconds=61)
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "TIMED_OUT"
    timed_out = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
                 if d["evidence"]["code"] == "DISPATCH_NOT_VERIFIED"]
    assert len(timed_out) == 1


async def test_upload_refused_by_the_aircraft_blocks_without_flying(engine) -> None:
    commands = _SyntheticCommands({str(CommandType.UPLOAD_MISSION): "reject"})
    h = _build(engine, commands=commands)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    _lost_on_the_ground(h, "SYN-S1")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    assert [c for _, c, _ in commands.sent] == [str(CommandType.UPLOAD_MISSION)]
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.BLOCKED and task.blocked_reason.startswith(DISPATCH_PREFIX)


# ---------------------------------------------------------------------------
# 6  ordered follow-on queue (decision 1)
# ---------------------------------------------------------------------------
THREE = {"SYN-S1": (10.001, 70.0), "SYN-S2": (10.003, 70.0), "SYN-S3": (10.005, 70.0)}


async def _three_flying(h):
    mid, ids = await _setup(h, list(THREE), ["S1", "S2", "S3"], positions=THREE)
    owners = {}
    for t in await _tasks(h, mid):
        code = {v: k for k, v in ids.items()}[t.sector_id]
        owners[code] = h.fleet.drone_id_for_uuid(t.assigned_drone_uuid)
    assert sorted(owners.values()) == sorted(THREE)
    await _start_flying(h, mid, ids, owners)
    return mid, ids, owners


async def test_uncalibrated_model_never_queues_follow_on_work(engine) -> None:
    h = _build(engine)
    mid, ids, owners = await _three_flying(h)
    lost = owners["S3"]
    _lost_on_the_ground(h, lost)
    for _ in range(2):
        await h.orch.reconcile(mid)
    task = _by_sector(await _tasks(h, mid), ids)["S3"]
    assert task.state is TaskState.PENDING, "waits: no costed estimate of the queue"
    rejected = await _decisions(h, mid, "AIRCRAFT_REJECTED")
    assert any("ENERGY_MODEL_UNCALIBRATED" in d["evidence"].get("blockers", [])
               for d in rejected)


async def test_calibrated_queue_combined_plan_and_promotion(engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, calibrated=True, commands=commands)
    mid, ids, owners = await _three_flying(h)
    lost = owners["S3"]
    _lost_on_the_ground(h, lost)
    for _ in range(2):
        await h.orch.reconcile(mid)
    by = _by_sector(await _tasks(h, mid), ids)
    queued = by["S3"]
    assert queued.state is TaskState.QUEUED
    taker = h.fleet.drone_id_for_uuid(queued.assigned_drone_uuid)
    assert taker in (owners["S1"], owners["S2"]) and taker != lost
    own_code = next(c for c, d in owners.items() if d == taker)
    assert by[own_code].state is TaskState.IN_PROGRESS, "the active task is untouched"
    assert queued.evidence["dispatch"]["follow_on"] is True
    assert (await _sectors(h, mid))["S3"].assigned_drone_uuid == queued.assigned_drone_uuid

    # One combined plan: the rest of its own sector, then the lost sector.
    assert await h.orch.dispatch_pending(mid) == [taker]
    assert [c for d, c, _ in commands.sent if d == taker] == [
        str(CommandType.UPLOAD_MISSION), str(CommandType.START_MISSION)], "airborne"
    plan_total = (await _tasks(h, mid))
    plan_total = _by_sector(plan_total, ids)["S3"].evidence["dispatch"]["plan_total"]
    assert plan_total == 6  # 3 own (no progress yet) + 3 lost (none observed)
    _fly(h, taker, progress=(0, plan_total))
    await h.orch.reconcile(mid)
    sectors = await _sectors(h, mid)
    assert sectors[own_code].attributes["plan_segment"]["end"] == 3
    assert sectors["S3"].attributes["plan_segment"]["start"] == 3
    assert _by_sector(await _tasks(h, mid), ids)["S3"].state is TaskState.QUEUED

    # The aircraft finishes its own segment: active completes, queued promoted.
    _fly(h, taker, progress=(3, plan_total))
    async with h.factory() as s, s.begin():
        await h.search.sync_progress(s, mid)
    await h.orch.reconcile(mid)
    by = _by_sector(await _tasks(h, mid), ids)
    assert by[own_code].state is TaskState.COMPLETED
    assert by["S3"].state is TaskState.IN_PROGRESS
    assert (await _sectors(h, mid))["S3"].state is SectorState.IN_PROGRESS

    _fly(h, taker, progress=(6, plan_total))
    async with h.factory() as s, s.begin():
        await h.search.sync_progress(s, mid)
    await h.orch.reconcile(mid)
    assert _by_sector(await _tasks(h, mid), ids)["S3"].state is TaskState.COMPLETED


async def test_loss_of_a_queue_owner_releases_its_active_and_queued_work(engine) -> None:
    h = _build(engine, calibrated=True)
    mid, ids, owners = await _three_flying(h)
    lost = owners["S3"]
    _lost_on_the_ground(h, lost)
    for _ in range(2):
        await h.orch.reconcile(mid)
    queued = _by_sector(await _tasks(h, mid), ids)["S3"]
    taker = h.fleet.drone_id_for_uuid(queued.assigned_drone_uuid)
    own_code = next(c for c, d in owners.items() if d == taker)
    h.states[taker] = "UNAVAILABLE"
    await h.orch.reconcile(mid)
    by = _by_sector(await _tasks(h, mid), ids)
    assert by[own_code].state is TaskState.REASSIGNED
    assert by["S3"].state is TaskState.REASSIGNED, "queued work released with it"
    assert by["S3"].assigned_drone_uuid is None
    released = [d for d in await _decisions(h, mid, "AIRCRAFT_UNAVAILABLE")
                if d["evidence"]["code"] == "TASK_RELEASED" and d["drone_id"] == taker]
    assert len(released) == 2, "active and queued, once each"
    sectors = await _sectors(h, mid)
    taker_uuid = str(h.fleet.uuids[taker])
    assert taker_uuid in sectors[own_code].attributes["released_by"]
    assert taker_uuid in sectors["S3"].attributes["released_by"]


# ---------------------------------------------------------------------------
# 7  a lost aircraft back on its old plan raises the conflict alarm
# ---------------------------------------------------------------------------
async def test_lost_aircraft_back_on_its_old_plan_raises_a_conflict_once(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    h.airspace["SYN-S1"] = _Check("PASS", "FS_GCS expected to return it")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    _fly(h, "SYN-S1")  # it reappears, airborne in AUTO
    for _ in range(3):
        await h.orch.reconcile(mid)
    conflicts = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
                 if d["evidence"]["code"] == "LOST_AIRCRAFT_ON_OLD_PLAN"]
    assert len(conflicts) == 1 and conflicts[0]["drone_id"] == "SYN-S1"


# ---------------------------------------------------------------------------
# 8  battery: calibrated prediction hands off; uncalibrated does nothing
# ---------------------------------------------------------------------------
def _endurance(calibrated, pct_per_km=4.0, rate=None):
    def judge(pct, route_m):
        per_km = rate["pct_per_km"] if rate is not None else pct_per_km
        return predict_endurance(pct, route_m, calibrated=calibrated, pct_per_km=per_km,
                                 environmental_factor=1.1, safety_margin_factor=1.15,
                                 reserve_pct=25.0)
    return judge


async def test_uncalibrated_battery_prediction_takes_no_action(engine) -> None:
    h = _build(engine, endurance=_endurance(False, pct_per_km=1000.0))
    mid, ids = await _setup(h, ["SYN-S1"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.fleet.states["SYN-S1"].battery.set(Battery(remaining_percent=30.0, voltage_v=None,
                                                 current_a=None))
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.IN_PROGRESS


async def test_calibrated_shortfall_hands_off_the_remainder(engine) -> None:
    rate = {"pct_per_km": 4.0}  # synthetic coefficient: affordable at first
    h = _build(engine, endurance=_endurance(True, rate=rate))
    mid, ids = await _setup(h, ["SYN-S1"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    assert (await _tasks(h, mid))[0].state is TaskState.IN_PROGRESS, "PASS: no hand-off"
    await _progress(h, ids["S1"], 2 / 3)
    rate["pct_per_km"] = 1000.0  # now the prediction says it cannot finish
    h.fleet.states["SYN-S1"].battery.set(Battery(remaining_percent=30.0, voltage_v=None,
                                                 current_a=None))
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.REASSIGNED
    recovery = (await _sectors(h, mid))["S1"].attributes["recovery"]
    assert recovery["trigger"].startswith(BATTERY_TRIGGER)
    assert recovery["alive"] is True and recovery["resume_index"] == 2, "no leg re-flown"
    # It is still flying its plan: its work waits for the airspace to clear.
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.REASSIGNED


# ---------------------------------------------------------------------------
# 9  durable dispatch (acceptance remediation D-1, D-2, D-3, W-2, W-3)
# ---------------------------------------------------------------------------
class _Crash(BaseException):
    """Stands in for the process dying mid-dispatch (not an Exception)."""


async def _lost_s1_ready_for_dispatch(h, scouts=("SYN-S1", "SYN-S2")):
    """S1 flown 2/3 by SYN-S1, which is then lost; SYN-S2 (on the ground)
    takes the remaining 2 waypoints and must be dispatched (launch)."""
    mid, ids = await _setup(h, list(scouts), ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    await _progress(h, ids["S1"], 2 / 3)
    _lost_on_the_ground(h, "SYN-S1")
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    assert task.evidence["dispatch"]["state"] == "REQUIRED"
    return mid, ids


async def _executions(h, mid):
    async with h.factory() as s:
        return list((await s.execute(select(MissionExecution).where(
            MissionExecution.mission_id == mid))).scalars().all())


def _recoveries(decisions, code):
    return [d for d in decisions if d["evidence"].get("code") == code]


async def test_old_plan_progress_reported_during_upload_is_not_evidence(engine) -> None:
    """D-1: a same-length progress report that arrives while the plan is being
    sent (the aircraft's previous plan) must never verify the new plan."""
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h)

    async def old_plan_report(drone_id, command_type, _key):
        if command_type == CommandType.UPLOAD_MISSION:
            _fly(h, "SYN-S2", progress=(1, 2))  # same length, before the acknowledgement

    commands.on_send = old_plan_report
    await h.orch.dispatch_pending(mid)
    commands.on_send = None
    task = (await _tasks(h, mid))[0]
    marker = task.evidence["dispatch"]
    assert marker["state"] == "ACKNOWLEDGED" and marker["acknowledged_at"]
    assert len(marker["plan_fingerprint"]) == 64
    for _ in range(2):
        await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "ACKNOWLEDGED", "pre-ack report ignored"
    assert task.state is TaskState.ASSIGNED
    assert (await _sectors(h, mid))["S1"].state is SectorState.ASSIGNED

    _fly(h, "SYN-S2", progress=(0, 2))  # arrives after the acknowledgement
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "VERIFIED"
    assert task.state is TaskState.IN_PROGRESS


async def test_slow_launch_is_timed_from_the_acknowledgement(engine) -> None:
    """D-2: arming and take-off can take minutes; the verification timeout
    starts at the START acknowledgement, not when sending began."""
    now = [datetime.now(UTC)]
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands, clock=lambda: now[0])
    mid, ids = await _lost_s1_ready_for_dispatch(h)

    async def slow_takeoff(drone_id, command_type, _key):
        if command_type == CommandType.TAKEOFF:
            now[0] += timedelta(seconds=120)  # a 2-minute climb (timeout is 60 s)

    commands.on_send = slow_takeoff
    await h.orch.dispatch_pending(mid)
    commands.on_send = None
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "ACKNOWLEDGED", "not timed out"
    assert _recoveries(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED"),
                       "DISPATCH_NOT_VERIFIED") == []

    now[0] += timedelta(seconds=61)
    await h.orch.reconcile(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "TIMED_OUT"
    assert len(_recoveries(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED"),
                           "DISPATCH_NOT_VERIFIED")) == 1


async def test_restart_after_acknowledgement_verifies_from_persisted_facts(engine) -> None:
    """D-3: nothing needed for verification lives only in memory."""
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h)
    await h.orch.dispatch_pending(mid)
    assert len(commands.sent) == 4

    _restart(h)  # a fresh orchestrator and manager: no in-memory state
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    assert (await _tasks(h, mid))[0].evidence["dispatch"]["state"] == "ACKNOWLEDGED"
    _fly(h, "SYN-S2", progress=(0, 2))
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "VERIFIED"
    assert task.state is TaskState.IN_PROGRESS
    assert len(commands.sent) == 4, "never re-sent after the restart"


async def test_restart_resolves_a_sending_marker_from_the_completed_journal(engine) -> None:
    """A marker left at SENDING (e.g. written before this remediation, when
    the acknowledgement was a separate commit) is resolved from the journal:
    ACKNOWLEDGED at the START step's acknowledgement time, never re-sent."""
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h)
    await h.orch.dispatch_pending(mid)
    task = (await _tasks(h, mid))[0]
    sending = {k: v for k, v in task.evidence["dispatch"].items() if k != "acknowledged_at"}
    sending["state"] = "SENDING"
    async with h.factory() as s, s.begin():  # test setup: the pre-remediation gap
        t = await s.get(type(task), task.id)
        await h.tasks.annotate(s, t, "dispatch", sending, reason="synthetic: old marker")

    _restart(h)
    await h.orch.reconcile(mid)
    marker = (await _tasks(h, mid))[0].evidence["dispatch"]
    assert marker["state"] == "ACKNOWLEDGED" and marker["resolved_from"] == "journal"
    async with h.factory() as s:
        start = (await s.execute(select(MissionExecutionStep).where(
            MissionExecutionStep.mission_id == mid,
            MissionExecutionStep.phase == "DISPATCH_START"))).scalars().one()
    assert datetime.fromisoformat(marker["acknowledged_at"]) == start.resolved_at
    _fly(h, "SYN-S2", progress=(0, 2))
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].evidence["dispatch"]["state"] == "VERIFIED"
    assert len(commands.sent) == 4


async def test_crash_mid_dispatch_is_uncertain_for_that_aircraft_only(engine) -> None:
    """Restart + W-2: a dispatch interrupted after commands left is UNCERTAIN
    (Abort/Recall), never verified by later telemetry, and blocks further
    dispatches to that aircraft only."""
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h, ("SYN-S1", "SYN-S2", "SYN-S3"))

    async def die_at_start(drone_id, command_type, _key):
        if command_type == CommandType.START_MISSION:
            raise _Crash

    commands.on_send = die_at_start
    with pytest.raises(_Crash):
        await h.orch.dispatch_pending(mid)
    commands.on_send = None
    assert (await _tasks(h, mid))[0].evidence["dispatch"]["state"] == "SENDING"

    async with h.factory() as s, s.begin():  # "process restart"
        assert len(await h.journal.recover(s)) == 1
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.UNCERTAIN
    interrupted = _recoveries(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED"),
                              "EXECUTION_INTERRUPTED")
    assert len(interrupted) == 1 and interrupted[0]["drone_id"] == "SYN-S2"
    assert "dispatch to SYN-S2" in interrupted[0]["reason"]

    _restart(h)
    _fly(h, "SYN-S2", progress=(0, 2))
    for _ in range(2):
        await h.orch.reconcile(mid)
        await h.orch.dispatch_pending(mid)
    task = (await _tasks(h, mid))[0]
    assert task.evidence["dispatch"]["state"] == "UNCERTAIN", "telemetry cannot clear it"
    assert task.state is TaskState.ASSIGNED
    assert len(_recoveries(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED"),
                           "DISPATCH_UNCERTAIN")) == 1
    # The process died as START was going out; after the restart nothing is re-sent.
    assert [c for _, c, _ in commands.sent] == [
        str(CommandType.UPLOAD_MISSION), str(CommandType.ARM), str(CommandType.TAKEOFF)]

    item = MissionItemSpec(latitude=10.0, longitude=70.0, relative_altitude_m=30.0,
                           speed_mps=5.0, acceptance_radius_m=2.0)
    async with h.factory() as s:
        assert await h.journal.uncertain(s, mid) is not None
        assert await h.journal.uncertain(s, mid, drone_id="SYN-S2") is not None
        assert await h.journal.uncertain(s, mid, drone_id="SYN-S3") is None
        with pytest.raises(ConflictError) as same:
            await h.orch._missions.dispatch_task_plan(
                s, await s.get(Mission, mid), OPERATOR, "SYN-S2", [item], launch=False,
                evidence={})
        assert same.value.code == "EXECUTION_UNCERTAIN"
    async with h.factory() as s:
        other = await h.orch._missions.dispatch_task_plan(
            s, await s.get(Mission, mid), OPERATOR, "SYN-S3", [item], launch=False,
            evidence={})
    assert other.execution_state == "COMPLETED", "another aircraft is not blocked"


async def test_concurrent_dispatchers_send_the_plan_once(engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h)
    second = _restart(h, replace=False)  # a second orchestrator (own in-process lock)
    await asyncio.gather(h.orch.dispatch_pending(mid), second.dispatch_pending(mid))
    uploads = [c for _, c, _ in commands.sent if c == str(CommandType.UPLOAD_MISSION)]
    assert len(uploads) == 1
    assert len(await _executions(h, mid)) == 1
    assert (await _tasks(h, mid))[0].evidence["dispatch"]["state"] == "ACKNOWLEDGED"


async def test_acknowledgement_is_never_recorded_without_the_journal_outcome(engine) -> None:
    """W-3 / DB failure: ACKNOWLEDGED and the journal's COMPLETED share one
    commit. If that commit fails, the dispatch is UNCERTAIN, not acknowledged."""
    commands = _SyntheticCommands()
    h = _build(engine, commands=commands)
    mid, ids = await _lost_s1_ready_for_dispatch(h)
    manager = h.orch._missions
    real_checkpoint = manager._checkpoint
    calls = {"n": 0}
    finish = 2 * 4 + 1  # upload, arm, takeoff, start (intent + outcome each), finish

    async def flaky_commit(session):
        calls["n"] += 1
        if calls["n"] == finish:
            raise DBAPIError("COMMIT", None, Exception("synthetic commit failure"))
        await real_checkpoint(session)

    manager._checkpoint = flaky_commit  # type: ignore[method-assign]
    await h.orch.dispatch_pending(mid)
    assert calls["n"] == finish
    marker = (await _tasks(h, mid))[0].evidence["dispatch"]
    assert marker["state"] == "UNCERTAIN" and "acknowledged_at" not in marker
    (execution,) = await _executions(h, mid)
    assert execution.state is not ExecutionState.COMPLETED
    assert len(_recoveries(await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED"),
                           "DISPATCH_UNCERTAIN")) == 1
    _fly(h, "SYN-S2", progress=(0, 2))
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.ASSIGNED, "never counted as flown"


# ---------------------------------------------------------------------------
# 10 queue promotion on evidence (D-4), battery releases the queue (D-5)
# ---------------------------------------------------------------------------
async def _verified_queue(h, commands):
    mid, ids, owners = await _three_flying(h)
    lost = owners["S3"]
    _lost_on_the_ground(h, lost)
    for _ in range(2):
        await h.orch.reconcile(mid)
    queued = _by_sector(await _tasks(h, mid), ids)["S3"]
    assert queued.state is TaskState.QUEUED
    taker = h.fleet.drone_id_for_uuid(queued.assigned_drone_uuid)
    own_code = next(c for c, d in owners.items() if d == taker)
    if commands is not None:
        await h.orch.dispatch_pending(mid)
        _fly(h, taker, progress=(0, 6))
        await h.orch.reconcile(mid)
        assert _by_sector(await _tasks(h, mid), ids)["S3"].evidence["dispatch"][
            "state"] == "VERIFIED"
    return mid, ids, taker, own_code


async def test_active_task_ending_without_completion_does_not_start_queued_work(
        engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, calibrated=True, commands=commands)
    mid, ids, taker, own_code = await _verified_queue(h, commands)
    # The active sector is released (not completed) while the aircraft is
    # still flying its own segment of the combined plan (index 1 of 0..2).
    async def s3_starts():
        return [d for d in await _decisions(h, mid, "TASK_STARTED")
                if d.get("sector_code") == "S3"]

    before = len(await s3_starts())  # its first start, by the aircraft later lost
    _fly(h, taker, progress=(1, 6))
    await _sector_step(h, ids[own_code],
                       lambda s, sec: h.search.release(s, sec, "synthetic: released"))
    await h.orch.reconcile(mid)
    by = _by_sector(await _tasks(h, mid), ids)
    assert by[own_code].state is not TaskState.IN_PROGRESS
    assert by["S3"].state is TaskState.QUEUED, "not promoted: aircraft not there yet"
    assert (await _sectors(h, mid))["S3"].state is SectorState.ASSIGNED
    assert len(await s3_starts()) == before, "never recorded as started without evidence"


async def test_battery_hand_off_releases_the_queued_work_too(engine) -> None:
    rate = {"pct_per_km": 4.0}
    h = _build(engine, calibrated=True, endurance=_endurance(True, rate=rate))
    mid, ids, taker, own_code = await _verified_queue(h, None)
    rate["pct_per_km"] = 1000.0
    h.fleet.states[taker].battery.set(Battery(remaining_percent=30.0, voltage_v=None,
                                              current_a=None))
    await h.orch.reconcile(mid)
    by = _by_sector(await _tasks(h, mid), ids)
    assert by[own_code].state is TaskState.REASSIGNED
    assert by["S3"].state is TaskState.REASSIGNED, "queued work left with the active task"
    sectors = await _sectors(h, mid)
    for code in (own_code, "S3"):
        assert sectors[code].attributes["recovery"]["trigger"].startswith(BATTERY_TRIGGER)
        assert str(h.fleet.uuids[taker]) in sectors[code].attributes["released_by"]


# ---------------------------------------------------------------------------
# 11 an operator request obeys the airspace hold (D-6)
# ---------------------------------------------------------------------------
async def test_operator_request_for_released_work_waits_for_airspace(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1", "SYN-S2"], ["S1"])
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    await h.orch.reconcile(mid)
    assert (await _tasks(h, mid))[0].state is TaskState.REASSIGNED

    async def request():
        async with h.factory() as s, s.begin():
            return await h.orch.assign_sector_by_request(
                s, await s.get(Mission, mid), await s.get(SearchSector, ids["S1"]), "SYN-S2")

    refused = await request()
    assert not refused.accepted and refused.code == "AIRSPACE_NOT_CLEAR"
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.REASSIGNED and task.assigned_drone_uuid is None

    h.airspace["SYN-S1"] = _Check("PASS", "SYN-S1 was last seen on the ground")
    accepted = await request()
    assert accepted.accepted and accepted.code == "ASSIGNED"
    task = (await _tasks(h, mid))[0]
    assert task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    assert task.evidence["dispatch"]["state"] == "REQUIRED"


# ---------------------------------------------------------------------------
# remediation R-3 (W-4): a recorded clearance is not permanent
# ---------------------------------------------------------------------------
def _check_seen(status: str, reason: str, last_contact_at: datetime) -> _Check:
    check = _Check(status, reason)
    check.observed = {"last_contact_at": last_contact_at.isoformat()}  # type: ignore[attr-defined]
    return check


async def test_a_recorded_clearance_is_withdrawn_on_newer_contact_only(engine) -> None:
    h = _build(engine)
    mid, ids = await _setup(h, ["SYN-S1"], ["S1"])  # nobody else can take the work
    await _start_flying(h, mid, ids, {"S1": "SYN-S1"})
    h.states["SYN-S1"] = "UNAVAILABLE"
    lost_at = datetime.now(UTC) - timedelta(minutes=5)
    h.airspace["SYN-S1"] = _check_seen("PASS", "expected clear (timed)", lost_at)
    await h.orch.reconcile(mid)
    recovery = (await _sectors(h, mid))["S1"].attributes["recovery"]
    assert recovery["airspace_clear"], "recorded clear"
    task = (await _tasks(h, mid))[0]
    assert task.assigned_drone_uuid is None, "recorded clear, but nobody can take it"

    # Nothing newer than the clearance: a WARN from stale evidence (e.g. a
    # restart that lost the tracker) never withdraws it.
    h.airspace["SYN-S1"] = _check_seen("WARN", "no evidence", lost_at)
    for _ in range(2):
        await h.orch.reconcile(mid)
    recovery = (await _sectors(h, mid))["S1"].attributes["recovery"]
    assert recovery.get("airspace_clear") and "clearance_withdrawn" not in recovery

    # Heard from after the clearance and no longer clear: withdrawn, once.
    h.airspace["SYN-S1"] = _check_seen("WARN", "SYN-S1 airborne in AUTO",
                                       datetime.now(UTC) + timedelta(seconds=1))
    for _ in range(3):
        await h.orch.reconcile(mid)
    recovery = (await _sectors(h, mid))["S1"].attributes["recovery"]
    assert "airspace_clear" not in recovery
    assert recovery["clearance_withdrawn"]["was"]["reason"] == "expected clear (timed)"
    withdrawn = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
                 if d["evidence"]["code"] == "AIRSPACE_CLEARANCE_WITHDRAWN"]
    assert len(withdrawn) == 1, "recorded once, not every pass"
    waits = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
             if d["evidence"]["code"] == "AIRSPACE_NOT_CLEAR"]
    assert waits, "the work waits for the airspace again"

    # Clear again later: recorded clear again.
    h.airspace["SYN-S1"] = _check_seen("PASS", "SYN-S1 was last seen on the ground",
                                       datetime.now(UTC) + timedelta(seconds=2))
    await h.orch.reconcile(mid)
    recovery = (await _sectors(h, mid))["S1"].attributes["recovery"]
    assert recovery["airspace_clear"]["reason"].endswith("on the ground")


# ---------------------------------------------------------------------------
# remediation M-3 / M-4: plan identity after start; plans end with RTL
# ---------------------------------------------------------------------------
async def test_every_dispatched_plan_ends_with_rtl_and_is_read_back(engine) -> None:
    commands = _SyntheticCommands()
    h = _build(engine, calibrated=True, commands=commands)
    mid, ids, taker, _own = await _verified_queue(h, commands)  # asserts VERIFIED
    uploads = [p for d, c, p in commands.parameters if c == str(CommandType.UPLOAD_MISSION)]
    assert uploads and all(p.get("return_to_launch") is True for p in uploads)
    assert commands.readbacks == [taker], "read back once, after the start"


async def test_a_plan_changed_on_the_aircraft_is_never_verified(engine) -> None:
    commands = _SyntheticCommands({"VERIFY_PLAN": "changed"})
    h = _build(engine, calibrated=True, commands=commands)
    mid, ids, owners = await _three_flying(h)
    lost = owners["S3"]
    _lost_on_the_ground(h, lost)
    for _ in range(2):
        await h.orch.reconcile(mid)
    taker = h.fleet.drone_id_for_uuid(_by_sector(await _tasks(h, mid), ids)["S3"]
                                      .assigned_drone_uuid)
    await h.orch.dispatch_pending(mid)
    _fly(h, taker, progress=(0, 6))       # it even reports a plan of the right length
    for _ in range(2):
        await h.orch.reconcile(mid)
    dispatch = _by_sector(await _tasks(h, mid), ids)["S3"].evidence["dispatch"]
    assert dispatch["state"] == "UNCERTAIN", dispatch
    assert commands.readbacks == [taker]

"""D3 acceptance remediation, against a real PostgreSQL + PostGIS database.

Runs only with TEST_DATABASE_URL pointing at a throwaway database (the
conftest refuses nidar_gcs_test, the bench and production databases). Every
aircraft is synthetic (SYN-*), with in-memory telemetry. The "command service"
here is a synthetic stand-in that records what *would* be sent and returns a
scripted outcome: it has no link, opens no socket or serial port and sends no
MAVLink. No survivor or detection record is created.

Covered (brief "Test requirements"):

* the real sector-assignment / release / plan-clear API routes, through D2;
* the real ``DbReassignmentStore.handover`` (in test_orchestrator_lifecycle);
* D1 queueing with mixed roles (scout + delivery);
* the durable start protocol: intent persisted before each external effect,
  failure at each transaction boundary, UNCERTAIN instead of a fake rollback,
  restart recovery and reconciliation from persisted command records,
  duplicate and concurrent starts;
* ground-stop cleanup, plan clearing with task cancellation history;
* multiple missions reconciling independently, bounded lock waits, an
  unavailable owner reported once, a mid-transaction database failure.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.api import search as search_routes
from app.api.deps import get_session, require_operator
from app.core.config import SafetyThresholds
from app.core.enums import (
    CommandState,
    CommandType,
    ExecutionState,
    ExecutionStepState,
    MissionState,
    OperatorRole,
    SectorState,
    TaskState,
)
from app.core.exceptions import ConflictError, ExecutionStateUncertainError, GCSError
from app.core.security import TokenPrincipal
from app.drone.types import Battery
from app.models.command import DroneCommand
from app.models.mission import Mission
from app.models.mission_execution import MissionExecution, MissionExecutionStep
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchAssignment
from app.services.decision_log import Provenance
from app.services.execution_journal import ExecutionJournal, StepSpec
from app.services.mission_manager import MissionManager
from tests.integration.test_orchestrator_lifecycle import (
    _build,
    _decisions,
    _drone,
    _mission,
    _prepare,
    _sector,
    _sector_step,
    _sectors,
    _set_mission_state,
    _tasks,
)

pytestmark = pytest.mark.integration

#: No operator row exists in the throwaway database: assignment history keeps
#: ``assigned_by`` empty rather than pointing at an invented account.
OPERATOR = TokenPrincipal(operator_id=None, username="synthetic-operator",  # type: ignore[arg-type]
                          role=OperatorRole.OPERATOR, token_id="synthetic",
                          expires_at=datetime(2099, 1, 1, tzinfo=UTC))


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------
class _SyntheticCommands:
    """Stands in for CommandService. No link: records and scripts outcomes.

    ``script`` maps a command type to "ack" (default), "reject" or "raise";
    ``on_send`` runs just before a command would be transmitted.
    """

    def __init__(self, script: dict[str, str] | None = None) -> None:
        self.script = script or {}
        self.sent: list[tuple[str, str, str]] = []
        self.on_send = None
        #: M-3/M-4: parameters of each command, and each post-start read-back.
        self.parameters: list[tuple[str, str, Any]] = []
        self.readbacks: list[str] = []

    def require_execution_authorization(self, command, mission_id) -> None:
        return None  # software test only: the real gate is not involved

    async def verify_plan_on_aircraft(self, drone_id):
        """M-3 stand-in: ``script["VERIFY_PLAN"]`` = "ok" (default), "changed"
        (every aircraft) or "changed:<drone_id>[,<drone_id>]"."""
        self.readbacks.append(drone_id)
        verdict = self.script.get("VERIFY_PLAN", "ok")
        if verdict == "changed" or (verdict.startswith("changed:")
                                    and drone_id in verdict.split(":", 1)[1].split(",")):
            return SimpleNamespace(success=False, result_code="PLAN_CHANGED",
                                   detail="synthetic: a different plan is on the aircraft")
        return SimpleNamespace(success=True, result_code="PLAN_ON_AIRCRAFT_VERIFIED",
                               detail="synthetic read-back matches")

    async def execute(self, *, drone_id, command_type, idempotency_key, parameters=None,
                      **_kwargs):
        if self.on_send is not None:
            await self.on_send(drone_id, command_type, idempotency_key)
        self.parameters.append((drone_id, str(command_type), parameters))
        self.sent.append((drone_id, str(command_type), idempotency_key))
        behaviour = self.script.get(str(command_type), "ack")
        if behaviour == "raise":
            raise ConnectionError("synthetic transport failure after transmission")
        if behaviour == "reject":
            return SimpleNamespace(state=CommandState.REJECTED, acknowledged=False,
                                   verified=False, detail="synthetic refusal")
        upload = command_type in (CommandType.UPLOAD_GEOFENCE, CommandType.UPLOAD_MISSION)
        return SimpleNamespace(
            state=CommandState.ACKNOWLEDGED if upload else CommandState.COMPLETED,
            acknowledged=True, verified=not upload, detail="synthetic")


class _Fence:
    def upload_specs(self, mission_id):
        return [{"synthetic_fence": True}]

    def clear_mission(self, mission_id):
        return None


class _SafetyTrack:
    def track_mission(self, *_a, **_k):
        return None

    def untrack_mission(self, *_a, **_k):
        return None


def _manager(h, commands: _SyntheticCommands) -> MissionManager:
    manager = MissionManager(h.fleet, commands, None, _Fence(), _SafetyTrack(),  # type: ignore[arg-type]
                             h.events, h.bus, SimpleNamespace(safety=SafetyThresholds()))  # type: ignore[arg-type]
    manager.bind_search(h.search)
    manager.orchestrator = h.orch
    manager.journal = h.journal

    async def ready_preflight(session, mission):  # preflight is not under test here
        return SimpleNamespace(ready=True, as_dict=lambda: {}, blockers=[])

    manager.run_preflight = ready_preflight  # type: ignore[method-assign]
    return manager


@pytest.fixture
def h(engine):
    return _build(engine)


@pytest.fixture
def hj(engine):
    """Harness with the durable execution journal wired into the orchestrator."""
    return _build(engine, journal=ExecutionJournal(None, provenance=Provenance.TEST))


def _with_events(h):
    h.journal._events = h.events
    return h


async def _scouts_mission(h, *, state=MissionState.READY, sectors=2, delivery=False):
    async with h.factory() as s, s.begin():
        m = await _mission(s, state=state)
        await _drone(h, s, "SYN-S1", member_of=[m])
        if sectors > 1:
            await _drone(h, s, "SYN-S2", member_of=[m], position=(10.0021, 70.0))
        if delivery:
            await _drone(h, s, "SYN-D1", scout=False, member_of=[m])
        ids = [(await _sector(s, m, f"S{i + 1}", offset=0.001 * i)).id for i in range(sectors)]
        return m.id, ids


async def _start(h, manager, mission_id):
    async with h.factory() as s:
        mission = await s.get(Mission, mission_id)
        return await manager.start(s, mission, OPERATOR)


async def _executions(h, mission_id):
    async with h.factory() as s:
        return list((await s.execute(select(MissionExecution).where(
            MissionExecution.mission_id == mission_id))).scalars().all())


async def _steps(h, mission_id):
    async with h.factory() as s:
        return list((await s.execute(select(MissionExecutionStep).where(
            MissionExecutionStep.mission_id == mission_id)
            .order_by(MissionExecutionStep.sequence))).scalars().all())


async def _open_rows(h, sector_id):
    async with h.factory() as s:
        return list((await s.execute(select(SearchAssignment).where(
            SearchAssignment.sector_id == sector_id,
            SearchAssignment.released_at.is_(None)))).scalars().all())


# ---------------------------------------------------------------------------
# API: the real routes, through D2
# ---------------------------------------------------------------------------
class _Missions:
    async def get(self, session, mission_id):
        mission = await session.get(Mission, mission_id)
        if mission is None:
            raise GCSError("Mission not found", code="NOT_FOUND", status_code=404)
        return mission


def _api(h) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(search_routes.router)
    app.state.container = SimpleNamespace(missions=_Missions(), search=h.search,
                                          orchestrator=h.orch)

    async def session_dependency():
        async with h.factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    @app.exception_handler(GCSError)
    async def gcs_error(request: Request, exc: GCSError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    app.dependency_overrides[get_session] = session_dependency
    app.dependency_overrides[require_operator] = lambda: OPERATOR
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_api_assign_refuses_a_low_battery_aircraft_and_keeps_one_owner(h) -> None:
    """D-2 reproduction: SYN-S1 -> SYN-S2 with SYN-S2 at 5 % battery."""
    mid, (s1, _) = await _scouts_mission(h)
    h.fleet.states["SYN-S2"].battery.set(Battery(remaining_percent=5.0, voltage_v=None,
                                                 current_a=None))
    async with _api(h) as client:
        ok = await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                               json={"drone_id": "SYN-S1"})
        assert ok.status_code == 200, ok.text
        refused = await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                    json={"drone_id": "SYN-S2"})
    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "AIRCRAFT_NOT_ELIGIBLE"
    assert any(b.startswith("BATTERY") for b in error["details"]["blockers"])
    rows = await _open_rows(h, s1)
    assert [r.drone_uuid for r in rows] == [h.fleet.uuids["SYN-S1"]], "no second open owner"
    assert (await _sectors(h, mid))["S1"].assigned_drone_uuid == h.fleet.uuids["SYN-S1"]
    refusals = [d for d in await _decisions(h, mid, "AIRCRAFT_REJECTED")
                if d["evidence"].get("source") == "operator sector request"]
    assert len(refusals) == 1 and refusals[0]["drone_id"] == "SYN-S2", "refusal persisted"


async def test_api_assign_moves_a_planned_owner_atomically(h) -> None:
    mid, (s1, _) = await _scouts_mission(h)
    async with _api(h) as client:
        assert (await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                  json={"drone_id": "SYN-S1"})).status_code == 200
        assert (await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                  json={"drone_id": "SYN-S1"})).status_code == 200
        moved = await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                  json={"drone_id": "SYN-S2"})
    assert moved.status_code == 200, moved.text
    async with h.factory() as s:
        rows = list((await s.execute(select(SearchAssignment).where(
            SearchAssignment.sector_id == s1).order_by(SearchAssignment.assigned_at)))
            .scalars().all())
    assert [r.drone_uuid for r in rows] == [h.fleet.uuids["SYN-S1"], h.fleet.uuids["SYN-S2"]]
    assert rows[0].released_at is not None and rows[1].released_at is None
    assert len(await _decisions(h, mid, "SECTOR_ASSIGNED")) == 2


@pytest.mark.parametrize("case", ["stale", "other_mission", "missing_evidence"])
async def test_api_assign_refuses_unverifiable_or_foreign_aircraft(h, case) -> None:
    mid, (s1,) = await _scouts_mission(h, sectors=1)
    async with h.factory() as s, s.begin():
        other = await _mission(s, state=MissionState.DRAFT, name="SYNTHETIC — INTEGRATION 2")
        await _drone(h, s, "SYN-S7", member_of=[] if case == "other_mission" else
                     [await s.get(Mission, mid)], camera=case != "missing_evidence")
        if case == "other_mission":
            from app.models.mission import MissionDroneAssignment

            s.add(MissionDroneAssignment(mission_id=other.id,
                                         drone_uuid=h.fleet.uuids["SYN-S7"],
                                         assigned_role="SCOUT"))
    if case == "stale":
        for value in (h.fleet.states["SYN-S7"].battery, h.fleet.states["SYN-S7"].position):
            value.monotonic_at -= 3600.0
    async with _api(h) as client:
        refused = await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                    json={"drone_id": "SYN-S7"})
    assert refused.status_code == 409
    blockers = refused.json()["error"]["details"]["blockers"]
    if case == "stale":  # an old sample is never a current value
        assert any(b.startswith("BATTERY_") and b.endswith(("_STALE", "_UNKNOWN"))
                   for b in blockers), blockers
    else:
        expected = {"other_mission": "MEMBER", "missing_evidence": "SEARCH_"}[case]
        assert any(expected in b for b in blockers), blockers
    assert await _open_rows(h, s1) == []


async def test_api_requests_never_move_held_or_flying_work(h) -> None:
    mid, (s1, s2) = await _scouts_mission(h, state=MissionState.PRECHECK)
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    tasks = {t.sector_id: t for t in await _tasks(h, mid)}
    other = h.fleet.drone_id_for_uuid(tasks[s2].assigned_drone_uuid)
    async with _api(h) as client:
        moved = await client.post(f"/missions/{mid}/sectors/{s1}/assign",
                                  json={"drone_id": other})
        released = await client.post(f"/missions/{mid}/sectors/{s1}/release")
    assert moved.status_code == 409 and moved.json()["error"]["code"] == "TASK_NOT_REQUESTABLE"
    assert released.status_code == 409
    assert released.json()["error"]["code"] == "ORCHESTRATION_OWNS_SECTOR"
    after = {t.sector_id: t for t in await _tasks(h, mid)}
    assert after[s1].assigned_drone_uuid == tasks[s1].assigned_drone_uuid
    assert len(await _open_rows(h, s1)) == 1


async def test_api_request_for_waiting_work_goes_through_d2(h) -> None:
    """A PENDING task may be requested for an aircraft only if D2 agrees; an
    aircraft already holding a task is refused."""
    mid, (s1, s2) = await _scouts_mission(h, state=MissionState.PRECHECK, sectors=2)
    h.fleet.states["SYN-S2"].battery.set(Battery(remaining_percent=5.0, voltage_v=None,
                                                 current_a=None))
    await _prepare(h, mid)  # SYN-S1 takes one sector, the other waits
    waiting = next(t for t in await _tasks(h, mid) if t.state is TaskState.PENDING)
    async with _api(h) as client:
        busy = await client.post(f"/missions/{mid}/sectors/{waiting.sector_id}/assign",
                                 json={"drone_id": "SYN-S1"})
        assert busy.status_code == 409
        assert "AIRCRAFT_COMMITTED" in busy.json()["error"]["details"]["blockers"]
        h.fleet.states["SYN-S2"].battery.set(Battery(remaining_percent=90.0, voltage_v=None,
                                                     current_a=None))
        ok = await client.post(f"/missions/{mid}/sectors/{waiting.sector_id}/assign",
                               json={"drone_id": "SYN-S2"})
    assert ok.status_code == 200, ok.text
    task = next(t for t in await _tasks(h, mid) if t.id == waiting.id)
    assert task.state is TaskState.ASSIGNED and task.assigned_drone_uuid == h.fleet.uuids["SYN-S2"]
    assert [r.drone_uuid for r in await _open_rows(h, waiting.sector_id)] == [
        h.fleet.uuids["SYN-S2"]]


async def test_api_plan_clear_cancels_open_tasks_with_history(h) -> None:
    mid, (s1, s2) = await _scouts_mission(h, state=MissionState.PRECHECK)
    await _prepare(h, mid)
    task_ids = {t.id for t in await _tasks(h, mid)}
    await _set_mission_state(h, mid, MissionState.READY)  # e.g. left over by an old start
    async with _api(h) as client:
        cleared = await client.delete(f"/missions/{mid}/sectors")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["detail"]["tasks_cancelled"] == 2
    tasks = await _tasks(h, mid)
    assert {t.id for t in tasks} == task_ids, "task records outlive the sectors"
    assert {t.state for t in tasks} == {TaskState.CANCELLED}
    assert {t.sector_id for t in tasks} == {None}
    assert await _sectors(h, mid) == {}
    cancelled = await _decisions(h, mid, "TASK_CANCELLED")
    assert {d["sector_code"] for d in cancelled} == {"S1", "S2"}


async def test_auto_assign_refuses_once_orchestration_owns_the_plan(h) -> None:
    mid, _ = await _scouts_mission(h, state=MissionState.PRECHECK)
    await _prepare(h, mid)
    with pytest.raises(ConflictError) as err:
        async with h.factory() as s, s.begin():
            await h.search.auto_assign(s, await s.get(Mission, mid))
    assert err.value.code == "ORCHESTRATION_ACTIVE"


# ---------------------------------------------------------------------------
# D-1: queueing with mixed roles
# ---------------------------------------------------------------------------
async def test_one_scout_two_sectors_and_a_delivery_aircraft_queue_not_fail(h) -> None:
    """The review reproduction: S2 must wait for the scout, never fail."""
    mid, (s1,) = await _scouts_mission(h, state=MissionState.PRECHECK, sectors=1,
                                       delivery=True)
    async with h.factory() as s, s.begin():
        s2 = (await _sector(s, await s.get(Mission, mid), "S2", offset=0.001)).id
    summary = await _prepare(h, mid)
    assert len(summary.assigned) == 1 and summary.waiting == ["S2"] and summary.blocked == []
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    for _ in range(6):
        await h.orch.reconcile(mid)
    waiting = next(t for t in await _tasks(h, mid) if t.sector_id == s2)
    assert waiting.state is TaskState.PENDING and waiting.attempt == 0
    assert await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED") == []
    # The scout finishes S1; S2 goes to it -- never to the delivery aircraft.
    await _sector_step(h, s1, lambda s, sec: h.search.mark_started(s, sec, "SYN-S1"))
    await _sector_step(h, s1, lambda s, sec: h.search._transition(s, sec,
                                                                  SectorState.COMPLETED))
    await h.orch.reconcile(mid)
    await h.orch.reconcile(mid)
    second = next(t for t in await _tasks(h, mid) if t.sector_id == s2)
    assert second.state is TaskState.ASSIGNED
    assert second.assigned_drone_uuid == h.fleet.uuids["SYN-S1"]


# ---------------------------------------------------------------------------
# D-3: durable start protocol
# ---------------------------------------------------------------------------
async def test_start_persists_intent_before_every_command_and_completes(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands()
    seen: list[tuple[str, str | None, int]] = []

    async def check_intent(drone_id, command_type, key):
        # A separate connection: only committed rows are visible.
        async with h.factory() as s:
            step = (await s.execute(select(MissionExecutionStep).where(
                MissionExecutionStep.idempotency_key == key))).scalars().first()
            tasks = (await s.execute(select(func.count()).select_from(MissionTask).where(
                MissionTask.mission_id == mid))).scalar()
        seen.append((key, str(step.state) if step else None, tasks))

    commands.on_send = check_intent
    result, _ = await _start(h, _manager(h, commands), mid)
    assert all(state == "DISPATCHING" for _, state, _ in seen), seen
    assert all(tasks == 2 for _, _, tasks in seen), "orchestration committed before sending"
    sent_types = [c for _, c, _ in commands.sent]
    # Stage 1A: one aircraft at a time through the shared launch area -- each
    # arms, climbs and starts its search before the next one arms.
    assert sent_types == ["UPLOAD_GEOFENCE"] * 2 + ["UPLOAD_MISSION"] * 2 + \
        ["ARM", "TAKEOFF", "START_MISSION"] * 2
    assert sorted(commands.readbacks) == ["SYN-S1", "SYN-S2"], "each started plan read back"
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.COMPLETED
    assert {s.state for s in await _steps(h, mid)} == {ExecutionStepState.ACKNOWLEDGED}
    assert result.mission_state is MissionState.SEARCHING
    async with h.factory() as s:
        assert (await s.get(Mission, mid)).state is MissionState.SEARCHING


async def test_a_start_whose_plan_cannot_be_read_back_is_uncertain(hj) -> None:
    """M-3 on the one-click start: one scout's plan reads back changed."""
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands({"VERIFY_PLAN": "changed:SYN-S2"})
    result, _ = await _start(h, _manager(h, commands), mid)

    assert sorted(commands.readbacks) == ["SYN-S1", "SYN-S2"]
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.UNCERTAIN, "never COMPLETED over an unknown plan"
    assert result.mission_state is MissionState.SEARCHING, "SYN-S1 is searching"
    assert "SYN-S2" in result.detail and "could not be read back" in result.detail
    sectors = await _sectors(h, mid)
    assert sorted(str(x.state) for x in sectors.values()).count("IN_PROGRESS") == 1, \
        "only the verified scout's sector counts as being searched"
    async with h.factory() as s:
        assert await h.journal.uncertain(s, mid), "further dispatch waits for the operator"


async def test_a_start_with_no_plan_confirmed_is_held_for_the_operator(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands({"VERIFY_PLAN": "changed"})
    result, _ = await _start(h, _manager(h, commands), mid)

    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.UNCERTAIN
    assert result.mission_state is MissionState.TAKEOFF, "not SEARCHING on unknown plans"
    assert "no scout's plan was confirmed" in result.detail
    assert all(str(x.state) != "IN_PROGRESS" for x in (await _sectors(h, mid)).values())


async def test_ground_stop_cancels_tasks_and_frees_aircraft(hj) -> None:
    h = _with_events(hj)
    mid, (s1, s2) = await _scouts_mission(h)
    commands = _SyntheticCommands({"UPLOAD_GEOFENCE": "reject"})
    result, _ = await _start(h, _manager(h, commands), mid)
    assert "Nothing was armed" in result.detail
    assert [c for _, c, _ in commands.sent] == ["UPLOAD_GEOFENCE"] * 2
    async with h.factory() as s:
        assert (await s.get(Mission, mid)).state is MissionState.READY
        held = (await s.execute(select(func.count()).select_from(MissionTask).where(
            MissionTask.state.in_((TaskState.ASSIGNED, TaskState.IN_PROGRESS))))).scalar()
    assert held == 0, "no task keeps holding an aircraft after a ground stop"
    assert {t.state for t in await _tasks(h, mid)} == {TaskState.CANCELLED}
    assert {x.state for x in (await _sectors(h, mid)).values()} == {SectorState.UNASSIGNED}
    assert await _open_rows(h, s1) == [] and await _open_rows(h, s2) == []
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.STOPPED
    # A later start creates fresh work.
    await _start(h, _manager(h, _SyntheticCommands()), mid)
    assert len([t for t in await _tasks(h, mid) if t.state is not TaskState.CANCELLED]) == 2


async def test_failure_at_the_intent_checkpoint_sends_nothing(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands()
    manager = _manager(h, commands)

    async def failing_commit(session):
        raise DBAPIError("COMMIT", None, Exception("synthetic commit failure"))

    manager._checkpoint = failing_commit  # type: ignore[method-assign]
    with pytest.raises(DBAPIError):
        await _start(h, manager, mid)
    assert commands.sent == [], "nothing is sent unless its intent is committed"
    assert await _executions(h, mid) == [] and await _tasks(h, mid) == []
    async with h.factory() as s:
        assert (await s.get(Mission, mid)).state is MissionState.READY


async def test_failure_after_dispatch_is_uncertain_never_a_fake_rollback(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands()
    manager = _manager(h, commands)
    real_checkpoint = manager._checkpoint
    calls = {"n": 0}

    async def flaky_commit(session):
        calls["n"] += 1
        if calls["n"] == 2:  # the commit that would persist the fence outcomes
            raise DBAPIError("COMMIT", None, Exception("synthetic commit failure"))
        await real_checkpoint(session)

    manager._checkpoint = flaky_commit  # type: ignore[method-assign]
    with pytest.raises(ExecutionStateUncertainError) as err:
        await _start(h, manager, mid)
    assert err.value.details["phase"] == "GEOFENCE_UPLOAD"
    assert [c for _, c, _ in commands.sent] == ["UPLOAD_GEOFENCE"] * 2, "sent once, no more"
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.DISPATCHING, "intent stays on record"
    assert {s.state for s in await _steps(h, mid)} == {ExecutionStepState.DISPATCHING}
    # The mission is not started again while that outcome is unknown.
    with pytest.raises(ConflictError) as again:
        await _start(h, _manager(h, _SyntheticCommands()), mid)
    assert again.value.code == "EXECUTION_IN_PROGRESS"
    assert await h.orch.reconcile(mid) is not None
    assert len(await _tasks(h, mid)) == 2, "reconcile leaves an active execution alone"


async def test_restart_recovery_marks_uncertain_and_reconciles_from_command_records(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands()
    manager = _manager(h, commands)
    real_checkpoint = manager._checkpoint
    calls = {"n": 0}

    async def flaky_commit(session):
        calls["n"] += 1
        if calls["n"] == 2:
            raise DBAPIError("COMMIT", None, Exception("synthetic commit failure"))
        await real_checkpoint(session)

    manager._checkpoint = flaky_commit  # type: ignore[method-assign]
    with pytest.raises(ExecutionStateUncertainError):
        await _start(h, manager, mid)
    keys = [k for _, _, k in commands.sent]
    # What the real command service would have persisted: one record
    # acknowledged, the other with no known outcome.
    async with h.factory() as s, s.begin():
        for key, state in zip(keys, (CommandState.ACKNOWLEDGED, CommandState.UNKNOWN),
                              strict=True):
            s.add(DroneCommand(drone_uuid=h.fleet.uuids["SYN-S1"], mission_id=mid,
                               command_type=CommandType.UPLOAD_GEOFENCE, state=state,
                               idempotency_key=key, requested_at=datetime.now(UTC)))
    async with h.factory() as s, s.begin():  # "process restart"
        interrupted = await h.journal.recover(s)
        assert len(interrupted) == 1
        counts = await h.journal.reconcile_uncertain(s, interrupted[0])
    assert counts == {"resolved": 1, "still_uncertain": 1}
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.UNCERTAIN
    assert sorted(str(s.state) for s in await _steps(h, mid)) == ["ACKNOWLEDGED", "UNCERTAIN"]
    flagged = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
               if d["evidence"]["code"] == "EXECUTION_INTERRUPTED"]
    assert len(flagged) == 1
    async with h.factory() as s, s.begin():
        assert await h.journal.recover(s) == [], "recovery is idempotent"
    with pytest.raises(ConflictError) as again:
        await _start(h, _manager(h, _SyntheticCommands()), mid)
    assert again.value.code == "EXECUTION_UNCERTAIN", "never re-sent over an unknown outcome"


async def test_transport_error_after_transmission_is_recorded_uncertain(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands({"UPLOAD_GEOFENCE": "raise"})
    result, _ = await _start(h, _manager(h, commands), mid)
    (execution,) = await _executions(h, mid)
    assert execution.state is ExecutionState.UNCERTAIN, "not STOPPED: the outcome is unknown"
    assert {s.state for s in await _steps(h, mid)} == {ExecutionStepState.UNCERTAIN}
    assert result.mission_state is MissionState.READY


async def test_finish_commit_failure_is_reported_uncertain(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    commands = _SyntheticCommands()
    manager = _manager(h, commands)
    real_checkpoint = manager._checkpoint
    # Two shared upload phases, then ARM, TAKEOFF and START for each of the two
    # scouts in turn (Stage 1A); intent + outcome each, then finish.
    total = 2 * (2 + 3 * 2) + 1

    calls = {"n": 0}

    async def flaky_commit(session):
        calls["n"] += 1
        if calls["n"] == total:
            raise DBAPIError("COMMIT", None, Exception("synthetic commit failure"))
        await real_checkpoint(session)

    manager._checkpoint = flaky_commit  # type: ignore[method-assign]
    with pytest.raises(ExecutionStateUncertainError) as err:
        await _start(h, manager, mid)
    assert err.value.details["phase"] == "FINISH"
    (execution,) = await _executions(h, mid)
    assert execution.state is not ExecutionState.COMPLETED, "success never reported unpersisted"


async def test_concurrent_starts_dispatch_once(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    first, second = _SyntheticCommands(), _SyntheticCommands()
    outcomes = await asyncio.gather(_start(h, _manager(h, first), mid),
                                    _start(h, _manager(h, second), mid),
                                    return_exceptions=True)
    errors = [o for o in outcomes if isinstance(o, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], GCSError), outcomes
    keys = [k for _, _, k in first.sent + second.sent]
    assert len(keys) == len(set(keys)) == 10, "every command dispatched exactly once"
    assert len(await _executions(h, mid)) == 1
    assert len([t for t in await _tasks(h, mid)]) == 2


async def test_duplicate_intent_for_one_command_is_refused(hj) -> None:
    h = _with_events(hj)
    mid, _ = await _scouts_mission(h)
    async with h.factory() as s, s.begin():
        execution = await h.journal.begin(s, mid, None)
        await h.journal.dispatching(s, execution, [StepSpec("ARM", "SYN-S1", "ARM", "k-1")])
    with pytest.raises(DBAPIError):
        async with h.factory() as s, s.begin():
            execution = await s.get(MissionExecution, execution.id)
            await h.journal.dispatching(s, execution, [StepSpec("ARM", "SYN-S1", "ARM",
                                                                "k-1")])
    with pytest.raises(ConflictError):
        async with h.factory() as s, s.begin():
            await h.journal.begin(s, mid, None)


# ---------------------------------------------------------------------------
# reliability findings 4, 5, 9 and multi-mission independence
# ---------------------------------------------------------------------------
async def test_missions_reconcile_independently(engine) -> None:
    journal = ExecutionJournal(None, provenance=Provenance.TEST)
    h = _build(engine, journal=journal)
    journal._events = h.events
    async with h.factory() as s, s.begin():
        m1 = await _mission(s)
        m2 = await _mission(s, name="SYNTHETIC — INTEGRATION 2")
        await _drone(h, s, "SYN-S1", member_of=[m1])
        await _drone(h, s, "SYN-S2", member_of=[m2])
        a = await _sector(s, m1, "A1")
        b = await _sector(s, m2, "B1", offset=0.002)
        ids, a_id, b_id = (m1.id, m2.id), a.id, b.id
    for mid in ids:
        await _prepare(h, mid)
        await _set_mission_state(h, mid, MissionState.SEARCHING)
    async with h.factory() as s, s.begin():  # mission 1 is mid-start in another process
        await journal.begin(s, ids[0], None)
    await _sector_step(h, a_id, lambda s, sec: h.search.mark_started(s, sec, "SYN-S1"))
    await _sector_step(h, b_id, lambda s, sec: h.search.mark_started(s, sec, "SYN-S2"))
    async with h.factory() as holder, holder.begin():  # and mission 1's row is locked
        await holder.execute(select(Mission).where(Mission.id == ids[0]).with_for_update())
        assert await h.orch.reconcile(ids[0]) is None
        summary = await h.orch.reconcile(ids[1])
    assert summary is not None and summary.followed == 1
    assert next(t for t in await _tasks(h, ids[1])).state is TaskState.IN_PROGRESS
    assert next(t for t in await _tasks(h, ids[0])).state is TaskState.ASSIGNED
    summary = await h.orch.reconcile(ids[0])
    assert summary is not None and not summary.changed, "skipped while its start is active"


async def test_a_locked_aircraft_row_does_not_stall_the_pass(engine) -> None:
    h = _build(engine, lock_timeout_ms=300)
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m], battery=5.0)
        await _sector(s, m, "S1")
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    h.fleet.states["SYN-S1"].battery.set(Battery(remaining_percent=90.0, voltage_v=None,
                                                 current_a=None))
    from app.models.drone import Drone

    async with h.factory() as holder, holder.begin():
        await holder.execute(select(Drone).where(Drone.drone_id == "SYN-S1").with_for_update())
        started = time.monotonic()
        summary = await h.orch.reconcile(mid)
        elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"the pass waited {elapsed:.1f} s on one row"
    assert summary is not None and any("assigning S1" in f for f in summary.step_failures)
    await h.orch.reconcile(mid)  # the lock is gone: the work proceeds
    assert (await _tasks(h, mid))[0].state is TaskState.ASSIGNED


async def test_unavailable_owner_releases_the_work_once(engine) -> None:
    # Stage D4 decision 2 replaced the D3 behaviour ("held until a verified
    # handover"): confirmed loss releases the work at once, recorded once.
    states = {"SYN-S1": "AVAILABLE"}
    h = _build(engine, availability=lambda d: states.get(d, "AVAILABLE"))
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        sid = (await _sector(s, m, "S1")).id
        mid = m.id
    await _prepare(h, mid)
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    await _sector_step(h, sid, lambda s, sec: h.search.mark_started(s, sec, "SYN-S1"))
    await h.orch.reconcile(mid)
    assert await _decisions(h, mid, "AIRCRAFT_UNAVAILABLE") == []
    states["SYN-S1"] = "UNAVAILABLE"
    for _ in range(3):
        await h.orch.reconcile(mid)
    unavailable = await _decisions(h, mid, "AIRCRAFT_UNAVAILABLE")
    assert len(unavailable) == 1 and unavailable[0]["drone_id"] == "SYN-S1"
    assert unavailable[0]["evidence"]["code"] == "TASK_RELEASED"
    task = (await _tasks(h, mid))[0]
    assert task.state is TaskState.REASSIGNED and task.assigned_drone_uuid is None
    # No airspace evidence source in this harness: re-allocation waits, once.
    waits = [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
             if d["evidence"]["code"] == "AIRSPACE_NOT_CLEAR"]
    assert len(waits) == 1


async def test_mid_transaction_database_failure_rolls_back_one_step_only(h, monkeypatch) -> None:
    async with h.factory() as s, s.begin():
        m = await _mission(s)
        await _drone(h, s, "SYN-S1", member_of=[m])
        await _drone(h, s, "SYN-S2", member_of=[m], position=(10.0021, 70.0))
        await _sector(s, m, "S1")
        await _sector(s, m, "S2", offset=0.001)
        mid = m.id
    real_assign = h.search.assign
    failures = {"n": 0}

    async def failing(session, sector, drone_id, principal=None, **kwargs):
        if sector.sector_code == "S1" and failures["n"] == 0:
            failures["n"] += 1
            # A real statement error inside the step's savepoint.
            await session.execute(text("SELECT 1 / 0"))
        return await real_assign(session, sector, drone_id, principal, **kwargs)

    monkeypatch.setattr(h.search, "assign", failing)
    summary = await _prepare(h, mid)
    tasks = {(await _sectors(h, mid))[c].id: c for c in ("S1", "S2")}
    by_code = {tasks[t.sector_id]: t for t in await _tasks(h, mid)}
    assert any("assigning S1" in f for f in summary.step_failures)
    assert by_code["S1"].state is TaskState.PENDING and by_code["S2"].state is TaskState.ASSIGNED
    sectors = await _sectors(h, mid)
    assert sectors["S1"].state is SectorState.UNASSIGNED, "task and sector rolled back together"
    await _set_mission_state(h, mid, MissionState.SEARCHING)
    for _ in range(3):
        await h.orch.reconcile(mid)
    by_code = {tasks[t.sector_id]: t for t in await _tasks(h, mid)}
    assert by_code["S1"].state is TaskState.ASSIGNED, "retried on the next pass"
    failed = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
              if d["outcome"] == "FAILED"]
    assert len(failed) == 1, "recorded once"
    assert by_code["S1"].assigned_drone_uuid is not None


# ---------------------------------------------------------------------------
# remediation R-2: one mission's error never stops the loop for the others
# ---------------------------------------------------------------------------
async def _until(predicate, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_the_background_loop_isolates_a_failing_mission(engine) -> None:
    """Drives the real loop (not reconcile directly): a recurring non-database
    error in the mission passed first must not stop the second mission being
    reconciled; the failing one is reported once per failure streak."""
    h = _build(engine)
    async with h.factory() as s, s.begin():
        m1 = await _mission(s)
        m2 = await _mission(s, name="SYNTHETIC — INTEGRATION 2")
        await _drone(h, s, "SYN-S1", member_of=[m1])
        await _drone(h, s, "SYN-S2", member_of=[m2])
        a = await _sector(s, m1, "A1")
        b = await _sector(s, m2, "B1", offset=0.002)
        sector_of = {m1.id: (a.id, "SYN-S1"), m2.id: (b.id, "SYN-S2")}
    for mid, (sector_id, drone) in sector_of.items():
        await _prepare(h, mid)
        await _set_mission_state(h, mid, MissionState.SEARCHING)
        await _sector_step(h, sector_id,
                           lambda s, sec, d=drone: h.search.mark_started(s, sec, d))
    failing, healthy = sorted(sector_of, key=str)  # the failing one is passed first
    broken = {"on": True}
    original = h.orch._reconcile_locked

    async def faulty(session, mission):
        if broken["on"] and mission.id == failing:
            raise TypeError("SYNTHETIC fault injected by the test")
        return await original(session, mission)

    h.orch._reconcile_locked = faulty  # type: ignore[method-assign]
    h.orch._interval_s = 0.05

    async def in_progress(mid):
        return (await _tasks(h, mid))[0].state is TaskState.IN_PROGRESS

    async def failures():
        return [d for d in await _decisions(h, failing, "MISSION_RECOVERY_REQUIRED")
                if d["evidence"].get("code") == "ORCHESTRATION_PASS_FAILED"]

    await h.orch.start()
    try:
        assert await _until(lambda: in_progress(healthy)), \
            "the healthy mission was never reconciled while the other one kept failing"
        await asyncio.sleep(0.5)  # several more failing passes
        assert not await in_progress(failing)
        assert len(await failures()) == 1, "reported once per failure streak, not per pass"
        assert not [d for d in await _decisions(h, healthy, "MISSION_RECOVERY_REQUIRED")
                    if d["evidence"].get("code") == "ORCHESTRATION_PASS_FAILED"]

        broken["on"] = False  # the fault clears: the mission is handled again
        assert await _until(lambda: in_progress(failing))
        assert failing not in h.orch._pass_failures

        await asyncio.sleep(0.05)
        broken["on"] = True  # a new streak is reported again
        h.orch._dirty.add(failing)
        h.orch._wake.set()
        assert await _until(lambda: _has(failures, 2))
    finally:
        await h.orch.stop()


async def _has(fetch, n: int) -> bool:
    return len(await fetch()) >= n


# ---------------------------------------------------------------------------
# remediation M-2 (W-7): a slow dispatch never stalls the other missions
# ---------------------------------------------------------------------------
async def test_a_slow_dispatch_holds_up_only_its_own_mission(engine) -> None:
    h = _build(engine)
    async with h.factory() as s, s.begin():
        m1 = await _mission(s)
        m2 = await _mission(s, name="SYNTHETIC — INTEGRATION 2")
        await _drone(h, s, "SYN-S1", member_of=[m1])
        await _drone(h, s, "SYN-S2", member_of=[m2])
        a = await _sector(s, m1, "A1")
        b = await _sector(s, m2, "B1", offset=0.002)
        sector_of = {m1.id: (a.id, "SYN-S1"), m2.id: (b.id, "SYN-S2")}
    for mid in sector_of:
        await _prepare(h, mid)
        await _set_mission_state(h, mid, MissionState.SEARCHING)
    slow, other = sorted(sector_of, key=str)   # the slow one is passed first
    release = asyncio.Event()
    dispatched: list[Any] = []
    reconciled: list[Any] = []
    original = h.orch.reconcile

    async def counting_reconcile(mission_id):
        reconciled.append(mission_id)
        return await original(mission_id)

    async def fake_dispatch(mission_id):
        dispatched.append(mission_id)
        if mission_id == slow:
            await release.wait()                  # an upload that takes its time
        return []

    h.orch.reconcile = counting_reconcile  # type: ignore[method-assign]
    h.orch.dispatch_pending = fake_dispatch  # type: ignore[method-assign]
    h.orch._missions = object()               # dispatch enabled
    h.orch._interval_s = 0.05
    await h.orch.start()
    try:
        assert await _until(lambda: _count_at_least(reconciled, other, 5)), \
            "the other mission kept being reconciled during the slow dispatch"
        assert reconciled.count(slow) == 1, "the slow mission waits for its own dispatch"
        assert dispatched.count(slow) == 1, "never a second dispatch while one runs"
        release.set()
        assert await _until(lambda: _count_at_least(reconciled, slow, 2)), \
            "once its dispatch ends the mission is passed again"
    finally:
        release.set()
        await h.orch.stop()


async def _count_at_least(items: list[Any], value: Any, n: int) -> bool:
    return items.count(value) >= n

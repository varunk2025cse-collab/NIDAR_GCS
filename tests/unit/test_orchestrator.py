"""Stage D phase D3: live orchestrator rules, couplings and start wiring.

No database, no links, no Settings() (so no .env is read). Database-backed
behaviour is covered in tests/integration/test_orchestrator_lifecycle.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import ReassignmentConfig
from app.core.energy import EnergyModelConfig
from app.core.enums import (
    TASK_HOLDING_STATES,
    TASK_TERMINAL_STATES,
    TASK_TRANSITIONS,
    MissionState,
    SectorState,
    TaskState,
)
from app.core.exceptions import ExecutionAuthorizationError, GCSError, PreflightFailedError
from app.realtime.event_bus import Event, EventBus, EventType
from app.services import task_dispatcher as dispatcher_module
from app.services.orchestrator import (
    AllocationVerdict,
    FollowKind,
    MissionOrchestrator,
    OwnershipOutcome,
    assess_allocation,
    follow_sector,
)
from app.services.sector_reassignment import Proposal, ProposalState, SectorReassignmentService
from app.services.task_service import sector_state_agrees

A, B = uuid.uuid4(), uuid.uuid4()
SECTOR_ID = str(uuid.uuid4())
T, S = TaskState, SectorState


# ---------------------------------------------------------------------------
# follow rule: tasks follow sector evidence
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("task", "sector", "path"), [
    (T.ASSIGNED, S.ASSIGNED, ()),
    (T.ASSIGNED, S.IN_PROGRESS, (T.IN_PROGRESS,)),
    (T.ASSIGNED, S.COMPLETED, (T.IN_PROGRESS, T.COMPLETED)),
    (T.IN_PROGRESS, S.IN_PROGRESS, ()),
    (T.IN_PROGRESS, S.COMPLETED, (T.COMPLETED,)),
    (T.IN_PROGRESS, S.BLOCKED, (T.BLOCKED,)),
    (T.ASSIGNED, S.ABORTED, (T.CANCELLED,)),
])
def test_held_task_follows_its_own_sector(task, sector, path) -> None:
    step = follow_sector(task, A, sector, A if sector is not S.BLOCKED else None)
    assert step.path == path
    assert step.kind is (FollowKind.NONE if not path else FollowKind.ADVANCE)


def test_released_sector_reassigns_the_task_and_keeps_the_work() -> None:
    step = follow_sector(T.IN_PROGRESS, A, S.UNASSIGNED, None)
    assert step.kind is FollowKind.ADVANCE and step.path == (T.REASSIGNED,)


def test_owner_changed_outside_the_task_service_is_reported_never_adopted() -> None:
    """D-2: only record_handover (task service + D2) moves ownership; a sector
    owner that differs from the task's is a contradiction, not a handover."""
    for task_state in (T.ASSIGNED, T.IN_PROGRESS):
        step = follow_sector(task_state, A, S.IN_PROGRESS, B)
        assert step.kind is FollowKind.INCONSISTENT and step.path == ()
        assert "outside the task service" in step.reason
    for task_state in (T.REASSIGNED, T.PENDING, T.ELIGIBILITY_CHECK):
        step = follow_sector(task_state, None, S.IN_PROGRESS, B)
        assert step.kind is FollowKind.INCONSISTENT and step.path == ()
    assert not hasattr(FollowKind, "ADOPT_OWNER")


def test_completion_is_only_reached_through_in_progress() -> None:
    for task_state in TaskState:
        for sector_owner in (A, B, None):
            step = follow_sector(task_state, A, S.COMPLETED, sector_owner)
            if T.COMPLETED in step.path:
                assert step.path[-2:] == (T.IN_PROGRESS, T.COMPLETED) or \
                    task_state is T.IN_PROGRESS, (task_state, step)


def test_contradictions_are_flagged_not_papered_over() -> None:
    assert follow_sector(T.IN_PROGRESS, A, S.ASSIGNED, A).kind is FollowKind.INCONSISTENT
    assert follow_sector(T.PENDING, None, S.IN_PROGRESS, A).kind is FollowKind.INCONSISTENT
    assert follow_sector(T.ASSIGNED, A, S.IN_PROGRESS, None).kind is FollowKind.INCONSISTENT


def test_terminal_tasks_never_move() -> None:
    for task_state, sector_state in itertools.product(TASK_TERMINAL_STATES, SectorState):
        assert follow_sector(task_state, A, sector_state, B).kind is FollowKind.NONE


def test_every_follow_path_is_legal_and_ends_in_agreement() -> None:
    """Exhaustive: whatever the evidence, the task never takes an illegal step,
    and after an ADVANCE it agrees with its sector (D1's mapping)."""
    for task_state, sector_state, owner in itertools.product(
            TaskState, SectorState, (A, B, None)):
        task_owner = A if task_state in TASK_HOLDING_STATES else None
        step = follow_sector(task_state, task_owner, sector_state, owner)
        current = task_state
        for nxt in step.path:
            assert nxt in TASK_TRANSITIONS[current], (task_state, sector_state, owner, step)
            current = nxt
        if step.kind is FollowKind.ADVANCE:
            assert sector_state_agrees(current, sector_state), (task_state, sector_state, step)


def _cand(aircraft_id: str, *blockers: str) -> Any:
    return SimpleNamespace(aircraft_id=aircraft_id, blockers=tuple(blockers))


DELIVERY_ONLY = ("SEARCH_SENSOR_NOT_CONFIGURED", "SEARCH_CAPABILITY_MISSING")


def test_busy_scout_plus_delivery_aircraft_waits() -> None:
    """D-1 reproduction: the delivery aircraft must not turn a wait into a block."""
    a = assess_allocation([_cand("SYN-S1", "AIRCRAFT_COMMITTED"),
                           _cand("SYN-D1", *DELIVERY_ONLY, "AIRCRAFT_COMMITTED")], None)
    assert a.verdict is AllocationVerdict.WAIT
    assert a.capable == ("SYN-S1",) and a.incapable == ("SYN-D1",)


@pytest.mark.parametrize("blockers", [
    ("BATTERY_BELOW_TASK_MINIMUM",), ("LINK_DOWN",), ("HEALTH_UNKNOWN",),
    ("FLIGHT_STATE_UNKNOWN",), ("GEOFENCE_STATUS_UNKNOWN",), ("COMMAND_IN_PROGRESS",),
    ("AIRCRAFT_COMMITTED", "BATTERY_CRITICAL"), ("IDENTITY_UNVERIFIED",),
])
def test_temporary_ineligibility_waits_never_blocks(blockers) -> None:
    a = assess_allocation([_cand("SYN-S1", *blockers), _cand("SYN-D1", *DELIVERY_ONLY)], None)
    assert a.verdict is AllocationVerdict.WAIT, blockers


def test_only_structurally_incapable_aircraft_block() -> None:
    a = assess_allocation([_cand("SYN-D1", *DELIVERY_ONLY),
                           _cand("SYN-X", "NOT_MISSION_MEMBER")], None)
    assert a.verdict is AllocationVerdict.NO_CAPABLE_AIRCRAFT and a.capable == ()
    assert assess_allocation([], None).verdict is AllocationVerdict.NO_CAPABLE_AIRCRAFT


def test_task_facts_block_regardless_of_aircraft() -> None:
    a = assess_allocation([_cand("SYN-S1", "SEARCH_ROUTE_MISSING")], None)
    assert a.verdict is AllocationVerdict.TASK_UNWORKABLE


def test_a_selection_is_assignable() -> None:
    a = assess_allocation([_cand("SYN-S1"), _cand("SYN-D1", *DELIVERY_ONLY)], "SYN-S1")
    assert a.verdict is AllocationVerdict.ASSIGNABLE


# ---------------------------------------------------------------------------
# loop lifecycle and bus hints
# ---------------------------------------------------------------------------
@contextlib.asynccontextmanager
async def _no_database():
    yield None


async def test_loop_reports_live_only_while_running_and_hints_mark_missions() -> None:
    bus = EventBus()
    orch = MissionOrchestrator(None, None, None, None, None, bus,
                               session_factory=_no_database, interval_s=0.05)
    orch.register()
    assert orch.running is False
    await orch.start()
    assert orch.running is True
    mission_id = uuid.uuid4()
    await orch._on_hint(Event(type=EventType.SEARCH_SECTOR_UPDATED, mission_id=str(mission_id)))
    await orch._on_hint(Event(type=EventType.SEARCH_SECTOR_UPDATED, mission_id="not-a-uuid"))
    await asyncio.sleep(0.15)
    assert orch.running is True, "a database outage does not stop the loop"
    await orch.stop()
    assert orch.running is False


async def test_reconcile_without_database_changes_nothing() -> None:
    orch = MissionOrchestrator(None, None, None, None, None, EventBus(),
                               session_factory=_no_database)
    assert await orch.reconcile(uuid.uuid4()) is None


async def test_prepare_refuses_outside_precheck() -> None:
    orch = MissionOrchestrator(None, None, None, None, None, EventBus())
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.SEARCHING)
    with pytest.raises(GCSError) as err:
        await orch.prepare_execution(None, mission)  # type: ignore[arg-type]
    assert err.value.code == "ORCHESTRATION_NOT_STARTABLE"


# ---------------------------------------------------------------------------
# MissionManager.start: the hook sits after the gate and preflight
# ---------------------------------------------------------------------------
class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def prepare_execution(self, session, mission) -> None:
        assert mission.state is MissionState.PRECHECK
        self.calls.append("prepare")


def _manager(*, authorised: bool, ready: bool, order: list[str]):
    from app.services.mission_manager import MissionManager

    def gate(command, mission_id):
        if not authorised:
            raise ExecutionAuthorizationError("refused in this build")

    commands = SimpleNamespace(require_execution_authorization=gate)
    manager = MissionManager(None, commands, None, None, None, None, None, None)  # type: ignore[arg-type]
    recorder = _Recorder()
    recorder.calls = order
    manager.orchestrator = recorder

    async def run_preflight(session, mission):
        order.append("preflight")
        return SimpleNamespace(ready=ready, as_dict=lambda: {}, blockers=[])

    async def transition(session, mission, to_state, **_):
        mission.state = to_state
        order.append(f"->{to_state}")

    async def mission_drone_ids(session, mission_id):
        return ["SYN-S1"]

    async def no_plans(*_a, **_k):
        return []

    async def checkpoint(session):
        order.append("commit")

    async def execute_one(drone_id, command_type, *_a, **_k):
        from app.services.mission_manager import DroneActionResult

        order.append(f"send:{command_type}")
        return DroneActionResult(drone_id, str(command_type), "REJECTED", False, False,
                                 "refused (synthetic)")  # stop on the ground

    async def release_after_ground_stop(session, mission, reason):
        order.append("release_tasks")

    manager._geofence = SimpleNamespace(upload_specs=lambda mission_id: [{"synthetic": 1}])
    manager.run_preflight = run_preflight  # type: ignore[method-assign]
    manager.transition = transition  # type: ignore[method-assign]
    manager.mission_drone_ids = mission_drone_ids  # type: ignore[method-assign]
    manager._prepare_search_plans = no_plans  # type: ignore[method-assign]
    manager._checkpoint = checkpoint  # type: ignore[method-assign]
    manager._execute_one = execute_one  # type: ignore[method-assign]
    recorder.release_after_ground_stop = release_after_ground_stop  # type: ignore[attr-defined]
    return manager


PRINCIPAL = SimpleNamespace(operator_id=uuid.uuid4())


async def test_start_runs_orchestration_after_preflight_before_any_upload() -> None:
    order: list[str] = []
    manager = _manager(authorised=True, ready=True, order=order)
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.DRAFT)
    result, _ = await manager.start(None, mission, PRINCIPAL)  # type: ignore[arg-type]
    # Orchestration and the intent are committed before the first command is
    # sent (D-3); a ground stop releases the tasks it created (finding 1).
    assert order == ["preflight", "->READY", "->PRECHECK", "prepare", "commit",
                     "send:UPLOAD_GEOFENCE", "commit", "->READY", "release_tasks", "commit"]
    assert mission.state is MissionState.READY and "Nothing was armed" in result.detail


async def test_start_refused_by_the_execution_gate_creates_no_tasks() -> None:
    order: list[str] = []
    manager = _manager(authorised=False, ready=True, order=order)
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.DRAFT)
    with pytest.raises(ExecutionAuthorizationError):
        await manager.start(None, mission, PRINCIPAL)  # type: ignore[arg-type]
    assert order == [] and mission.state is MissionState.DRAFT


async def test_failed_preflight_creates_no_tasks() -> None:
    order: list[str] = []
    manager = _manager(authorised=True, ready=False, order=order)
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.DRAFT)
    with pytest.raises(PreflightFailedError):
        await manager.start(None, mission, PRINCIPAL)  # type: ignore[arg-type]
    assert "prepare" not in order and mission.state is MissionState.READY


# ---------------------------------------------------------------------------
# coupling A: only detection-confirmed survivors start delivery work
# ---------------------------------------------------------------------------
def _dispatcher():
    d = dispatcher_module.TaskDispatcher(None, None, None, EventBus(), None)  # type: ignore[arg-type]
    d.enable_auto_dispatch(True)
    d.set_system_principal(PRINCIPAL)  # type: ignore[arg-type]
    return d


def _confirmed(source: str | None) -> Event:
    payload = {} if source is None else {"confirmation_source": source}
    return Event(type=EventType.SURVIVOR_CONFIRMED, mission_id=str(uuid.uuid4()),
                 survivor_id=str(uuid.uuid4()), payload=payload)


@pytest.mark.parametrize("source", ["OPERATOR", None, "SOMETHING_ELSE"])
async def test_operator_or_unknown_confirmation_never_dispatches(monkeypatch, source) -> None:
    opened: list[bool] = []

    @contextlib.asynccontextmanager
    async def scope():
        opened.append(True)
        yield None

    monkeypatch.setattr(dispatcher_module, "session_scope_optional", scope)
    await _dispatcher()._on_survivor_confirmed(_confirmed(source))
    assert opened == [], "the database is not even read for a non-detection confirmation"


async def test_detection_event_without_persisted_evidence_does_not_dispatch(monkeypatch) -> None:
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.SEARCHING)
    survivor = SimpleNamespace(id=uuid.uuid4(), survivor_code="SYN-1")

    class _Session:
        async def get(self, model, key):
            return survivor if model.__name__ == "Survivor" else mission

    @contextlib.asynccontextmanager
    async def scope():
        yield _Session()

    async def no_evidence(session, survivor_id, mission_id=None):
        return SimpleNamespace(valid=False, code="CONFIRMED_BY_OPERATOR")

    dispatched: list[Any] = []
    d = _dispatcher()

    async def dispatch(*args, **kwargs):
        dispatched.append(args)

    monkeypatch.setattr(dispatcher_module, "session_scope_optional", scope)
    monkeypatch.setattr(dispatcher_module, "detection_confirmed", no_evidence)
    monkeypatch.setattr(d, "dispatch_for_survivor", dispatch)
    await d._on_survivor_confirmed(_confirmed("DETECTION_EVIDENCE"))
    assert dispatched == [], "a bus payload alone is never evidence"


# ---------------------------------------------------------------------------
# coupling B: autonomous reassignment policy
# ---------------------------------------------------------------------------
class _Store:
    def __init__(self, members: set[str] | None = None) -> None:
        self.saved: dict[str, dict] = {}
        self.handovers: list[Any] = []
        self.members = members
        #: Fail the save of a proposal in these states (persistence failure).
        self.fail_states: set[str] = set()

    async def unfinished_sectors(self, drone_id):
        from app.services.sector_reassignment import SectorWork, WaypointWork

        if drone_id != "SYN-S1":
            return []
        wps = [WaypointWork(i, 10.0 + 0.0003 * i, 70.0, 30.0, 6.0, 2.0) for i in range(6)]
        return [SectorWork(SECTOR_ID, "S1", str(uuid.uuid4()), "SYN-S1", wps, 0.5,
                           datetime.now(UTC))]

    async def mission_member_ids(self, mission_id):
        return self.members

    async def mission_timing(self, mission_id):
        return datetime.now(UTC), 3600.0

    async def mission_state(self, mission_id):
        return "SEARCHING"

    async def save(self, proposal):
        from app.core.exceptions import PersistenceError

        if str(proposal.state) in self.fail_states:
            raise PersistenceError("synthetic persistence failure")
        self.saved[proposal.id] = proposal.as_dict()

    async def handover(self, proposal):
        self.handovers.append(proposal)


class _Commands:
    def __init__(self, authorised: bool) -> None:
        self.authorised = authorised
        self.executed: list[Any] = []

    def require_execution_authorization(self, command, mission_id):
        if not self.authorised:
            raise ExecutionAuthorizationError("execution is not enabled in this build")

    async def execute(self, **kwargs):
        self.executed.append(kwargs)
        raise AssertionError("no aircraft command may be sent")


def _check(accepted: bool, code: str = "ELIGIBLE"):
    calls: list[Any] = []

    async def check(mission_id, sector_ids, drone_id):
        calls.append((mission_id, sector_ids, drone_id))
        return OwnershipOutcome(accepted, code, "synthetic D2 verdict", drone_id)

    check.calls = calls  # type: ignore[attr-defined]
    return check


def _service(mode: str, *, checks: list[str], authorised: bool = False,
             members: set[str] | None = None):
    store, commands = _Store(members), _Commands(authorised)
    settings = SimpleNamespace(reassignment=ReassignmentConfig(mode=mode))
    svc = SectorReassignmentService(SimpleNamespace(states={}), commands, None, store,
                                    EventBus(), settings, EnergyModelConfig())  # type: ignore[arg-type]

    async def evaluate(proposal: Proposal, work) -> None:
        proposal.replacement_drone_id = "SYN-S2"
        proposal.checks = [{"code": f"C{i}", "status": s, "reason": "synthetic"}
                           for i, s in enumerate(checks)]
        proposal.state = ProposalState.PROPOSED

    svc._evaluate = evaluate  # type: ignore[method-assign]
    svc.system_principal = PRINCIPAL  # type: ignore[assignment]
    return svc, store, commands


def test_default_reassignment_mode_is_the_autonomous_policy() -> None:
    assert ReassignmentConfig().mode == "autonomous"


async def test_autonomous_policy_approves_all_pass_but_the_gate_still_refuses() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS", "PASS"])
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.decision == "AUTONOMOUS_POLICY"
    assert proposal.decided_by == "system (autonomous policy)"
    assert proposal.state is ProposalState.FAILED
    assert "execution not authorised" in proposal.detail
    assert "Unfinished work preserved; ownership unchanged" in proposal.detail
    assert commands.executed == [] and store.handovers == []
    assert [e["action"] for e in proposal.audit][-2:] == ["APPROVED", "FAILED"]


async def test_autonomous_policy_blocks_on_any_warning_instead_of_asking() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS", "WARN"])
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.BLOCKED
    assert "every check passes" in proposal.detail and "C1" in proposal.detail
    assert proposal.decided_by is None and commands.executed == []
    assert store.saved[proposal.id]["state"] == "BLOCKED"


async def test_propose_mode_still_waits_and_sends_nothing() -> None:
    svc, _, commands = _service("propose", checks=["PASS"])
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.PROPOSED
    assert commands.executed == []


async def test_reassignment_considers_only_mission_members() -> None:
    from app.core.config import DroneRole

    def scout(drone_id: str) -> Any:
        return SimpleNamespace(drone_id=drone_id, role=DroneRole.SCOUT, autopilot_config=None,
                               command_scope=None)

    store = _Store(members={"SYN-S1"})  # SYN-S2 is connected but not in this mission
    fleet = SimpleNamespace(states={"SYN-S1": scout("SYN-S1"), "SYN-S2": scout("SYN-S2")},
                            state=lambda d: scout(d))
    settings = SimpleNamespace(reassignment=ReassignmentConfig(mode="autonomous"))
    svc = SectorReassignmentService(fleet, _Commands(False), None, store, EventBus(), settings,
                                    EnergyModelConfig())  # type: ignore[arg-type]
    svc._geofence = SimpleNamespace(has_fences=lambda m: False)
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.BLOCKED
    assert proposal.replacement_drone_id is None and proposal.candidates == {}


# ---------------------------------------------------------------------------
# D-4: reassignment decisions must be persisted before any side effect
# ---------------------------------------------------------------------------
async def test_unpersisted_proposal_is_failed_and_never_executed() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS"], authorised=True)
    svc.handover_check = _check(True)
    store.fail_states = {"PROPOSED"}
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.FAILED
    assert proposal.detail.startswith("PERSISTENCE_FAILED")
    assert commands.executed == [] and store.handovers == []
    assert svc.handover_check.calls == []  # type: ignore[attr-defined]


async def test_unpersisted_approval_uploads_nothing() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS"], authorised=True)
    svc.handover_check = _check(True)
    store.fail_states = {"EXECUTING"}
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.FAILED
    assert "PERSISTENCE_FAILED" in proposal.detail and "Nothing was uploaded" in proposal.detail
    assert commands.executed == [], "no upload path is reachable after a failed save"
    assert store.saved[proposal.id]["state"] == "FAILED"


async def test_missing_d2_handover_check_fails_closed() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS"], authorised=True)
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.FAILED
    assert "no D2 handover check" in proposal.detail and commands.executed == []


async def test_d2_refusal_of_the_replacement_uploads_nothing() -> None:
    svc, store, commands = _service("autonomous", checks=["PASS"], authorised=True)
    svc.handover_check = _check(False, "AIRCRAFT_NOT_ELIGIBLE")
    proposal = await svc._propose("SYN-S1", "synthetic link loss")
    assert proposal is not None and proposal.state is ProposalState.FAILED
    assert "D2 refused SYN-S2" in proposal.detail and commands.executed == []


@contextlib.asynccontextmanager
async def _broken_session():
    class _Session:
        async def execute(self, *_a, **_k):
            raise RuntimeError("synthetic transaction failure")

    yield _Session()


async def test_db_store_save_raises_without_a_session_and_on_transaction_failure() -> None:
    from app.core.exceptions import PersistenceError
    from app.services.reassignment_store import DbReassignmentStore

    proposal = Proposal(id="p1", mission_id=str(uuid.uuid4()), failed_drone_id="SYN-S1",
                        trigger="synthetic", state=ProposalState.PROPOSED,
                        created_at=datetime.now(UTC))
    for factory in (_no_database, _broken_session):
        store = DbReassignmentStore(SimpleNamespace(), session_factory=factory)
        with pytest.raises(PersistenceError):
            await store.save(proposal)


async def test_db_store_handover_without_task_service_moves_nothing() -> None:
    from app.core.exceptions import HandoverRefusedError
    from app.services.reassignment_store import DbReassignmentStore

    store = DbReassignmentStore(SimpleNamespace(), session_factory=_no_database)
    proposal = Proposal(id="p2", mission_id=str(uuid.uuid4()), failed_drone_id="SYN-S1",
                        trigger="synthetic", state=ProposalState.AWAITING_HANDOVER,
                        created_at=datetime.now(UTC), replacement_drone_id="SYN-S2")
    with pytest.raises(HandoverRefusedError):
        await store.handover(proposal)


# ---------------------------------------------------------------------------
# remediation R-3 (W-4): a proposal held only by a timed airspace wait
# ---------------------------------------------------------------------------
_TIMED_WAIT = {"code": "FAILED_SCOUT_CLEAR", "status": "WARN", "reason": "timed",
               "observed": {"needed_s": 120.0}}


def _timed_service(mode: str, *, other: str = "PASS"):
    from app.services.sector_reassignment import FailedScout

    svc, store, commands = _service(mode, checks=[])
    calls = {"n": 0}
    lost = {"age": 10.0}

    async def evaluate(proposal: Proposal, work) -> None:
        calls["n"] += 1
        proposal.replacement_drone_id = "SYN-S2"
        airspace = (_TIMED_WAIT if calls["n"] == 1 else
                    {"code": "FAILED_SCOUT_CLEAR", "status": "PASS", "reason": "timed"})
        proposal.checks = [airspace, {"code": "OTHER", "status": other, "reason": "synthetic"}]
        proposal.state = ProposalState.PROPOSED

    svc._evaluate = evaluate  # type: ignore[method-assign]
    svc._failed_scout = lambda drone, trigger: FailedScout(  # type: ignore[method-assign]
        drone, trigger, in_air=True, flight_mode="RTL", fs_gcs_enable=None,
        fs_gcs_status=None, gcs_heartbeat_sent=False, contact_age_s=lost["age"],
        altitude_m=30.0, distance_home_m=60.0)   # needs 20 + 60 + 30 = 110 s
    return svc, store, commands, calls, lost


async def test_a_timed_airspace_wait_is_reassessed_once_the_time_has_passed() -> None:
    svc, store, commands, calls, lost = _timed_service("autonomous")
    proposal = await svc._propose("SYN-S1", "no telemetry for 21s")
    assert proposal is not None and proposal.state is ProposalState.BLOCKED
    await svc._recheck_airspace_waits()
    assert calls["n"] == 1, "not yet: the expected exit has not had time"
    lost["age"] = 111.0
    await svc._recheck_airspace_waits()
    assert calls["n"] == 2, "re-assessed in full"
    assert "AIRSPACE_CLEARED_BY_TIME" in [e["action"] for e in proposal.audit]
    assert proposal.decision == "AUTONOMOUS_POLICY", "the normal autonomy decision follows"
    assert proposal.state is ProposalState.FAILED and "execution not authorised" in proposal.detail
    assert commands.executed == [], "the execution gate still refuses"
    await svc._recheck_airspace_waits()
    assert calls["n"] == 2, "decided proposals are not re-assessed"


async def test_no_timed_reassessment_in_propose_mode_or_with_another_warning() -> None:
    for mode, other in (("propose", "PASS"), ("autonomous", "WARN")):
        svc, _, commands, calls, lost = _timed_service(mode, other=other)
        proposal = await svc._propose("SYN-S1", "no telemetry for 21s")
        lost["age"] = 1000.0
        await svc._recheck_airspace_waits()
        assert calls["n"] == 1, (mode, other)
        assert proposal is not None and proposal.decision == "PENDING" and commands.executed == []


async def test_an_unsaved_reassessment_is_not_acted_on() -> None:
    svc, store, commands, calls, lost = _timed_service("autonomous")
    proposal = await svc._propose("SYN-S1", "no telemetry for 21s")
    store.fail_states = {"PROPOSED"}
    lost["age"] = 111.0
    await svc._recheck_airspace_waits()
    assert calls["n"] == 2 and proposal is not None and proposal.decision == "PENDING"
    assert commands.executed == []

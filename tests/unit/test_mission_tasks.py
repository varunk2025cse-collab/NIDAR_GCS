"""Stage D phase D1: the orchestrator task model.

Covers the task transition table, its consistency with the sector state
machine, and TaskService (validation, ownership, retries, timeline and
decision records). No database and no aircraft: the session and the event
recorder are in-memory fakes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.enums import (
    SECTOR_STATES_FOR_TASK,
    SECTOR_TRANSITIONS,
    TASK_HOLDING_STATES,
    TASK_RETRY_TRANSITIONS,
    TASK_TERMINAL_STATES,
    TASK_TRANSITIONS,
    MissionState,
    SectorState,
    TaskState,
    TaskType,
)
from app.core.exceptions import ConflictError, InvalidStateTransitionError, ValidationError
from app.models.mission_task import MissionTask
from app.services.decision_log import (
    DECISION_EVENT,
    EMITTED_KINDS,
    FUTURE_KINDS,
    DecisionKind,
    Provenance,
)
from app.services.task_service import (
    BASE_PRIORITY,
    TASK_EVENT,
    TaskService,
    default_priority,
    sector_state_agrees,
    task_order_key,
)

MISSION = uuid.uuid4()


class _Events:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), **kwargs)

    def decisions(self) -> list[dict[str, Any]]:
        return [r["data"]["decision"] for r in self.rows if r["event_type"] == DECISION_EVENT]

    def task_events(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["event_type"] == TASK_EVENT]


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


def _sector(priority: int = 0, mission_id: uuid.UUID = MISSION) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), mission_id=mission_id, sector_code="S1",
                           priority=priority)


@pytest.fixture
def env():
    events = _Events()
    return TaskService(events, max_retries=2, provenance=Provenance.TEST), events, _Session()


async def _search_task(service, session, **kw):
    return await service.create(session, MISSION, TaskType.SEARCH_SECTOR,
                                reason="sector planned", sector=_sector(**kw))


async def _walk(service, session, task, *states, drone=None):
    for state in states:
        await service.transition(session, task, state, reason=f"to {state}",
                                 drone_uuid=drone if state is TaskState.ASSIGNED else None)


# ---------------------------------------------------------------------------
# transition table
# ---------------------------------------------------------------------------
def test_every_task_state_has_a_transition_entry() -> None:
    assert set(TASK_TRANSITIONS) == set(TaskState)
    assert set(SECTOR_STATES_FOR_TASK) == set(TaskState)


def test_terminal_states_have_no_exit_and_everything_else_can_be_cancelled() -> None:
    for state in TaskState:
        if state in TASK_TERMINAL_STATES:
            assert TASK_TRANSITIONS[state] == frozenset()
        else:
            assert TaskState.CANCELLED in TASK_TRANSITIONS[state], state


def test_every_state_is_reachable_from_pending() -> None:
    seen, frontier = {TaskState.PENDING}, [TaskState.PENDING]
    while frontier:
        for nxt in TASK_TRANSITIONS[frontier.pop()]:
            if nxt not in seen:
                seen.add(nxt)
                frontier.append(nxt)
    assert seen == set(TaskState)


def test_completed_only_from_in_progress_and_assignment_only_after_a_check() -> None:
    assert [s for s in TaskState if TaskState.COMPLETED in TASK_TRANSITIONS[s]] == [
        TaskState.IN_PROGRESS]
    # Nothing jumps from PENDING straight to an owner: eligibility comes first.
    assert TaskState.ASSIGNED not in TASK_TRANSITIONS[TaskState.PENDING]
    assert TASK_HOLDING_STATES == {TaskState.ASSIGNED, TaskState.IN_PROGRESS}
    for src, dst in TASK_RETRY_TRANSITIONS:
        assert dst in TASK_TRANSITIONS[src]


def test_task_states_do_not_reuse_mission_states_as_a_second_machine() -> None:
    # The task model sits under the mission: none of the mission-level phases
    # (takeoff, searching, RTL, abort...) appear as task states.
    assert not {str(s) for s in TaskState} & {str(s) for s in MissionState} - {
        "COMPLETED", "FAILED"}


@pytest.mark.parametrize(("src", "dst"), [
    (src, dst) for src, dsts in TASK_TRANSITIONS.items() for dst in dsts
])
def test_every_task_transition_has_a_legal_sector_counterpart(src, dst) -> None:
    """For each task move, every agreeing sector state can follow legally.

    "Legally" means: the sector stays where it is (already agrees) or makes
    one move allowed by SECTOR_TRANSITIONS. So the orchestrator can always
    keep the two in step without forcing the sector machine.
    """
    for sector_state in SECTOR_STATES_FOR_TASK[src]:
        options = {sector_state} | SECTOR_TRANSITIONS[sector_state]
        assert options & SECTOR_STATES_FOR_TASK[dst], (src, dst, sector_state)


def test_sector_state_agreement() -> None:
    assert sector_state_agrees(TaskState.IN_PROGRESS, SectorState.IN_PROGRESS)
    assert not sector_state_agrees(TaskState.IN_PROGRESS, SectorState.UNASSIGNED)
    assert sector_state_agrees(TaskState.CANCELLED, SectorState.UNASSIGNED)


# ---------------------------------------------------------------------------
# decision kinds
# ---------------------------------------------------------------------------
STAGE_D_KINDS = {
    "MISSION_SCHEDULED", "TASK_CREATED", "TASK_PRIORITISED",
    "AIRCRAFT_ELIGIBILITY_EVALUATED", "AIRCRAFT_SELECTED", "AIRCRAFT_REJECTED",
    "SECTOR_ASSIGNED", "SECTOR_REASSIGNED", "TASK_BLOCKED", "TASK_FAILED",
    "TASK_RETRIED", "AIRCRAFT_UNAVAILABLE", "MISSION_PROGRESS_UPDATED",
    "MISSION_RECOVERY_REQUIRED",
}


def test_stage_d_decision_kinds_exist() -> None:
    assert STAGE_D_KINDS <= {str(k) for k in DecisionKind}


def test_kinds_are_emitted_only_once_a_live_path_writes_them() -> None:
    # D3 connects the orchestrator to the mission lifecycle, so its kinds are
    # emitted. Progress reporting is phase D5: it must stay "not implemented".
    emitted = {str(k) for k in EMITTED_KINDS}
    assert STAGE_D_KINDS - {"MISSION_PROGRESS_UPDATED"} <= emitted
    assert "MISSION_PROGRESS_UPDATED" in {str(k) for k in FUTURE_KINDS}
    assert not emitted & {str(k) for k in FUTURE_KINDS}


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------
async def test_create_search_task_records_creation_and_priority(env) -> None:
    service, events, session = env
    task = await _search_task(service, session, priority=7)

    assert session.added == [task]
    assert task.state is TaskState.PENDING and task.attempt == 0
    assert task.priority == BASE_PRIORITY[TaskType.SEARCH_SECTOR] + 7
    kinds = [d["kind"] for d in events.decisions()]
    assert kinds == ["TASK_CREATED", "TASK_PRIORITISED"]
    assert all(d["task_id"] == str(task.id) for d in events.decisions())
    assert all(r["data"]["provenance"] == "TEST" for r in events.rows)
    assert events.decisions()[0]["sector_code"] == "S1"


def test_sector_priority_never_lifts_search_above_survivor_work() -> None:
    top_search, _ = default_priority(TaskType.SEARCH_SECTOR, sector_priority=10_000)
    assert top_search < BASE_PRIORITY[TaskType.VERIFY_DETECTION]
    low, _ = default_priority(TaskType.SEARCH_SECTOR, sector_priority=-50)
    assert low == BASE_PRIORITY[TaskType.SEARCH_SECTOR]
    assert BASE_PRIORITY[TaskType.RECOVER_AIRCRAFT] == max(BASE_PRIORITY.values())


@pytest.mark.parametrize(("task_type", "kwargs", "missing"), [
    (TaskType.SEARCH_SECTOR, {}, ["sector_id"]),
    (TaskType.VERIFY_DETECTION, {}, ["survivor_id"]),
    (TaskType.DELIVER_SURVIVOR_KIT, {}, ["survivor_id"]),
    (TaskType.RECOVER_AIRCRAFT, {}, ["subject_drone_uuid"]),
    (TaskType.REASSIGN_TASK, {"subject_drone_uuid": uuid.uuid4()}, ["parent_task_id"]),
])
async def test_create_refuses_a_task_without_its_reference(env, task_type, kwargs, missing):
    service, events, session = env
    with pytest.raises(ValidationError) as err:
        await service.create(session, MISSION, task_type, reason="x", **kwargs)
    assert err.value.details["missing"] == missing
    assert session.added == [] and events.rows == []


async def test_create_refuses_unrelated_references(env) -> None:
    service, _, session = env
    with pytest.raises(ValidationError) as err:
        await service.create(session, MISSION, TaskType.SEARCH_SECTOR, reason="x",
                             sector=_sector(), survivor_id=uuid.uuid4())
    assert err.value.details["unexpected"] == ["survivor_id"]


async def test_create_refuses_records_from_another_mission(env) -> None:
    service, _, session = env
    with pytest.raises(ValidationError):
        await service.create(session, MISSION, TaskType.SEARCH_SECTOR, reason="x",
                             sector=_sector(mission_id=uuid.uuid4()))


async def test_reassign_task_links_parent_and_lost_aircraft(env) -> None:
    service, _, session = env
    parent = await _search_task(service, session)
    lost = uuid.uuid4()
    child = await service.create(session, MISSION, TaskType.REASSIGN_TASK, reason="owner lost",
                                 parent_task=parent, subject_drone_uuid=lost,
                                 subject_drone_id="SYN-S1")
    assert child.parent_task_id == parent.id and child.subject_drone_uuid == lost
    assert child.priority == BASE_PRIORITY[TaskType.REASSIGN_TASK]


# ---------------------------------------------------------------------------
# transitions
# ---------------------------------------------------------------------------
async def test_illegal_transition_raises_and_changes_nothing(env) -> None:
    service, events, session = env
    task = await _search_task(service, session)
    before = len(events.rows)
    with pytest.raises(InvalidStateTransitionError):
        await service.transition(session, task, TaskState.COMPLETED, reason="skip ahead")
    assert task.state is TaskState.PENDING and len(events.rows) == before


async def test_a_reason_is_required(env) -> None:
    service, _, session = env
    task = await _search_task(service, session)
    with pytest.raises(ValidationError):
        await service.transition(session, task, TaskState.ELIGIBILITY_CHECK, reason="  ")


async def test_assignment_needs_an_aircraft(env) -> None:
    service, _, session = env
    task = await _search_task(service, session)
    await _walk(service, session, task, TaskState.ELIGIBILITY_CHECK)
    with pytest.raises(ValidationError):
        await service.transition(session, task, TaskState.ASSIGNED, reason="picked")
    assert task.state is TaskState.ELIGIBILITY_CHECK


async def test_full_lifecycle_keeps_the_owner_on_completion(env) -> None:
    service, events, session = env
    drone = uuid.uuid4()
    task = await _search_task(service, session)
    await _walk(service, session, task, TaskState.ELIGIBILITY_CHECK, TaskState.ASSIGNED,
                TaskState.IN_PROGRESS, TaskState.COMPLETED, drone=drone)
    assert task.state is TaskState.COMPLETED
    assert task.assigned_drone_uuid == drone  # who did the work stays on record
    moves = [(e["data"]["from"], e["data"]["to"]) for e in events.task_events()]
    assert moves == [("PENDING", "ELIGIBILITY_CHECK"), ("ELIGIBILITY_CHECK", "ASSIGNED"),
                     ("ASSIGNED", "IN_PROGRESS"), ("IN_PROGRESS", "COMPLETED")]
    assert all(e["session"] is session for e in events.task_events())


async def test_reassignment_releases_the_owner_and_keeps_who_it_was(env) -> None:
    service, events, session = env
    first, second = uuid.uuid4(), uuid.uuid4()
    task = await _search_task(service, session)
    await _walk(service, session, task, TaskState.ELIGIBILITY_CHECK, TaskState.ASSIGNED,
                TaskState.IN_PROGRESS, drone=first)
    await service.transition(session, task, TaskState.REASSIGNED, reason="owner link lost")
    assert task.assigned_drone_uuid is None
    assert events.task_events()[-1]["data"]["previous_owner"] == str(first)
    await service.transition(session, task, TaskState.ASSIGNED, reason="replacement",
                             drone_uuid=second)
    assert task.assigned_drone_uuid == second


async def test_blocked_records_reason_and_decision(env) -> None:
    service, events, session = env
    task = await _search_task(service, session)
    await _walk(service, session, task, TaskState.ELIGIBILITY_CHECK)
    await service.transition(session, task, TaskState.BLOCKED,
                             reason="no eligible aircraft: battery UNKNOWN on SYN-S1",
                             evidence={"blockers": ["BATTERY_UNKNOWN"]})
    assert task.blocked_reason.startswith("no eligible aircraft")
    last = events.decisions()[-1]
    assert last["kind"] == "TASK_BLOCKED" and last["outcome"] == "BLOCKED"
    assert last["evidence"]["blockers"] == ["BATTERY_UNKNOWN"]


async def test_retry_is_counted_logged_and_bounded(env) -> None:
    service, events, session = env  # max_retries=2
    task = await _search_task(service, session)
    for attempt in (1, 2):
        await _walk(service, session, task, TaskState.BLOCKED)
        await service.transition(session, task, TaskState.PENDING, reason="retry")
        assert task.attempt == attempt and task.blocked_reason is None
        assert events.decisions()[-1]["kind"] == "TASK_RETRIED"
    await _walk(service, session, task, TaskState.BLOCKED)
    with pytest.raises(ConflictError) as err:
        await service.transition(session, task, TaskState.PENDING, reason="retry")
    assert err.value.code == "TASK_RETRY_LIMIT"
    assert task.state is TaskState.BLOCKED and task.attempt == 2


async def test_failure_from_a_held_task_releases_the_owner(env) -> None:
    service, events, session = env
    task = await _search_task(service, session)
    await _walk(service, session, task, TaskState.ELIGIBILITY_CHECK, TaskState.ASSIGNED,
                drone=uuid.uuid4())
    await service.transition(session, task, TaskState.FAILED, reason="upload refused")
    assert task.assigned_drone_uuid is None
    assert events.decisions()[-1]["kind"] == "TASK_FAILED"
    assert events.decisions()[-1]["outcome"] == "FAILED"


async def test_closed_task_priority_is_final(env) -> None:
    service, _, session = env
    task = await _search_task(service, session)
    await service.transition(session, task, TaskState.CANCELLED, reason="mission aborted")
    with pytest.raises(ConflictError):
        await service.reprioritise(session, task, 999, reason="late")


async def test_reprioritise_records_previous_value(env) -> None:
    service, events, session = env
    task = await _search_task(service, session)
    await service.reprioritise(session, task, 150, reason="survivor reported nearby")
    last = events.decisions()[-1]
    assert last["kind"] == "TASK_PRIORITISED"
    assert last["evidence"] == {"priority": 150, "previous": 100}


def test_order_is_most_urgent_then_oldest_then_id() -> None:
    now = datetime.now(UTC)

    def t(priority, age_s, tid):
        return MissionTask(id=uuid.UUID(int=tid), priority=priority,
                           created_at=now - timedelta(seconds=age_s))

    tasks = [t(100, 5, 3), t(250, 1, 2), t(100, 9, 4), t(100, 9, 1)]
    ordered = sorted(tasks, key=task_order_key)
    assert [x.id.int for x in ordered] == [2, 1, 4, 3]


def test_service_refuses_negative_retry_limit() -> None:
    with pytest.raises(ValueError):
        TaskService(_Events(), max_retries=-1)

"""Orchestrator task lifecycle (Stage D, phase D1).

The one place where ``MissionTask.state`` changes. Every change is checked
against ``TASK_TRANSITIONS`` and written to the mission timeline in the
caller's transaction, so the task row and its explanation commit together.

What this module does **not** do:

* it never touches ``Mission.state``; the orchestrator asks
  ``MissionManager.transition`` for mission changes;
* it never commands an aircraft. Assigning a task records who owns the work.
  Flying it is a separate step through the existing, execution-gated
  services, which refuse every aircraft action in this build;
* it does not choose aircraft. Eligibility and selection (phase D2) decide;
  this module only records the outcome.

Priority: higher is more urgent, as with ``SearchSector.priority``.
Defaults put aircraft safety first, then keeping work owned, then survivors,
then area search. A search task adds its sector's priority, clamped so that
search never outranks survivor work.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    SECTOR_STATES_FOR_TASK,
    TASK_COMMITTED_STATES,
    TASK_RETRY_TRANSITIONS,
    TASK_TERMINAL_STATES,
    TASK_TRANSITIONS,
    SectorState,
    TaskState,
    TaskType,
)
from app.core.exceptions import ConflictError, InvalidStateTransitionError, ValidationError
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector
from app.services.decision_log import Decision, DecisionKind, Outcome, Provenance, record_decision

TASK_EVENT = "TASK_STATE_CHANGED"
TASK_ANNOTATION_EVENT = "TASK_ANNOTATED"
#: Evidence keys the orchestrator may annotate (no free-form writes).
#: ``relook``: Stage E4 re-look progress and outcome.
ANNOTATION_KEYS = frozenset({"dispatch", "recovery", "relook", "delivery"})

#: Base priority per task type (higher = more urgent).
BASE_PRIORITY: dict[TaskType, int] = {
    TaskType.RECOVER_AIRCRAFT: 400,
    TaskType.REASSIGN_TASK: 300,
    TaskType.DELIVER_SURVIVOR_KIT: 250,
    TaskType.VERIFY_DETECTION: 200,
    TaskType.SEARCH_SECTOR: 100,
}
#: A sector's own priority may move a search task by at most this much.
SECTOR_PRIORITY_SPAN = 99

#: Which reference each task type must carry.
REQUIRED_REFERENCES: dict[TaskType, tuple[str, ...]] = {
    TaskType.SEARCH_SECTOR: ("sector_id",),
    TaskType.VERIFY_DETECTION: ("survivor_id",),
    TaskType.DELIVER_SURVIVOR_KIT: ("survivor_id",),
    TaskType.RECOVER_AIRCRAFT: ("subject_drone_uuid",),
    TaskType.REASSIGN_TASK: ("parent_task_id", "subject_drone_uuid"),
}

DEFAULT_MAX_RETRIES = 3


def default_priority(task_type: TaskType, sector_priority: int = 0) -> tuple[int, str]:
    """Priority for a new task and the basis, in words, for the decision log."""
    base = BASE_PRIORITY[task_type]
    if task_type is not TaskType.SEARCH_SECTOR:
        return base, f"base priority for {task_type}"
    bonus = max(0, min(SECTOR_PRIORITY_SPAN, sector_priority))
    return base + bonus, f"search base {base} + sector priority {bonus}"


def task_order_key(task: MissionTask) -> tuple[int, datetime, str]:
    """Stable processing order: most urgent first, then oldest, then id."""
    created = task.created_at or datetime.min.replace(tzinfo=UTC)
    return (-task.priority, created, str(task.id))


def sector_state_agrees(task_state: TaskState, sector_state: SectorState) -> bool:
    """Whether a sector's coverage state is consistent with its task's state."""
    return sector_state in SECTOR_STATES_FOR_TASK[task_state]


class TaskService:
    def __init__(
        self,
        events: Any,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        provenance: Provenance = Provenance.LIVE,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._events = events
        self._max_retries = max_retries
        self._provenance = provenance

    @property
    def max_retries(self) -> int:
        return self._max_retries

    # ------------------------------------------------------------------ create
    async def create(
        self,
        session: AsyncSession,
        mission_id: uuid.UUID,
        task_type: TaskType,
        *,
        reason: str,
        sector: SearchSector | None = None,
        survivor_id: uuid.UUID | None = None,
        parent_task: MissionTask | None = None,
        subject_drone_uuid: uuid.UUID | None = None,
        subject_drone_id: str | None = None,
        priority: int | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> MissionTask:
        if sector is not None and sector.mission_id != mission_id:
            raise ValidationError("Sector belongs to another mission",
                                  details={"sector_id": str(sector.id)})
        if parent_task is not None and parent_task.mission_id != mission_id:
            raise ValidationError("Parent task belongs to another mission",
                                  details={"parent_task_id": str(parent_task.id)})

        refs = {
            "sector_id": sector.id if sector is not None else None,
            "survivor_id": survivor_id,
            "parent_task_id": parent_task.id if parent_task is not None else None,
            "subject_drone_uuid": subject_drone_uuid,
        }
        missing = [name for name in REQUIRED_REFERENCES[task_type] if refs[name] is None]
        if missing:
            raise ValidationError(f"{task_type} task needs {', '.join(missing)}",
                                  details={"task_type": str(task_type), "missing": missing})
        extra = [name for name, value in refs.items()
                 if value is not None and name not in REQUIRED_REFERENCES[task_type]]
        if extra:
            raise ValidationError(f"{task_type} task does not take {', '.join(extra)}",
                                  details={"task_type": str(task_type), "unexpected": extra})

        if priority is None:
            priority, basis = default_priority(
                task_type, sector.priority if sector is not None else 0)
        else:
            basis = "set by the orchestrator"

        now = datetime.now(UTC)
        task = MissionTask(
            id=uuid.uuid4(),
            mission_id=mission_id,
            task_type=task_type,
            state=TaskState.PENDING,
            priority=priority,
            attempt=0,
            state_changed_at=now,
            evidence=dict(evidence or {}),
            **refs,
        )
        session.add(task)
        await session.flush()

        sector_code = sector.sector_code if sector is not None else None
        await self._decide(session, task, DecisionKind.TASK_CREATED, Outcome.APPLIED, reason,
                           sector_code=sector_code, drone_id=subject_drone_id,
                           survivor_id=survivor_id,
                           evidence={"task_type": str(task_type), **refs_as_text(refs),
                                     **(evidence or {})})
        await self._decide(session, task, DecisionKind.TASK_PRIORITISED, Outcome.APPLIED,
                           f"priority {priority}: {basis}", sector_code=sector_code,
                           survivor_id=survivor_id,
                           evidence={"priority": priority, "basis": basis})
        return task

    async def reprioritise(
        self, session: AsyncSession, task: MissionTask, priority: int, *, reason: str,
    ) -> MissionTask:
        if task.state in TASK_TERMINAL_STATES:
            raise ConflictError(f"Task is {task.state}; its priority is final",
                                code="TASK_CLOSED")
        if priority == task.priority:
            return task
        previous, task.priority = task.priority, priority
        await self._decide(session, task, DecisionKind.TASK_PRIORITISED, Outcome.APPLIED,
                           reason, evidence={"priority": priority, "previous": previous})
        return task

    # -------------------------------------------------------------- transition
    async def transition(
        self,
        session: AsyncSession,
        task: MissionTask,
        to_state: TaskState,
        *,
        reason: str,
        drone_uuid: uuid.UUID | None = None,
        drone_id: str | None = None,
        sector_code: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> MissionTask:
        """Apply one validated state change. There is no force parameter."""
        current = task.state
        if to_state not in TASK_TRANSITIONS[current]:
            raise InvalidStateTransitionError("Task", str(current), str(to_state))
        if not reason or not reason.strip():
            raise ValidationError("A task state change needs a reason")

        is_retry = (current, to_state) in TASK_RETRY_TRANSITIONS
        if is_retry and task.attempt >= self._max_retries:
            raise ConflictError(
                f"Task already retried {task.attempt} times (limit {self._max_retries})",
                code="TASK_RETRY_LIMIT",
                details={"task_id": str(task.id), "attempt": task.attempt,
                         "max_retries": self._max_retries},
            )
        if to_state in (TaskState.ASSIGNED, TaskState.QUEUED) and drone_uuid is None:
            raise ValidationError("Assigning a task needs the aircraft that takes it")
        if (current is TaskState.QUEUED and to_state is TaskState.ASSIGNED
                and drone_uuid != task.assigned_drone_uuid):
            # Promotion of follow-on work keeps its owner: a different
            # aircraft needs a new D2 commitment, not a promotion.
            raise ValidationError("A queued task is promoted only for the aircraft it is "
                                  "queued on")

        previous_owner = task.assigned_drone_uuid
        if to_state in (TaskState.ASSIGNED, TaskState.QUEUED):
            task.assigned_drone_uuid = drone_uuid
        elif current in TASK_COMMITTED_STATES and to_state is not TaskState.COMPLETED \
                and to_state is not TaskState.IN_PROGRESS:
            # The owner gave the task up; the record keeps who it was.
            task.assigned_drone_uuid = None

        if is_retry:
            task.attempt += 1
        task.blocked_reason = (
            reason[:256] if to_state in (TaskState.BLOCKED, TaskState.FAILED) else None
        )
        task.state = to_state
        task.state_changed_at = datetime.now(UTC)

        detail = {
            "task_id": str(task.id),
            "task_type": str(task.task_type),
            "from": str(current),
            "to": str(to_state),
            "attempt": task.attempt,
            "previous_owner": str(previous_owner) if previous_owner else None,
            "owner": str(task.assigned_drone_uuid) if task.assigned_drone_uuid else None,
            **(evidence or {}),
        }
        await self._events.record(
            event_type=TASK_EVENT,
            message=f"Task {task.task_type} {current} -> {to_state}: {reason}"[:512],
            mission_id=task.mission_id,
            drone_uuid=task.assigned_drone_uuid or previous_owner,
            survivor_id=task.survivor_id,
            delivery_task_id=task.delivery_task_id,
            data={"provenance": str(self._provenance), **detail},
            session=session,
        )

        kind = {
            TaskState.BLOCKED: (DecisionKind.TASK_BLOCKED, Outcome.BLOCKED),
            TaskState.FAILED: (DecisionKind.TASK_FAILED, Outcome.FAILED),
        }.get(to_state)
        if is_retry:
            kind = (DecisionKind.TASK_RETRIED, Outcome.APPLIED)
        if kind is not None:
            await self._decide(session, task, kind[0], kind[1], reason, drone_id=drone_id,
                               sector_code=sector_code, survivor_id=task.survivor_id,
                               evidence=detail)
        return task

    async def annotate(
        self,
        session: AsyncSession,
        task: MissionTask,
        key: str,
        value: dict[str, Any] | None,
        *,
        reason: str,
    ) -> MissionTask:
        """Record orchestration evidence on an open task (Stage D4: the dispatch
        and recovery markers). Never changes state or owner; every write is an
        audited event, so the evidence history is kept even when a marker is
        replaced."""
        if key not in ANNOTATION_KEYS:
            raise ValidationError(f"Unknown task annotation {key!r}")
        if task.state in TASK_TERMINAL_STATES:
            raise ConflictError(f"Task is {task.state}; its evidence is final",
                                code="TASK_CLOSED")
        if not reason or not reason.strip():
            raise ValidationError("A task annotation needs a reason")
        evidence = dict(task.evidence or {})
        previous = evidence.get(key)
        if value is None:
            evidence.pop(key, None)
        else:
            evidence[key] = value
        task.evidence = evidence  # reassign: JSONB change tracking
        await self._events.record(
            event_type=TASK_ANNOTATION_EVENT,
            message=f"Task {task.task_type} {key}: {reason}"[:512],
            mission_id=task.mission_id,
            drone_uuid=task.assigned_drone_uuid,
            survivor_id=task.survivor_id,
            delivery_task_id=task.delivery_task_id,
            data={"provenance": str(self._provenance), "task_id": str(task.id),
                  "key": key, "value": value, "previous": previous},
            session=session,
        )
        return task

    # ------------------------------------------------------------------- reads
    async def list_for_mission(
        self, session: AsyncSession, mission_id: uuid.UUID, *, open_only: bool = False,
    ) -> list[MissionTask]:
        stmt = select(MissionTask).where(MissionTask.mission_id == mission_id)
        if open_only:
            stmt = stmt.where(MissionTask.state.not_in(TASK_TERMINAL_STATES))
        rows = list((await session.execute(stmt)).scalars().all())
        rows.sort(key=task_order_key)
        return rows

    # --------------------------------------------------------------- internals
    async def _decide(
        self,
        session: AsyncSession,
        task: MissionTask,
        kind: DecisionKind,
        outcome: Outcome,
        reason: str,
        *,
        drone_id: str | None = None,
        sector_code: str | None = None,
        survivor_id: uuid.UUID | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        await record_decision(
            self._events, session, task.mission_id,
            Decision(kind=kind, outcome=outcome, reason=reason, drone_id=drone_id,
                     sector_code=sector_code, task_id=task.id, survivor_id=survivor_id,
                     delivery_task_id=task.delivery_task_id, evidence=evidence or {}),
            provenance=self._provenance,
        )


def refs_as_text(refs: dict[str, uuid.UUID | None]) -> dict[str, str]:
    return {name: str(value) for name, value in refs.items() if value is not None}

"""Durable execution protocol for mission start (D3 remediation, D-3).

Rules the mission manager follows with this journal:

1. **Intent before effect.** A step row is written in state DISPATCHING and
   the transaction is *committed* before the command leaves the GCS.
2. **Outcome after effect.** The outcome is written and committed after.
   If that write fails, the step stays DISPATCHING in the database and the
   caller raises ``ExecutionStateUncertainError``: an operation that may
   have reached an aircraft is never presented as rolled back.
3. **No database lock is held across radio I/O.** The reservation of the
   aircraft and the work is the committed task ownership plus the active
   execution (one per mission, enforced by a partial unique index), which
   the orchestrator and the manual endpoints respect.
4. **Recovery never re-sends.** After a restart every active execution is
   marked INTERRUPTED (or UNCERTAIN when a step may have taken effect) and
   every DISPATCHING step UNCERTAIN. ``reconcile_uncertain`` resolves a step
   only from the command service's own persisted record of that idempotency
   key; anything else stays UNCERTAIN and a recovery decision is recorded.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    EXECUTION_ACTIVE_STATES,
    CommandState,
    CommandType,
    ExecutionState,
    ExecutionStepState,
)
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.models.command import DroneCommand
from app.models.mission_execution import MissionExecution, MissionExecutionStep
from app.services.decision_log import Decision, DecisionKind, Outcome, Provenance, record_decision

logger = get_logger(__name__)

#: Exceptions raised *before* anything is transmitted.
NOT_SENT_ERRORS = frozenset({
    "DroneNotReadyError", "ExecutionAuthorizationError", "DroneNotConnectedError",
    "DroneNotFoundError", "CommandInProgressError", "ValidationError",
})
_ACKED_COMMAND_STATES = frozenset({CommandState.ACKNOWLEDGED, CommandState.STATE_CHANGED,
                                   CommandState.COMPLETED})


@dataclass(frozen=True, slots=True)
class StepSpec:
    phase: str
    drone_id: str
    command_type: str
    idempotency_key: str


def plan_fingerprint(items: Sequence[Any]) -> str:
    """Stable identity of a mission plan (Stage D4 durable dispatch).

    SHA-256 over the ordered waypoint fields that define where the aircraft
    flies. Stored with the journal execution before anything is sent and on
    the task's dispatch marker, so a marker is only ever matched to the plan
    that was actually acknowledged."""
    def num(v: Any) -> Any:
        return None if v is None else round(float(v), 7)

    rows = [[num(getattr(i, "latitude", None)), num(getattr(i, "longitude", None)),
             num(getattr(i, "relative_altitude_m", None)), num(getattr(i, "speed_mps", None)),
             num(getattr(i, "acceptance_radius_m", None))] for i in items]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def is_dispatch(execution: MissionExecution) -> bool:
    return (execution.evidence or {}).get("kind") == "DISPATCH"


def is_release(execution: MissionExecution) -> bool:
    return (execution.evidence or {}).get("kind") == "RELEASE"


def _one_aircraft(execution: MissionExecution) -> bool:
    """A dispatch or a kit release: its outcome concerns only its aircraft."""
    return is_dispatch(execution) or is_release(execution)


def classify(result: Any) -> ExecutionStepState:
    """What a workflow result proves about one command (pure)."""
    if result.accepted:
        return ExecutionStepState.ACKNOWLEDGED
    if result.state == str(CommandState.REJECTED):
        return ExecutionStepState.REJECTED
    if getattr(result, "error_type", None) in NOT_SENT_ERRORS:
        return ExecutionStepState.NOT_SENT
    if (getattr(result, "error_type", None) == "CommandRejectedError"
            and getattr(result, "requested", None) == str(CommandType.RELEASE_PAYLOAD)):
        # The autopilot answered "no": the gripper was not opened. (For an
        # upload the same error can mean a plan that changed, so there it
        # stays UNCERTAIN.)
        return ExecutionStepState.REJECTED
    return ExecutionStepState.UNCERTAIN


class ExecutionJournal:
    def __init__(self, events: Any, *, provenance: Provenance = Provenance.LIVE) -> None:
        self._events = events
        self._provenance = provenance

    # ------------------------------------------------------------------ reads
    async def active(self, session: AsyncSession, mission_id: uuid.UUID) -> MissionExecution | None:
        return (await session.execute(
            select(MissionExecution).where(MissionExecution.mission_id == mission_id,
                                           MissionExecution.state.in_(EXECUTION_ACTIVE_STATES))
        )).scalars().first()

    async def uncertain(self, session: AsyncSession, mission_id: uuid.UUID, *,
                        drone_id: str | None = None) -> MissionExecution | None:
        """An execution of this mission whose outcome is still UNCERTAIN.

        With ``drone_id`` (a D4 in-flight dispatch to that aircraft): only an
        uncertain mission start, or an uncertain dispatch to the *same*
        aircraft, counts. An unknown outcome on one aircraft says nothing
        about another aircraft's plan (W-2)."""
        rows = (await session.execute(
            select(MissionExecution).where(MissionExecution.mission_id == mission_id,
                                           MissionExecution.state == ExecutionState.UNCERTAIN)
            .order_by(MissionExecution.state_changed_at))).scalars().all()
        for execution in rows:
            if (drone_id is None or not _one_aircraft(execution)
                    or (execution.evidence or {}).get("drone_id") == drone_id):
                return execution
        return None

    async def get(self, session: AsyncSession,
                  execution_id: uuid.UUID) -> MissionExecution | None:
        return (await session.execute(
            select(MissionExecution).where(MissionExecution.id == execution_id)
            .execution_options(populate_existing=True))).scalars().first()

    async def steps(self, session: AsyncSession, execution_id: uuid.UUID,
                    ) -> list[MissionExecutionStep]:
        return list((await session.execute(
            select(MissionExecutionStep).where(MissionExecutionStep.execution_id == execution_id)
            .order_by(MissionExecutionStep.sequence)
            .execution_options(populate_existing=True))).scalars().all())

    # ----------------------------------------------------------------- writes
    async def begin(self, session: AsyncSession, mission_id: uuid.UUID,
                    started_by: uuid.UUID | None, *,
                    evidence: dict[str, Any] | None = None) -> MissionExecution:
        """PREPARED execution. A second active execution for the mission is refused.

        ``evidence`` says what the execution is (default: a mission start;
        Stage D4 in-flight dispatches carry ``{"kind": "DISPATCH", ...}``)."""
        if await self.active(session, mission_id) is not None:
            raise ConflictError("A start of this mission is already being executed",
                                code="EXECUTION_IN_PROGRESS")
        now = datetime.now(UTC)
        execution = MissionExecution(id=uuid.uuid4(), mission_id=mission_id,
                                     state=ExecutionState.PREPARED, run_token=uuid.uuid4().hex,
                                     phase="PREPARED", started_by=started_by,
                                     state_changed_at=now, evidence=dict(evidence or {}))
        try:
            async with session.begin_nested():
                session.add(execution)
                await session.flush()
        except IntegrityError as exc:
            raise ConflictError("A start of this mission is already being executed",
                                code="EXECUTION_IN_PROGRESS") from exc
        return execution

    async def dispatching(self, session: AsyncSession, execution: MissionExecution,
                          specs: Sequence[StepSpec]) -> list[MissionExecutionStep]:
        """Persist intent: one DISPATCHING row per command about to be sent."""
        existing = await self.steps(session, execution.id)
        sequence = len(existing)
        now = datetime.now(UTC)
        rows = []
        for spec in specs:
            sequence += 1
            row = MissionExecutionStep(
                id=uuid.uuid4(), execution_id=execution.id, mission_id=execution.mission_id,
                sequence=sequence, phase=spec.phase, drone_id=spec.drone_id,
                command_type=spec.command_type, idempotency_key=spec.idempotency_key,
                state=ExecutionStepState.DISPATCHING, dispatched_at=now, result={})
            session.add(row)
            rows.append(row)
        if specs:
            self._set(execution, ExecutionState.DISPATCHING, phase=specs[0].phase)
        await session.flush()
        return rows

    async def record(self, session: AsyncSession, rows: Sequence[MissionExecutionStep],
                     results: Sequence[Any]) -> list[ExecutionStepState]:
        """Persist outcomes (still to be committed by the caller)."""
        now = datetime.now(UTC)
        states = []
        for row, result in zip(rows, results, strict=True):
            row.state = classify(result)
            row.resolved_at = now
            row.result = {k: v for k, v in result.as_dict().items()}
            if getattr(result, "error_type", None):
                row.result["error_type"] = result.error_type
            states.append(row.state)
        await session.flush()
        return states

    async def finish(self, session: AsyncSession, execution: MissionExecution,
                     state: ExecutionState, detail: str | None = None) -> None:
        self._set(execution, state, detail=detail)
        await session.flush()

    # --------------------------------------------------------------- recovery
    async def recover(self, session: AsyncSession) -> list[uuid.UUID]:
        """After a restart: never resume, never re-send; mark and explain.

        Returns the ids of executions that need reconciliation.
        """
        stale = list((await session.execute(
            select(MissionExecution).where(MissionExecution.state.in_(EXECUTION_ACTIVE_STATES))
            .with_for_update())).scalars().all())
        needing: list[uuid.UUID] = []
        for execution in stale:
            rows = await self.steps(session, execution.id)
            open_rows = [r for r in rows if r.state is ExecutionStepState.DISPATCHING]
            for row in open_rows:
                row.state = ExecutionStepState.UNCERTAIN
                row.result = {**(row.result or {}), "recovered": "process stopped mid-dispatch"}
            dispatched = [r for r in rows if r.state is not ExecutionStepState.NOT_SENT]
            state = ExecutionState.UNCERTAIN if dispatched else ExecutionState.INTERRUPTED
            one = _one_aircraft(execution)
            drone_id = (execution.evidence or {}).get("drone_id") if one else None
            what = (f"kit release on {drone_id}" if is_release(execution)
                    else f"in-flight dispatch to {drone_id}" if one else "mission start")
            self._set(execution, state,
                      detail=f"GCS stopped during {what}; nothing was re-sent")
            needing.append(execution.id)
            await record_decision(
                self._events, session, execution.mission_id,
                Decision(kind=DecisionKind.MISSION_RECOVERY_REQUIRED, outcome=Outcome.BLOCKED,
                         reason=f"{what} was interrupted ({len(open_rows)} command(s) "
                                "with unknown outcome); the execution is not resumed",
                         drone_id=drone_id,
                         evidence={"code": "EXECUTION_INTERRUPTED",
                                   "kind": (execution.evidence or {}).get("kind")
                                   if one else "START",
                                   "execution_id": str(execution.id),
                                   "uncertain_steps": [r.idempotency_key for r in open_rows]}),
                provenance=self._provenance)
        await session.flush()
        return needing

    async def reconcile_uncertain(self, session: AsyncSession,
                                  execution_id: uuid.UUID) -> dict[str, int]:
        """Resolve UNCERTAIN steps from the command service's persisted records."""
        counts = {"resolved": 0, "still_uncertain": 0}
        for row in await self.steps(session, execution_id):
            if row.state is not ExecutionStepState.UNCERTAIN:
                continue
            command = (await session.execute(select(DroneCommand).where(
                DroneCommand.idempotency_key == row.idempotency_key))).scalars().first()
            resolved = None
            if command is not None and command.state in _ACKED_COMMAND_STATES:
                resolved = ExecutionStepState.ACKNOWLEDGED
            elif command is not None and command.state is CommandState.REJECTED:
                resolved = ExecutionStepState.REJECTED
            if resolved is None:  # no record, or sent with no known outcome
                counts["still_uncertain"] += 1
                continue
            row.state = resolved
            row.resolved_at = datetime.now(UTC)
            row.result = {**(row.result or {}), "reconciled_from_command": str(command.id),
                          "command_state": str(command.state)}
            counts["resolved"] += 1
        await session.flush()
        return counts

    @staticmethod
    def _set(execution: MissionExecution, state: ExecutionState, *, phase: str | None = None,
             detail: str | None = None) -> None:
        execution.state = state
        execution.state_changed_at = datetime.now(UTC)
        if phase is not None:
            execution.phase = phase
        if detail is not None:
            execution.detail = detail[:512]

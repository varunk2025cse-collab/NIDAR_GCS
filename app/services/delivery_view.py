"""Stage F6: what the operator sees of the kit deliveries (read-only).

One wording of a delivery task for Live Ops and for the survivor's evidence
chain, from what is stored: the stage it is in, the aircraft, every flight and
how it ended, the kits used, and the last recorded decision (why it waits).
Nothing here judges or changes anything, and nothing is called delivered that
the task does not record as COMPLETED on its release evidence.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import TaskState, TaskType
from app.models.event import MissionEvent
from app.models.mission_task import MissionTask
from app.models.survivor import Survivor
from app.services.decision_log import DECISION_EVENT
from app.services.delivery_kits import attempt_history, kit_evidence

#: Dispatch markers after which nobody knows for sure what the aircraft flies.
_UNKNOWN_DISPATCH = frozenset({"UNCERTAIN", "TIMED_OUT", "INCOMPLETE"})


def delivery_stage(state: TaskState, evidence: dict[str, Any] | None) -> str:
    """One word for where a delivery stands. Anything unknown says so."""
    info = (evidence or {}).get("delivery") or {}
    dispatch = ((evidence or {}).get("dispatch") or {}).get("state")
    if state is TaskState.COMPLETED:
        return "DELIVERED" if info.get("outcome") == "DELIVERED" else "COMPLETED"
    if state in (TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED):
        return str(state)
    if dispatch in _UNKNOWN_DISPATCH:
        return "FLIGHT_UNKNOWN"
    if state is TaskState.IN_PROGRESS:
        if (info.get("release") or {}).get("state") == "UNCERTAIN":
            return "RELEASE_UNKNOWN"
        if info.get("release_commanded_at"):
            return "RELEASE_COMMANDED"
        return "HOLDING" if info.get("at_target_at") else "EN_ROUTE"
    if state is TaskState.ASSIGNED:
        return "SENT" if dispatch in ("SENDING", "ACKNOWLEDGED") else "ASSIGNED"
    return "WAITING"


def _attempt(number: int, a: dict[str, Any], *, under_way: bool) -> dict[str, Any]:
    release = a.get("release") or {}
    shown = a.get("delivery_evidence") or {}
    aircraft, estimate = shown.get("aircraft") or {}, shown.get("survivor_estimate") or {}
    return {
        "number": number, "drone_id": a.get("drone_id"), "task_code": a.get("task_code"),
        "assigned_at": a.get("at"), "ended_at": a.get("ended_at"),
        "outcome": None if under_way else a.get("outcome"),
        "kit_used": bool(a.get("release_commanded_at")),
        "release_state": release.get("state"),
        "release_accepted_at": release.get("accepted_at"),
        # Where the aircraft was. Where the kit landed is never measured.
        "aircraft_to_drop_point_m": aircraft.get("distance_m"),
        "aircraft_to_estimate_m": estimate.get("aircraft_distance_m"),
        "estimate_accuracy_m": estimate.get("accuracy_m"),
    }


def delivery_view(task: MissionTask, survivor_code: str | None,
                  last_decision: dict[str, Any] | None = None) -> dict[str, Any]:
    info = (task.evidence or {}).get("delivery") or {}
    ended = attempt_history(info)
    attempts = [_attempt(n, a, under_way=False) for n, a in enumerate(ended, 1)]
    # A commanded release makes the current attempt count before it has ended.
    if ended and not info.get("outcome") and info.get("release_commanded_at"):
        attempts[-1]["outcome"] = None
    elif info.get("state") in ("ALLOCATED", "AT_TARGET") and not info.get("outcome"):
        attempts.append(_attempt(len(attempts) + 1, info, under_way=True))
    stage = delivery_stage(task.state, task.evidence)
    return {
        "task_id": task.id, "survivor_id": task.survivor_id, "survivor_code": survivor_code,
        "state": str(task.state), "stage": stage,
        "drone_id": info.get("drone_id") if task.assigned_drone_uuid else None,
        "dispatch_state": ((task.evidence or {}).get("dispatch") or {}).get("state"),
        "blocked_reason": task.blocked_reason,
        "kits_used": sum(1 for a in attempts if a["kit_used"]),
        "attempts": attempts,
        "last_decision": last_decision,
    }


async def _last_decisions(session: AsyncSession, mission_id: uuid.UUID,
                          task_ids: list[uuid.UUID]) -> dict[str, dict[str, Any]]:
    if not task_ids:
        return {}
    task_id = MissionEvent.data["decision"]["task_id"].astext
    rows = (await session.execute(
        select(MissionEvent.occurred_at, MissionEvent.data).distinct(task_id)
        .where(MissionEvent.mission_id == mission_id,
               MissionEvent.event_type == DECISION_EVENT,
               task_id.in_([str(t) for t in task_ids]))
        .order_by(task_id, MissionEvent.occurred_at.desc(), MissionEvent.id.desc()))).all()
    out = {}
    for at, data in rows:
        d = data["decision"]
        out[str(d["task_id"])] = {"at": at, "kind": d.get("kind"), "outcome": d.get("outcome"),
                                  "code": (d.get("evidence") or {}).get("code"),
                                  "reason": d.get("reason") or ""}
    return out


async def delivery_views(session: AsyncSession, mission_id: uuid.UUID,
                         survivor_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """The orchestrated deliveries of a mission (or of one survivor)."""
    where = [MissionTask.mission_id == mission_id,
             MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT]
    if survivor_id is not None:
        where.append(MissionTask.survivor_id == survivor_id)
    rows = (await session.execute(
        select(MissionTask, Survivor.survivor_code)
        .outerjoin(Survivor, Survivor.id == MissionTask.survivor_id)
        .where(*where).order_by(MissionTask.created_at, MissionTask.id))).all()
    decisions = await _last_decisions(session, mission_id, [t.id for t, _ in rows])
    return [delivery_view(t, code, decisions.get(str(t.id))) for t, code in rows]


async def kits_view(session: AsyncSession, mission_id: uuid.UUID) -> dict[str, Any]:
    """The kit checklist of the latest approval and what is left of it."""
    kits = await kit_evidence(session, mission_id)
    unused = set(kits.available)
    return {"kit_mass_g": kits.mass_g, "recorded_at": kits.approved_at,
            "aircraft": [{"drone_id": d, "kit": "ABOARD" if u in unused else "USED"}
                         for u, d in zip(kits.loaded, kits.drone_ids, strict=True)]}

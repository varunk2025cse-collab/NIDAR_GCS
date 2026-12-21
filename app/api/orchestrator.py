"""Read-only orchestrator endpoints (Stage D).

Everything here is GET. No endpoint creates, assigns, approves or commits a
task, and none can reach an aircraft. An assignment preview is a
*recommendation*: it is labelled as one, it writes nothing, and it records no
decision. Committing an assignment is an internal orchestrator step (D3: the
authorised mission start and the reconcile loop), never an API action.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter

from app.api.deps import DbSession, Services, ViewerPrincipal
from app.schemas.survivor import MissionDeliveriesResponse
from app.services.delivery_view import delivery_views, kits_view

router = APIRouter(prefix="/missions", tags=["orchestrator"])


def _task_view(task: Any) -> dict[str, Any]:
    return {
        "task_id": str(task.id),
        "mission_id": str(task.mission_id),
        "task_type": str(task.task_type),
        "state": str(task.state),
        "priority": task.priority,
        "sector_id": str(task.sector_id) if task.sector_id else None,
        "survivor_id": str(task.survivor_id) if task.survivor_id else None,
        "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
        "assigned_drone_uuid": str(task.assigned_drone_uuid) if task.assigned_drone_uuid else None,
        "attempt": task.attempt,
        "blocked_reason": task.blocked_reason,
        "state_changed_at": task.state_changed_at.isoformat() if task.state_changed_at else None,
    }


@router.get("/{mission_id}/tasks", name="list_mission_tasks")
async def list_mission_tasks(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession,
) -> dict[str, Any]:
    """Orchestrator tasks of a mission, most urgent first. Read-only."""
    await services.missions.get(session, mission_id)
    tasks = await services.tasks.list_for_mission(session, mission_id)
    return {
        "mission_id": str(mission_id),
        # True only while the reconcile loop is running in this process.
        "orchestrator_live": services.orchestrator.running,
        "tasks": [_task_view(t) for t in tasks],
    }


@router.get("/{mission_id}/delivery-progress", name="mission_delivery_progress",
            response_model=MissionDeliveriesResponse)
async def mission_delivery_progress(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession,
) -> MissionDeliveriesResponse:
    """Kit deliveries of a mission as recorded (Stage F6): stage, every flight
    and how it ended, kits aboard and used, and the last decision. Read-only."""
    await services.missions.get(session, mission_id)
    return MissionDeliveriesResponse.model_validate({
        "mission_id": mission_id, "orchestrator_live": services.orchestrator.running,
        "kits": await kits_view(session, mission_id),
        "deliveries": await delivery_views(session, mission_id)})


@router.get("/{mission_id}/tasks/{task_id}/assignment-preview",
            name="preview_task_assignment")
async def preview_task_assignment(
    mission_id: uuid.UUID, task_id: uuid.UUID, _: ViewerPrincipal, services: Services,
    session: DbSession,
) -> dict[str, Any]:
    """Eligibility of every mission aircraft for one task, and the aircraft the
    deterministic policy would recommend. A recommendation, never a committed
    assignment: nothing is written and no decision is recorded."""
    await services.missions.get(session, mission_id)
    recommendation = await services.assignment.preview(session, mission_id, task_id)
    await session.rollback()  # belt and braces: a preview never persists anything
    return {
        **recommendation.as_dict(),
        "note": "Planning preview. Not a committed assignment; only the orchestrator "
                "commits assignments, during an authorised mission start or reconcile.",
    }

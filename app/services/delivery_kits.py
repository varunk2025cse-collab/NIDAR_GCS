"""Stage F: evidence that a survivor kit is aboard a delivery aircraft.

The only source is the operator's pre-Start checklist, recorded with the plan
approval (``MISSION_PLAN_APPROVED``): which delivery aircraft carry a kit, and
the kit's mass. Nothing after Start adds a kit. One kit per sortie: once an
aircraft's release has been commanded in this run, or its delivery completed,
its kit is spent and it gets no further delivery work until the next
approval (a new checklist).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import TaskState, TaskType
from app.core.exceptions import ConflictError
from app.models.mission_task import MissionTask
from app.services.mission_review import latest_approval


@dataclass(frozen=True, slots=True)
class KitEvidence:
    """What the latest approval recorded. ``mass_g`` None = no kits."""

    mass_g: int | None
    loaded: tuple[uuid.UUID, ...] = ()
    drone_ids: tuple[str, ...] = ()
    approved_at: datetime | None = None
    #: The approval that recorded the checklist; a delivery stores it so its
    #: kit is counted against this run only.
    approval_id: uuid.UUID | None = None
    spent: frozenset[uuid.UUID] = field(default_factory=frozenset)

    @property
    def available(self) -> tuple[uuid.UUID, ...]:
        """Aircraft that still carry their kit in this run."""
        return tuple(u for u in self.loaded if u not in self.spent)


def validate_kits(fleet: Any, member_ids: list[str], kits_loaded: list[str],
                  kit_mass_g: int | None) -> dict[str, Any]:
    """The checklist as it will be recorded; ConflictError if it is wrong.

    Every listed aircraft must be in the mission, have a configured payload
    capacity, and be able to carry the stated kit mass. A list without a mass
    is refused: compatibility could not be checked.
    """
    if not kits_loaded:
        if kit_mass_g is not None:
            raise ConflictError("A kit mass was given but no aircraft is marked as loaded",
                                code="KIT_CHECKLIST_INVALID")
        return {"kit_mass_g": None, "loaded": []}
    if kit_mass_g is None:
        raise ConflictError("State the survivor kit mass for the loaded aircraft",
                            code="KIT_CHECKLIST_INVALID")
    if len(set(kits_loaded)) != len(kits_loaded):
        raise ConflictError("An aircraft is listed twice in the kit checklist",
                            code="KIT_CHECKLIST_INVALID")
    loaded: list[dict[str, str]] = []
    problems: list[dict[str, Any]] = []
    for drone_id in kits_loaded:
        config = fleet.drone_config(drone_id)
        capacity = getattr(config, "payload_capacity_g", None) if config else None
        if drone_id not in member_ids:
            problems.append({"drone_id": drone_id, "reason": "not an aircraft of this mission"})
        elif not capacity:
            problems.append({"drone_id": drone_id, "reason": "no payload capacity configured"})
        elif kit_mass_g > capacity:
            problems.append({"drone_id": drone_id,
                             "reason": f"kit {kit_mass_g} g exceeds capacity {capacity} g"})
        else:
            loaded.append({"drone_id": drone_id,
                           "drone_uuid": str(fleet.require_drone_uuid(drone_id))})
    if problems:
        raise ConflictError("The kit checklist names aircraft that cannot carry the kit",
                            code="KIT_CHECKLIST_INVALID", details={"problems": problems})
    return {"kit_mass_g": kit_mass_g, "loaded": loaded}


async def kit_evidence(session: AsyncSession, mission_id: uuid.UUID) -> KitEvidence:
    """Kits recorded by the latest approval, minus those spent since then."""
    approval = await latest_approval(session, mission_id)
    kits = ((approval.data or {}).get("kits") or {}) if approval is not None else {}
    mass = kits.get("kit_mass_g")
    rows = kits.get("loaded") or []
    if approval is None or not mass or not rows:
        return KitEvidence(mass_g=None, approved_at=approval.occurred_at if approval else None,
                           approval_id=approval.id if approval else None)
    loaded = tuple(uuid.UUID(r["drone_uuid"]) for r in rows)
    return KitEvidence(
        mass_g=int(mass), loaded=loaded, drone_ids=tuple(r["drone_id"] for r in rows),
        approved_at=approval.occurred_at, approval_id=approval.id,
        spent=await spent_kits(session, mission_id, approval.id))


async def spent_kits(session: AsyncSession, mission_id: uuid.UUID,
                     approval_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """Aircraft whose kit from this approval is used: its delivery completed,
    or its release was commanded (F3). A delivery records the approval its
    kit came from (``evidence.delivery.kit_approval_id``)."""
    rows = (await session.execute(
        select(MissionTask.assigned_drone_uuid, MissionTask.state, MissionTask.evidence)
        .where(MissionTask.mission_id == mission_id,
               MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT))).all()
    spent = set()
    for owner, state, evidence in rows:
        delivery = (evidence or {}).get("delivery") or {}
        if delivery.get("kit_approval_id") != str(approval_id):
            continue
        if state is TaskState.COMPLETED or delivery.get("release_commanded_at"):
            # A FAILED task no longer names its aircraft; the release does.
            carrier = (delivery.get("release") or {}).get("drone_uuid")
            spent.add(uuid.UUID(carrier) if carrier else owner)
    return frozenset(spent - {None})

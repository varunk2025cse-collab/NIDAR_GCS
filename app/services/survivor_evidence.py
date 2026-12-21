"""Is this survivor confirmed by detection evidence (and nothing else)?

Survivor-dependent work (verification, delivery) is created only for a
persisted survivor that:

* is CONFIRMED or PENDING_DELIVERY,
* has at least one *accepted* detection from the detection pipeline, and
* was confirmed by the evidence rules -- its SURVIVOR_CONFIRMED timeline entry
  has no operator. A survivor an operator confirmed by hand is never treated
  as detection-confirmed, so manual confirmation cannot stand in for evidence.

Read from the database every time; a bus event is only a hint to look.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import SurvivorState
from app.models.event import MissionEvent
from app.models.survivor import Survivor, SurvivorDetection

CONFIRMED_STATES = frozenset({SurvivorState.CONFIRMED, SurvivorState.PENDING_DELIVERY})
CONFIRMED_EVENT = "SURVIVOR_CONFIRMED"


@dataclass(frozen=True, slots=True)
class SurvivorEvidence:
    valid: bool
    code: str
    accepted_detections: int = 0


async def detection_confirmed(
    session: AsyncSession, survivor_id: uuid.UUID, mission_id: uuid.UUID | None = None,
) -> SurvivorEvidence:
    survivor = await session.get(Survivor, survivor_id)
    if survivor is None:
        return SurvivorEvidence(False, "SURVIVOR_NOT_FOUND")
    if mission_id is not None and survivor.mission_id != mission_id:
        return SurvivorEvidence(False, "SURVIVOR_OTHER_MISSION")
    if survivor.state not in CONFIRMED_STATES:
        return SurvivorEvidence(False, "SURVIVOR_NOT_CONFIRMED")
    accepted = (await session.execute(
        select(func.count()).select_from(SurvivorDetection).where(
            SurvivorDetection.survivor_id == survivor_id,
            SurvivorDetection.accepted.is_(True)))).scalar() or 0
    if accepted < 1:
        return SurvivorEvidence(False, "NO_ACCEPTED_DETECTION")
    confirmations = (await session.execute(
        select(MissionEvent.operator_id).where(
            MissionEvent.survivor_id == survivor_id,
            MissionEvent.event_type == CONFIRMED_EVENT))).scalars().all()
    if not confirmations:
        return SurvivorEvidence(False, "NO_CONFIRMATION_RECORD", accepted)
    if any(op is not None for op in confirmations):
        return SurvivorEvidence(False, "CONFIRMED_BY_OPERATOR", accepted)
    return SurvivorEvidence(True, "DETECTION_EVIDENCE", accepted)

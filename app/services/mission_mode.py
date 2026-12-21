"""Setup / Execution / Debrief: the operator-facing mode of a mission.

The mode is *derived* from the authoritative :class:`MissionState` held by
:class:`~app.services.mission_manager.MissionManager`; it is never stored and
never set by a client. There is one mission state machine, not two.

* SETUP (DRAFT, READY): the operator imports the boundary, generates and
  reviews the plan, checks readiness and starts the mission.
* EXECUTION (every state from PRECHECK until a terminal state): routine mission
  configuration is locked. The intended operator inputs are the two safety
  actions, ABORT and RECALL. Any other operator request recorded against the
  mission in this mode is counted as an intervention.
* DEBRIEF (terminal states): read-only review.

Operator inputs are counted from ``OPERATOR_INPUT`` events in the mission
timeline (see ``app/api/operator_inputs.py``), never from a constant.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import MISSION_TERMINAL_STATES, MissionState
from app.core.exceptions import ConflictError
from app.models.event import MissionEvent

OPERATOR_INPUT_EVENT = "OPERATOR_INPUT"

SETUP_STATES: frozenset[MissionState] = frozenset({MissionState.DRAFT, MissionState.READY})


class OperatingMode(StrEnum):
    SETUP = "SETUP"
    EXECUTION = "EXECUTION"
    DEBRIEF = "DEBRIEF"


class InputCategory(StrEnum):
    MISSION_START = "MISSION_START"
    SAFETY_ABORT = "SAFETY_ABORT"
    SAFETY_RECALL = "SAFETY_RECALL"
    INTERVENTION = "INTERVENTION"


SAFETY_CATEGORIES = frozenset({InputCategory.SAFETY_ABORT, InputCategory.SAFETY_RECALL})

# Route endpoint names (FastAPI ``route.name``) with a fixed meaning.
_START_ROUTES = frozenset({"start_mission"})
_SAFETY_ROUTES: dict[str, InputCategory] = {
    "abort_mission": InputCategory.SAFETY_ABORT,
    "rtl_all": InputCategory.SAFETY_RECALL,
}

PERMITTED_ACTIONS: dict[OperatingMode, tuple[str, ...]] = {
    OperatingMode.SETUP: (
        "IMPORT_BOUNDARY", "AUTO_PLAN", "EDIT_PLAN", "PREFLIGHT", "START",
    ),
    OperatingMode.EXECUTION: ("ABORT", "RECALL"),
    OperatingMode.DEBRIEF: (),
}


def operating_mode(state: MissionState | str) -> OperatingMode:
    state = MissionState(state)
    if state in SETUP_STATES:
        return OperatingMode.SETUP
    if state in MISSION_TERMINAL_STATES:
        return OperatingMode.DEBRIEF
    return OperatingMode.EXECUTION


def classify_input(route_name: str, mode: OperatingMode) -> InputCategory | None:
    """What an operator's mutating request means for the mission record.

    ``None`` means it is ordinary setup or debrief work and is not counted.
    """
    if route_name in _START_ROUTES:
        return InputCategory.MISSION_START
    if mode is not OperatingMode.EXECUTION:
        return None
    return _SAFETY_ROUTES.get(route_name, InputCategory.INTERVENTION)


def require_setup_mode(state: MissionState | str, action: str) -> None:
    """Refuse a configuration change once the mission has left SETUP."""
    mode = operating_mode(state)
    if mode is not OperatingMode.SETUP:
        raise ConflictError(
            f"{action} is only possible in SETUP mode; the mission is {state} ({mode}). "
            "Mission configuration is locked after start.",
            details={"state": str(state), "mode": str(mode)},
            code="MISSION_CONFIGURATION_LOCKED",
        )


async def operator_input_counts(session: AsyncSession, mission_id: uuid.UUID) -> dict[str, int]:
    """Counts of recorded operator inputs by category, from the timeline."""
    category = MissionEvent.data["category"].astext
    rows = await session.execute(
        select(category, func.count())
        .where(
            MissionEvent.mission_id == mission_id,
            MissionEvent.event_type == OPERATOR_INPUT_EVENT,
        )
        .group_by(category)
    )
    counts = {str(c): 0 for c in InputCategory}
    for name, n in rows.all():
        if name in counts:
            counts[name] = int(n)
    return counts


def summarise_inputs(counts: dict[str, int]) -> dict[str, Any]:
    return {
        "interventions": counts.get(InputCategory.INTERVENTION, 0),
        "safety_actions": sum(counts.get(c, 0) for c in SAFETY_CATEGORIES),
        "by_category": counts,
        "source": "OPERATOR_INPUT events in the mission timeline (attempted inputs)",
    }

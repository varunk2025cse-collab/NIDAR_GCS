"""Structured, explainable records of autonomous decisions.

Every decision the planner or orchestrator makes is written to the existing
mission timeline (``mission_events``) as one ``DECISION`` event, in the same
transaction as the change it describes. No separate store, no migration.

A record says *what* was decided, *why*, on what evidence, and how sure the
system is. It is never written for something that did not happen: there is no
API to create one, only the services that made the decision write it.

``provenance`` separates real decisions from test fixtures: LIVE is written by
the running system; TEST only by automated tests against a test database.
Kinds that no code emits yet are listed in :data:`FUTURE_KINDS` so a client
can show them as not-yet-implemented capabilities, never as events.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import AlertSeverity
from app.models.event import MissionEvent

DECISION_EVENT = "DECISION"
SCHEMA_VERSION = 1


class DecisionKind(StrEnum):
    # emitted by this build (automatic planning)
    SECTORS_PARTITIONED = "SECTORS_PARTITIONED"
    ROUTE_GENERATED = "ROUTE_GENERATED"
    SECTOR_ASSIGNED = "SECTOR_ASSIGNED"
    ALLOCATION_BLOCKED = "ALLOCATION_BLOCKED"
    # future decisions (Stages D-F); defined, not emitted until a live path does
    SURVIVOR_CANDIDATE_DETECTED = "SURVIVOR_CANDIDATE_DETECTED"
    DETECTIONS_GROUPED = "DETECTIONS_GROUPED"
    SURVIVOR_LOCATION_UPDATED = "SURVIVOR_LOCATION_UPDATED"
    DELIVERY_TASK_CREATED = "DELIVERY_TASK_CREATED"
    DELIVERY_AIRCRAFT_SELECTED = "DELIVERY_AIRCRAFT_SELECTED"
    SECTOR_REASSIGNED = "SECTOR_REASSIGNED"
    RECOVERY_INITIATED = "RECOVERY_INITIATED"
    MISSION_COMPLETED = "MISSION_COMPLETED"
    # Stage D orchestrator: tasks, eligibility, assignment, progress
    MISSION_SCHEDULED = "MISSION_SCHEDULED"
    TASK_CREATED = "TASK_CREATED"
    TASK_PRIORITISED = "TASK_PRIORITISED"
    AIRCRAFT_ELIGIBILITY_EVALUATED = "AIRCRAFT_ELIGIBILITY_EVALUATED"
    AIRCRAFT_SELECTED = "AIRCRAFT_SELECTED"
    AIRCRAFT_REJECTED = "AIRCRAFT_REJECTED"
    TASK_BLOCKED = "TASK_BLOCKED"
    TASK_FAILED = "TASK_FAILED"
    TASK_RETRIED = "TASK_RETRIED"
    AIRCRAFT_UNAVAILABLE = "AIRCRAFT_UNAVAILABLE"
    MISSION_PROGRESS_UPDATED = "MISSION_PROGRESS_UPDATED"
    MISSION_RECOVERY_REQUIRED = "MISSION_RECOVERY_REQUIRED"
    # Stage D3: lifecycle integration
    TASK_STARTED = "TASK_STARTED"
    TASK_COMPLETED = "TASK_COMPLETED"
    TASK_CANCELLED = "TASK_CANCELLED"
    ORCHESTRATION_EVENT_IGNORED = "ORCHESTRATION_EVENT_IGNORED"
    # Stage F3: the autopilot accepted a kit release (not yet: delivered)
    DELIVERY_RELEASE_ACCEPTED = "DELIVERY_RELEASE_ACCEPTED"


EMITTED_KINDS: frozenset[DecisionKind] = frozenset({
    # automatic planning (Stage C)
    DecisionKind.SECTORS_PARTITIONED,
    DecisionKind.ROUTE_GENERATED,
    DecisionKind.SECTOR_ASSIGNED,
    DecisionKind.ALLOCATION_BLOCKED,
    # mission orchestration (Stage D3). Written by the orchestrator, which a
    # mission reaches only through an authorised start: in a build where the
    # execution gate refuses every start, they appear only in tests.
    DecisionKind.MISSION_SCHEDULED,
    DecisionKind.TASK_CREATED,
    DecisionKind.TASK_PRIORITISED,
    DecisionKind.AIRCRAFT_ELIGIBILITY_EVALUATED,
    DecisionKind.AIRCRAFT_SELECTED,
    DecisionKind.AIRCRAFT_REJECTED,
    DecisionKind.SECTOR_REASSIGNED,
    DecisionKind.TASK_BLOCKED,
    DecisionKind.TASK_FAILED,
    DecisionKind.TASK_RETRIED,
    DecisionKind.AIRCRAFT_UNAVAILABLE,
    DecisionKind.MISSION_RECOVERY_REQUIRED,
    DecisionKind.DELIVERY_RELEASE_ACCEPTED,
    DecisionKind.TASK_STARTED,
    DecisionKind.TASK_COMPLETED,
    DecisionKind.TASK_CANCELLED,
    DecisionKind.ORCHESTRATION_EVENT_IGNORED,
})
FUTURE_KINDS: tuple[DecisionKind, ...] = tuple(k for k in DecisionKind if k not in EMITTED_KINDS)


class Provenance(StrEnum):
    LIVE = "LIVE"
    TEST = "TEST"


class Outcome(StrEnum):
    APPLIED = "APPLIED"
    BLOCKED = "BLOCKED"
    REJECTED = "REJECTED"
    # The step was attempted and produced nothing (e.g. no valid route).
    FAILED = "FAILED"


@dataclass(slots=True)
class Decision:
    kind: DecisionKind
    outcome: Outcome
    reason: str
    drone_id: str | None = None
    sector_code: str | None = None
    task_id: uuid.UUID | None = None
    survivor_id: uuid.UUID | None = None
    delivery_task_id: uuid.UUID | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    uncertainty_m: float | None = None

    def payload(self, provenance: Provenance) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "provenance": str(provenance),
            "decision": {
                "kind": str(self.kind),
                "outcome": str(self.outcome),
                "reason": self.reason,
                "drone_id": self.drone_id,
                "sector_code": self.sector_code,
                "task_id": str(self.task_id) if self.task_id else None,
                "survivor_id": str(self.survivor_id) if self.survivor_id else None,
                "delivery_task_id": str(self.delivery_task_id) if self.delivery_task_id else None,
                "evidence": self.evidence,
                "confidence": self.confidence,
                "uncertainty_m": self.uncertainty_m,
            },
        }


async def record_decision(
    events: Any,
    session: AsyncSession,
    mission_id: uuid.UUID,
    decision: Decision,
    *,
    provenance: Provenance = Provenance.LIVE,
) -> MissionEvent | None:
    subject = decision.drone_id or decision.sector_code or ""
    return await events.record(
        event_type=DECISION_EVENT,
        message=f"{decision.kind} {decision.outcome}"
        + (f" ({subject})" if subject else "")
        + f": {decision.reason}",
        severity=(
            AlertSeverity.WARNING if decision.outcome is not Outcome.APPLIED else AlertSeverity.INFO
        ),
        mission_id=mission_id,
        survivor_id=decision.survivor_id,
        delivery_task_id=decision.delivery_task_id,
        session=session,
        data=decision.payload(provenance),
    )


def decision_view(event: MissionEvent) -> dict[str, Any] | None:
    """API shape of one DECISION event; ``None`` for anything malformed."""
    data = event.data or {}
    decision = data.get("decision")
    if event.event_type != DECISION_EVENT or not isinstance(decision, dict):
        return None
    return {
        "event_id": str(event.id),
        "mission_id": str(event.mission_id) if event.mission_id else None,
        "occurred_at": event.occurred_at,
        "provenance": data.get("provenance"),
        **decision,
    }

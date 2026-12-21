"""Fail-closed mission execution authorization.

There is intentionally no issuance workflow in this phase. The public mission
and command paths therefore have no way to obtain an execution authorization.
The pure validator documents and tests the evidence a future, separately
approved issuer must provide; it performs no mission or aircraft operations.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.enums import CheckStatus, CommandType
from app.core.exceptions import ExecutionAuthorizationError
from app.services.mission_review import warning_fingerprint

EXECUTION_COMMANDS = frozenset(
    {
        CommandType.ARM,
        CommandType.TAKEOFF,
        CommandType.RESUME_MISSION,
        CommandType.UPLOAD_MISSION,
        CommandType.START_MISSION,
        CommandType.CLEAR_MISSION,
        CommandType.GOTO,
        CommandType.UPLOAD_GEOFENCE,
        CommandType.CLEAR_GEOFENCE,
        CommandType.RELEASE_PAYLOAD,
    }
)


@dataclass(frozen=True, slots=True)
class ExecutionAuthorizationEvidence:
    """Claims a future authorization issuer would need to persist and verify."""

    authorization_id: uuid.UUID
    mission_id: uuid.UUID
    plan_fingerprint: str
    preflight_fingerprint: str
    warning_fingerprint: str
    approval_event_id: uuid.UUID
    actor_id: uuid.UUID
    authorized_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ExecutionGatePermit:
    """A successful pure validation result; it does not execute anything."""

    authorization_id: uuid.UUID
    mission_id: uuid.UUID


def unavailable_reason(command: CommandType | str, mission_id: uuid.UUID | None) -> None:
    """Deny protected execution while no approved issuer exists."""
    raise ExecutionAuthorizationError(
        "EXECUTION_AUTHORIZATION_UNAVAILABLE",
        details={"command": str(command), "mission_id": str(mission_id) if mission_id else None},
    )


def validate_execution_gate(
    *,
    mission_id: uuid.UUID,
    plan_fingerprint: str,
    preflight_fingerprint: str,
    preflight_passed: bool,
    checks: list[Any],
    warnings: list[dict[str, Any]],
    approval_event: Any | None,
    authorization: ExecutionAuthorizationEvidence | None,
    now: datetime | None = None,
) -> ExecutionGatePermit:
    """Validate exact review and authorization evidence without side effects."""
    if not checks:
        raise ExecutionAuthorizationError("PREFLIGHT_EVIDENCE_MISSING")
    statuses = {str(getattr(check, "status", "UNKNOWN")) for check in checks}
    if CheckStatus.FAIL.value in statuses:
        raise ExecutionAuthorizationError("PREFLIGHT_FAILED")
    if CheckStatus.UNKNOWN.value in statuses:
        raise ExecutionAuthorizationError("PREFLIGHT_UNKNOWN")
    if not preflight_passed:
        raise ExecutionAuthorizationError("PREFLIGHT_NOT_PASSED")

    if approval_event is None:
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_REQUIRED")
    if getattr(approval_event, "event_type", None) != "MISSION_PLAN_APPROVED":
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_EVIDENCE_UNAVAILABLE")
    if approval_event.mission_id != mission_id:
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_MISSION_MISMATCH")
    if (
        approval_event.id is None
        or approval_event.operator_id is None
        or approval_event.occurred_at is None
        or approval_event.occurred_at.tzinfo is None
    ):
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_EVIDENCE_UNAVAILABLE")

    approval_data = approval_event.data or {}
    if approval_data.get("plan_fingerprint") != plan_fingerprint:
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_PLAN_STALE")
    if approval_data.get("preflight_fingerprint") != preflight_fingerprint:
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_PREFLIGHT_STALE")

    current_warning_fingerprint = warning_fingerprint(warnings)
    if approval_data.get("warning_fingerprint") != current_warning_fingerprint:
        raise ExecutionAuthorizationError("OPERATOR_APPROVAL_WARNINGS_STALE")
    warning_id_list = [str(item.get("id")) for item in warnings if item.get("id") is not None]
    if len(warning_id_list) != len(warnings) or len(set(warning_id_list)) != len(warning_id_list):
        raise ExecutionAuthorizationError("WARNING_EVIDENCE_AMBIGUOUS")
    current_warning_ids = set(warning_id_list)
    acknowledged_warning_ids = {
        str(item.get("id"))
        for item in approval_data.get("acknowledged_warnings", [])
        if isinstance(item, dict) and item.get("id") is not None
    }
    if acknowledged_warning_ids != current_warning_ids:
        raise ExecutionAuthorizationError(
            "WARNING_ACKNOWLEDGEMENT_MISSING",
            details={
                "missing_warning_ids": sorted(current_warning_ids - acknowledged_warning_ids),
                "stale_warning_ids": sorted(acknowledged_warning_ids - current_warning_ids),
            },
        )

    # No API or production service currently issues this evidence. Keep the
    # execution path unavailable until a separate issuance design is approved.
    if authorization is None:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_UNAVAILABLE")
    if authorization.revoked_at is not None:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_REVOKED")
    if authorization.mission_id != mission_id:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_MISSION_MISMATCH")
    if authorization.plan_fingerprint != plan_fingerprint:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_PLAN_STALE")
    if authorization.preflight_fingerprint != preflight_fingerprint:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_PREFLIGHT_STALE")
    if authorization.warning_fingerprint != current_warning_fingerprint:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_WARNINGS_STALE")
    if authorization.approval_event_id != approval_event.id:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_APPROVAL_STALE")
    if (
        authorization.authorization_id is None
        or authorization.actor_id is None
        or authorization.authorized_at is None
        or authorization.expires_at is None
    ):
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_EVIDENCE_UNAVAILABLE")
    now = now or datetime.now(UTC)
    if (
        now.tzinfo is None
        or authorization.authorized_at.tzinfo is None
        or authorization.expires_at.tzinfo is None
    ):
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_TIME_INVALID")
    if authorization.authorized_at > now or authorization.expires_at <= now:
        raise ExecutionAuthorizationError("EXECUTION_AUTHORIZATION_EXPIRED")

    return ExecutionGatePermit(
        authorization_id=authorization.authorization_id,
        mission_id=mission_id,
    )

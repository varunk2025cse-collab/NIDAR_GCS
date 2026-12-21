"""Fail-closed authorization contracts; all aircraft/manager calls are mocked."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.enums import CheckStatus, CommandType
from app.core.exceptions import ExecutionAuthorizationError
from app.services.command_service import CommandService
from app.services.execution_authorization import (
    EXECUTION_COMMANDS,
    ExecutionAuthorizationEvidence,
    unavailable_reason,
    validate_execution_gate,
)
from app.services.mission_review import warning_fingerprint

MISSION_ID = uuid.UUID("04db1464-3f38-47b6-8916-d212772c6558")
APPROVAL_ID = uuid.UUID("f8a85f12-0d4d-44c8-a469-87efb4a88680")
ACTOR_ID = uuid.UUID("76fb8f62-5801-481a-8f99-6bd6a6b76ae8")
PLAN = "plan-current"
PREFLIGHT = "preflight-current"
WARNINGS = [{"id": "W-current", "check": "BATTERY", "reason": "review required"}]
_UNSET = object()


def _approval(**changes):
    data = {
        "plan_fingerprint": PLAN,
        "preflight_fingerprint": PREFLIGHT,
        "warning_fingerprint": warning_fingerprint(WARNINGS),
        "acknowledged_warnings": WARNINGS,
    }
    data.update(changes.pop("data", {}))
    return SimpleNamespace(
        id=APPROVAL_ID,
        mission_id=MISSION_ID,
        event_type="MISSION_PLAN_APPROVED",
        operator_id=ACTOR_ID,
        occurred_at=datetime.now(UTC),
        data=data,
        **changes,
    )


def _authorization(**changes) -> ExecutionAuthorizationEvidence:
    values = {
        "authorization_id": uuid.UUID("9f282e5b-9ae5-48ac-a625-4f0449cc268e"),
        "mission_id": MISSION_ID,
        "plan_fingerprint": PLAN,
        "preflight_fingerprint": PREFLIGHT,
        "warning_fingerprint": warning_fingerprint(WARNINGS),
        "approval_event_id": APPROVAL_ID,
        "actor_id": ACTOR_ID,
        "authorized_at": datetime.now(UTC) - timedelta(seconds=1),
        "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        "revoked_at": None,
    }
    values.update(changes)
    return ExecutionAuthorizationEvidence(**values)


def _validate(*, checks=None, approval=_UNSET, authorization=_UNSET, **changes):
    values = {
        "mission_id": MISSION_ID,
        "plan_fingerprint": PLAN,
        "preflight_fingerprint": PREFLIGHT,
        "preflight_passed": True,
        "checks": [SimpleNamespace(status=CheckStatus.PASS)],
        "warnings": WARNINGS,
        "approval_event": _approval(),
        "authorization": _authorization(),
    }
    values.update(changes)
    if checks is not None:
        values["checks"] = checks
    if approval is not _UNSET:
        values["approval_event"] = approval
    if authorization is not _UNSET:
        values["authorization"] = authorization
    return validate_execution_gate(**values)


def _reason(exc: pytest.ExceptionInfo[ExecutionAuthorizationError]) -> str:
    return exc.value.details["reason"]


@pytest.mark.parametrize(
    ("checks", "passed", "reason"),
    [
        ([], True, "PREFLIGHT_EVIDENCE_MISSING"),
        ([SimpleNamespace(status=CheckStatus.FAIL)], False, "PREFLIGHT_FAILED"),
        ([SimpleNamespace(status=CheckStatus.UNKNOWN)], False, "PREFLIGHT_UNKNOWN"),
        ([SimpleNamespace(status=CheckStatus.PASS)], False, "PREFLIGHT_NOT_PASSED"),
    ],
)
def test_preflight_blockers_fail_before_approval_or_authorization(checks, passed, reason):
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(checks=checks, preflight_passed=passed)
    assert _reason(exc) == reason


def test_missing_operator_approval_is_rejected():
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(approval=None)
    assert _reason(exc) == "OPERATOR_APPROVAL_REQUIRED"


@pytest.mark.parametrize(
    ("field", "current", "reason"),
    [
        ("plan_fingerprint", "plan-new", "OPERATOR_APPROVAL_PLAN_STALE"),
        ("preflight_fingerprint", "preflight-new", "OPERATOR_APPROVAL_PREFLIGHT_STALE"),
        ("warning_fingerprint", "warnings-old", "OPERATOR_APPROVAL_WARNINGS_STALE"),
    ],
)
def test_stale_operator_approval_is_rejected(field, current, reason):
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(approval=_approval(data={field: current}))
    assert _reason(exc) == reason


def test_unacknowledged_warning_is_rejected():
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(approval=_approval(data={"acknowledged_warnings": []}))
    assert _reason(exc) == "WARNING_ACKNOWLEDGEMENT_MISSING"


def test_valid_operator_approval_without_execution_authorization_is_rejected():
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(authorization=None)
    assert _reason(exc) == "EXECUTION_AUTHORIZATION_UNAVAILABLE"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"mission_id": uuid.uuid4()}, "EXECUTION_AUTHORIZATION_MISSION_MISMATCH"),
        ({"plan_fingerprint": "old-plan"}, "EXECUTION_AUTHORIZATION_PLAN_STALE"),
        ({"preflight_fingerprint": "old-preflight"}, "EXECUTION_AUTHORIZATION_PREFLIGHT_STALE"),
        ({"warning_fingerprint": "old-warning-set"}, "EXECUTION_AUTHORIZATION_WARNINGS_STALE"),
        ({"approval_event_id": uuid.uuid4()}, "EXECUTION_AUTHORIZATION_APPROVAL_STALE"),
        ({"revoked_at": datetime.now(UTC)}, "EXECUTION_AUTHORIZATION_REVOKED"),
        (
            {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
            "EXECUTION_AUTHORIZATION_EXPIRED",
        ),
    ],
)
def test_stale_mismatched_or_revoked_execution_authorization_is_rejected(changes, reason):
    with pytest.raises(ExecutionAuthorizationError) as exc:
        _validate(authorization=_authorization(**changes))
    assert _reason(exc) == reason


def test_fully_matching_evidence_passes_validation_only():
    permit = _validate()
    assert permit.mission_id == MISSION_ID
    assert permit.authorization_id == _authorization().authorization_id


@pytest.mark.asyncio
async def test_production_command_service_denies_before_connection_lookup():
    def forbidden_lookup(_drone_id):
        pytest.fail("execution denial must happen before connection/adapter lookup")

    fleet = SimpleNamespace(
        policy=object(),
        connection_manager=SimpleNamespace(get=forbidden_lookup),
    )
    service = CommandService(fleet, object(), object(), object())

    async def attempt(command: CommandType) -> None:
        with pytest.raises(ExecutionAuthorizationError) as exc:
            await service.execute(
                drone_id="D1", command_type=command, mission_id=MISSION_ID
            )
        assert _reason(exc) == "EXECUTION_AUTHORIZATION_UNAVAILABLE"

    for command in EXECUTION_COMMANDS:
        await attempt(command)


@pytest.mark.asyncio
async def test_direct_mission_manager_start_is_blocked_before_workflow_setup():
    from app.services.mission_manager import MissionManager

    manager = object.__new__(MissionManager)
    manager._commands = CommandService(
        SimpleNamespace(policy=object()), object(), object(), object()
    )
    with pytest.raises(ExecutionAuthorizationError) as exc:
        await manager.start(
            session=object(), mission=SimpleNamespace(id=MISSION_ID), principal=object()
        )
    assert _reason(exc) == "EXECUTION_AUTHORIZATION_UNAVAILABLE"


def test_unavailable_issuer_never_accepts_duplicate_or_replayed_requests():
    for _ in range(2):
        with pytest.raises(ExecutionAuthorizationError) as exc:
            unavailable_reason(CommandType.START_MISSION, MISSION_ID)
        assert _reason(exc) == "EXECUTION_AUTHORIZATION_UNAVAILABLE"


@pytest.mark.asyncio
async def test_http_start_rejection_never_calls_mission_manager(monkeypatch):
    import app.api.missions as mission_api
    from app.schemas.mission import MissionPlanReviewResponse

    mission = object()
    manager_start = AsyncMock()
    services = SimpleNamespace(
        missions=SimpleNamespace(get=AsyncMock(return_value=mission), start=manager_start)
    )
    review = MissionPlanReviewResponse(
        mission_id=MISSION_ID,
        plan_fingerprint=PLAN,
        preflight_fingerprint=PREFLIGHT,
        preflight_passed=True,
        operator_approved=False,
        stale_reason="This mission plan has not been approved by an operator.",
        warnings=WARNINGS,
        checks=[{"check": "SAMPLE", "status": "PASS"}],
    )

    async def current_review(*_args):
        return review

    async def no_approval(*_args):
        return None

    monkeypatch.setattr(mission_api, "_mission_review_status", current_review)
    monkeypatch.setattr(mission_api, "latest_approval", no_approval)

    with pytest.raises(ExecutionAuthorizationError) as exc:
        await mission_api.start_mission(
            mission_id=MISSION_ID,
            principal=object(),
            services=services,
            session=object(),
            request_id="test-request",
        )
    assert _reason(exc) == "OPERATOR_APPROVAL_REQUIRED"
    manager_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_current_operator_approval_without_execution_authorization_never_calls_manager(
    monkeypatch,
):
    import app.api.missions as mission_api
    from app.schemas.mission import MissionPlanReviewResponse

    manager_start = AsyncMock()
    services = SimpleNamespace(
        missions=SimpleNamespace(get=AsyncMock(return_value=object()), start=manager_start)
    )
    review = MissionPlanReviewResponse(
        mission_id=MISSION_ID,
        plan_fingerprint=PLAN,
        preflight_fingerprint=PREFLIGHT,
        preflight_passed=True,
        operator_approved=True,
        warnings=WARNINGS,
        checks=[{"check": "SAMPLE", "status": "PASS"}],
    )

    async def current_review(*_args):
        return review

    async def current_approval(*_args):
        return _approval()

    monkeypatch.setattr(mission_api, "_mission_review_status", current_review)
    monkeypatch.setattr(mission_api, "latest_approval", current_approval)

    with pytest.raises(ExecutionAuthorizationError) as exc:
        await mission_api.start_mission(
            mission_id=MISSION_ID,
            principal=object(),
            services=services,
            session=object(),
            request_id="test-request",
        )
    assert _reason(exc) == "EXECUTION_AUTHORIZATION_UNAVAILABLE"
    manager_start.assert_not_awaited()

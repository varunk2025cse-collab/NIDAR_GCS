"""Readiness semantics: warnings are visible, unknown evidence blocks."""

from __future__ import annotations

import uuid

import pytest

from app.core.enums import CheckStatus
from app.services.preflight import CheckResult, PreflightReport


@pytest.mark.parametrize(
    ("status", "ready", "blocking_count", "warning_count"),
    [
        (CheckStatus.PASS, True, 0, 0),
        (CheckStatus.WARN, True, 0, 1),
        (CheckStatus.FAIL, False, 1, 0),
        (CheckStatus.UNKNOWN, False, 1, 0),
    ],
)
def test_report_decision_keeps_all_check_states_distinct(
    status: CheckStatus, ready: bool, blocking_count: int, warning_count: int
) -> None:
    report = PreflightReport(
        mission_id=uuid.uuid4(), checks=[CheckResult("SAMPLE", status)]
    )
    body = report.as_dict()
    assert body["ready"] is ready
    assert body["blocking_count"] == blocking_count
    assert body["warning_count"] == warning_count
    assert body["unknown_count"] == (1 if status is CheckStatus.UNKNOWN else 0)

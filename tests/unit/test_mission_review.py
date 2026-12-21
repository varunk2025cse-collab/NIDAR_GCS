"""Pure contracts for durable plan and warning review fingerprints."""

from __future__ import annotations

import uuid

from app.core.enums import CheckStatus
from app.services.mission_review import preflight_fingerprint, warning_snapshot
from app.services.preflight import CheckResult, PreflightReport


def _report(battery_warning: int = 41) -> PreflightReport:
    return PreflightReport(
        mission_id=uuid.UUID("2fd29150-2308-469d-83cf-aec317eb99df"),
        checks=[
            CheckResult("MISSION_STATE", CheckStatus.PASS),
            CheckResult(
                "BATTERY",
                CheckStatus.WARN,
                drone="D1",
                reason="Battery telemetry is stale",
                observed=battery_warning,
            ),
        ],
    )


def test_warning_acknowledgement_ids_are_stable_for_same_evidence() -> None:
    warnings_a, fingerprint_a = warning_snapshot(_report())
    warnings_b, fingerprint_b = warning_snapshot(_report())
    assert warnings_a == warnings_b
    assert fingerprint_a == fingerprint_b
    assert warnings_a[0]["id"].startswith("W-")


def test_changed_warning_evidence_invalidates_acknowledgement() -> None:
    warnings_a, fingerprint_a = warning_snapshot(_report(41))
    warnings_b, fingerprint_b = warning_snapshot(_report(39))
    assert warnings_a[0]["id"] != warnings_b[0]["id"]
    assert fingerprint_a != fingerprint_b


def test_preflight_approval_fingerprint_tracks_check_state_and_evidence() -> None:
    original = _report()
    changed = _report(39)
    assert preflight_fingerprint(original) != preflight_fingerprint(changed)
    changed.checks[0].status = CheckStatus.FAIL
    assert preflight_fingerprint(original) != preflight_fingerprint(changed)

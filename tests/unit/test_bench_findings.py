"""Regressions found on the bench with the real D1 (ArduPilot, no GPS fitted).

SOFTWARE TESTS: aircraft are FakeDroneAdapters; telemetry is set by hand.
"""

from __future__ import annotations

import asyncio

from app.core.enums import AlertSeverity
from app.services.safety_engine import Condition, SafetyEngine
from app.services.system_health import SystemHealthService


async def test_mavlink_link_is_healthy_without_a_position(
    live_fleet, events_service, bus, settings, adapters
) -> None:
    """D1 had no GPS: no position, but MAVLink traffic flowing. That is not a
    failed link."""
    from app.services.telemetry_service import TelemetryService

    for d in ("D1", "D2", "D3"):
        live_fleet.state(d).position.clear()
    health = SystemHealthService(live_fleet, TelemetryService(live_fleet, bus, settings),
                                 bus, settings)
    result = health._check_mavlink()
    assert str(result.status) == "OK", result.detail

    for d in ("D1", "D2", "D3"):
        adapters.get(d).stop_streaming()
    await asyncio.sleep(settings.connection.heartbeat_degraded_s + 0.2)
    result = health._check_mavlink()
    assert str(result.status) in ("FAILED", "DEGRADED") and "MAVLink traffic" in result.detail


async def test_alert_text_follows_what_is_actually_missing(safety_engine: SafetyEngine) -> None:
    def stale(missing: list[str]) -> Condition:
        return Condition(dedupe_key="freshness:D1", category=__import__(
            "app.core.enums", fromlist=["AlertCategory"]).AlertCategory.TELEMETRY_FRESHNESS,
            severity=AlertSeverity.CRITICAL, code="TELEMETRY_STALE",
            message=f"D1 telemetry incomplete (missing: {', '.join(missing)})",
            drone_id="D1", evidence={"stale": [], "missing": missing})

    await safety_engine._reconcile([stale(["position", "battery", "gps", "flight_mode"])])
    await safety_engine._reconcile([stale(["position", "battery"])])
    active = [a for a in safety_engine.active_alerts() if a.get("code") == "TELEMETRY_STALE"]
    assert len(active) == 1
    assert "gps" not in active[0]["message"] and "position, battery" in active[0]["message"]


async def test_expired_stream_is_stored_as_null_not_its_last_value(
    live_fleet, bus, settings, monkeypatch
) -> None:
    """Bench, D1 without GPS: velocity arrived once, then stopped. The history
    stored ground speed 0.0 every sample for minutes while the screen said NO
    DATA, and the chart drew it as a real line. An expired stream is NULL."""
    import contextlib
    import time
    import uuid

    import app.services.telemetry_service as ts
    from app.services.telemetry_service import TelemetryService, _SampleGate

    added = []

    class _Session:
        def add(self, row):
            added.append(row)

        async def flush(self):
            pass

    @contextlib.asynccontextmanager
    async def _scope():
        yield _Session()

    monkeypatch.setattr(ts, "session_scope_optional", _scope)
    service = TelemetryService(live_fleet, bus, settings)
    monkeypatch.setattr(live_fleet, "drone_uuid", lambda _d: uuid.uuid4())

    state = live_fleet.state("D1")
    _, stale_s = live_fleet.policy.limits("velocity")
    state.velocity.monotonic_at = time.monotonic() - stale_s - 5  # expired
    assert state.velocity.value is not None

    await service._persist(state, _SampleGate(), time.monotonic())
    row = added[-1]
    assert row.freshness["velocity"] == "NO_DATA"
    assert row.ground_speed_mps is None and row.vertical_speed_mps is None
    # streams that are live are still recorded
    assert row.roll_deg is not None


async def test_state_snapshot_stores_expired_streams_as_null(
    live_fleet, bus, settings, monkeypatch
) -> None:
    """The periodic state snapshot had the same flaw as the samples."""
    import contextlib
    import time
    import uuid

    import app.services.telemetry_service as ts
    from app.services.telemetry_service import TelemetryService

    added = []

    class _Session:
        def add(self, row):
            added.append(row)

    @contextlib.asynccontextmanager
    async def _scope():
        yield _Session()

    monkeypatch.setattr(ts, "session_scope_optional", _scope)
    monkeypatch.setattr(live_fleet, "drone_uuid", lambda _d: uuid.uuid4())
    service = TelemetryService(live_fleet, bus, settings)

    state = live_fleet.state("D1")
    _, stale_s = live_fleet.policy.limits("velocity")
    state.velocity.monotonic_at = time.monotonic() - stale_s - 5
    await service.snapshot_fleet_state()
    row = next(r for r in added if r.freshness["velocity"] == "NO_DATA")
    assert row.ground_speed_mps is None


async def test_autopilot_status_text_is_readable_and_not_repeated(
    connection_manager, bus, collected_events
) -> None:
    """Bench: the timeline filled with 989 rows reading only "Autopilot status
    text -- Mission event": ArduPilot repeats pre-arm failures every 30 s and
    the entry never carried the text. Now: the text is the message, and a
    repeat of the same text is not re-recorded for STATUS_TEXT_REPEAT_S."""
    from app.drone.types import StatusText
    from app.realtime.event_bus import EventType

    conn = connection_manager._connections["D1"]
    for _ in range(5):
        conn._on_status_text(StatusText("CRITICAL", "PreArm: Compass not healthy"))
    conn._on_status_text(StatusText("CRITICAL", "PreArm: RC not found"))
    await asyncio.sleep(0.05)

    texts = [e.payload["message"] for e in collected_events
             if e.type is EventType.MISSION_EVENT
             and e.payload.get("event_type") == "AUTOPILOT_STATUS_TEXT"]
    assert texts == ["D1: PreArm: Compass not healthy", "D1: PreArm: RC not found"]
    # the live state still received every message (pre-arm list)
    assert len(conn.state.status_texts) >= 6

    # after the repeat window the same text is recorded again
    conn._status_text_logged["PreArm: Compass not healthy"] -= conn.STATUS_TEXT_REPEAT_S + 1
    conn._on_status_text(StatusText("CRITICAL", "PreArm: Compass not healthy"))
    await asyncio.sleep(0.05)
    again = [e for e in collected_events if e.payload.get("text") == "PreArm: Compass not healthy"]
    assert len(again) == 2

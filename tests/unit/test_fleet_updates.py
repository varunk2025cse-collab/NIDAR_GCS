"""Live fleet updates reach subscribers without a manual refresh (Phase 2.2).

Telemetry from a link becomes a TELEMETRY_UPDATED event carrying the full
aircraft card on the fleet channel, which the WebSocket manager forwards to
the console. The source is the FakeDroneAdapter test double.
"""

from __future__ import annotations

import asyncio

from app.realtime.event_bus import Channel, EventType
from app.services.telemetry_service import TelemetryService


async def test_telemetry_is_published_as_a_card_on_the_fleet_channel(
    live_fleet, bus, settings, collected_events
) -> None:
    TelemetryService(live_fleet, bus, settings).install()
    await asyncio.sleep(0.3)

    updates = [e for e in collected_events if e.type == EventType.TELEMETRY_UPDATED]
    assert updates, "telemetry must be pushed, not only polled"
    event = updates[-1]
    assert Channel.FLEET in event.channels()
    card = event.payload
    for field in ("connection_state", "identity_status", "armed", "armed_status",
                  "in_air", "in_air_status", "landed_state", "battery_status", "position_status"):
        assert field in card, f"card is missing {field}"
    assert card["identity_status"] == "NOT_PROBED"  # unit fleet runs with the probe off
    assert card["battery_status"] == "FRESH"


async def test_published_card_follows_rejected_telemetry(
    live_fleet, adapters, bus, settings, collected_events
) -> None:
    """When the aircraft starts sending an unusable position, the next card
    published says NO_DATA -- it does not keep pushing the old fix."""
    from app.drone.types import Position

    TelemetryService(live_fleet, bus, settings).install()
    adapters.get("D1").current_position = Position(float("nan"), float("nan"), None, None)
    await asyncio.sleep(0.4)
    d1 = [e.payload for e in collected_events
          if e.type == EventType.TELEMETRY_UPDATED and e.drone_id == "D1"]
    assert d1[-1]["latitude"] is None
    assert d1[-1]["position_status"] == "NO_DATA"

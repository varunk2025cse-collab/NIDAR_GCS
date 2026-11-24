"""The timeline subscriber must not re-persist events their emitter already wrote.

Survivor and sector state changes record their timeline entry inside the same
transaction as the change, then publish to the bus. Before this guard the bus
subscriber wrote a second copy, so every such event appeared twice in the
mission record an operator reviews afterwards.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.realtime.event_bus import Event, EventType
from app.services.event_service import TIMELINE_HANDLED, EventService


class _Bus:
    def on(self, *_: Any) -> None:
        pass


def _service() -> tuple[EventService, list[dict[str, Any]]]:
    service = EventService(_Bus())  # type: ignore[arg-type]
    calls: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        calls.append(kwargs)

    service.record = record  # type: ignore[method-assign]
    service.register(lambda _d: None, lambda _m: None)
    return service, calls


def test_event_already_persisted_by_emitter_is_skipped() -> None:
    service, calls = _service()
    event = Event(
        type=EventType.SURVIVOR_CONFIRMED,
        payload={"survivor_code": "S001", TIMELINE_HANDLED: True},
    )
    asyncio.run(service._on_event(event))
    assert calls == []


def test_event_without_marker_is_persisted_once() -> None:
    service, calls = _service()
    event = Event(type=EventType.DELIVERY_UPDATED, payload={"message": "D1 en route"})
    asyncio.run(service._on_event(event))
    assert len(calls) == 1
    assert calls[0]["message"] == "D1 en route"

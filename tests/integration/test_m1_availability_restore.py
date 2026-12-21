"""M-1: aircraft availability survives a GCS restart.

The reassignment service keeps availability in memory; on start it asks the
store for each aircraft's last recorded SCOUT_AVAILABILITY_CHANGED, which the
timeline keeps. That query is PostgreSQL-specific (DISTINCT ON over a JSONB
field), so it is checked here against the integration database only (the
fixture refuses nidar_gcs_test, the bench and production databases).
SYNTHETIC — INTEGRATION ONLY.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta

from app.services.reassignment_store import DbReassignmentStore
from app.services.scout_availability import Availability, Transition
from tests.integration.test_orchestrator_lifecycle import _drone, h  # noqa: F401  (fixture)

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


AVAILABILITY_EVENT = "SCOUT_AVAILABILITY_CHANGED"


async def _transition(harness, session, row, frm, to, at, *, event_type=AVAILABILITY_EVENT):
    t = Transition(at=at, from_state=frm, to_state=to, reason="synthetic", evidence={})
    await harness.events.record(event_type=event_type,
                                message=f"SYNTHETIC {row.drone_id} {to}",
                                drone_uuid=row.id, data=t.as_dict(), occurred_at=at,
                                session=session)


async def test_the_last_recorded_availability_of_each_aircraft_is_returned(h):  # noqa: F811
    async with h.scope() as session:
        a = await _drone(h, session, "SYN-M1-A")
        b = await _drone(h, session, "SYN-M1-B")
        await _drone(h, session, "SYN-M1-C")  # never changed: absent, not guessed
        # Written out of time order: the newest by occurred_at must win.
        await _transition(h, session, a, Availability.DEGRADED, Availability.UNAVAILABLE,
                          T0 + timedelta(seconds=20))
        await _transition(h, session, a, Availability.AVAILABLE, Availability.DEGRADED, T0)
        await _transition(h, session, b, Availability.UNAVAILABLE, Availability.RECOVERED,
                          T0 + timedelta(seconds=5))
        # Other timeline entries about the same aircraft are not availability.
        await _transition(h, session, a, Availability.UNAVAILABLE, Availability.AVAILABLE,
                          T0 + timedelta(seconds=60), event_type="SECTOR_REASSIGNMENT_UPDATED")

    last = await h.store.last_availability()

    assert set(last) == {"SYN-M1-A", "SYN-M1-B"}
    assert last["SYN-M1-A"] == ("UNAVAILABLE", T0 + timedelta(seconds=20))
    assert last["SYN-M1-B"] == ("RECOVERED", T0 + timedelta(seconds=5))


async def test_an_unreadable_history_is_unknown_not_empty(h):  # noqa: F811
    @contextlib.asynccontextmanager
    async def broken():
        raise ConnectionError("synthetic: database unreachable")
        yield  # pragma: no cover

    store = DbReassignmentStore(h.fleet, session_factory=broken)

    # None (unknown) leaves trackers as before; {} would claim "no history".
    assert await store.last_availability() is None

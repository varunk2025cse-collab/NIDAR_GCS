"""Remediation: timeline stamps never repeat, so events keep their order.

On a coarse Windows clock two events written within one tick used to share a
timestamp and then sort by random UUID in the timeline and evidence chain.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from app.core.event_clock import event_time
from app.realtime.event_bus import Event


def test_stamps_strictly_increase_even_within_one_clock_tick() -> None:
    stamps = [event_time() for _ in range(5000)]   # far faster than any clock tick
    assert all(b > a for a, b in zip(stamps, stamps[1:], strict=False))


def test_stamps_stay_on_real_time() -> None:
    before = datetime.now(UTC)
    stamp = event_time()
    after = datetime.now(UTC)
    # never earlier than real time; at most a few microseconds of nudge ahead
    assert before <= stamp <= after + timedelta(milliseconds=50)
    assert stamp.tzinfo is UTC


def test_stamps_are_unique_across_threads() -> None:
    out: list[datetime] = []
    lock = threading.Lock()

    def take() -> None:
        mine = [event_time() for _ in range(500)]
        with lock:
            out.extend(mine)

    threads = [threading.Thread(target=take) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(out)) == len(out) == 4000


def test_bus_events_use_the_same_clock() -> None:
    first, second = Event(type="X"), Event(type="Y")
    assert second.occurred_at > first.occurred_at

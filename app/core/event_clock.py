"""One strictly increasing wall clock for timeline timestamps.

The mission timeline and the survivor evidence chain are ordered by
``occurred_at``. On Windows the system clock can tick as coarsely as every
~15.6 ms, so events written in quick succession -- LOST, DETECTED and
CONFIRMED inside one transaction -- could share a timestamp and then sort by
their random UUIDs: the record would show them in the wrong order.

``event_time()`` returns the current UTC time, nudged forward by a microsecond
when it would not be later than the previous stamp, so stamps from this
process never repeat and always follow the order the events happened in. The
nudge is at most a few microseconds per event and never moves a stamp
backwards.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

_lock = threading.Lock()
_last: datetime | None = None
_STEP = timedelta(microseconds=1)


def event_time() -> datetime:
    global _last
    with _lock:
        now = datetime.now(UTC)
        if _last is not None and now <= _last:
            now = _last + _STEP
        _last = now
        return now

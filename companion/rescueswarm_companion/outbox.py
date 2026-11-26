"""Durable outbox: detections survive link loss, power cycles and retries.

SQLite (WAL), one row per detection id. The detection id is the GCS's
idempotency key, so a retry after a lost response is recognised by the GCS as
the same event and never becomes a second survivor.

States: PENDING -> SENT (GCS accepted or recognised it) | REJECTED (the GCS
refused it permanently; kept for the operator, never retried) | DEAD (gave up
after ``max_attempts``). Evidence upload is tracked separately.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SCHEMA = """
create table if not exists outbox (
  detection_id text primary key,
  created_at real not null,
  payload text not null,
  evidence_path text,
  state text not null default 'PENDING',
  attempts integer not null default 0,
  next_attempt_at real not null,
  last_error text,
  evidence_state text not null default 'NONE',
  gcs_response text
);
create index if not exists ix_outbox_due on outbox(state, next_attempt_at);
"""


@dataclass(slots=True)
class OutboxItem:
    detection_id: str
    payload: dict[str, Any]
    evidence_path: str | None
    attempts: int
    created_at: float
    evidence_state: str
    state: str


class Outbox:
    def __init__(self, path: str | Path, retry_initial_s: float = 1.0,
                 retry_max_s: float = 60.0, max_attempts: int = 1000) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("pragma journal_mode=wal")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()
        self.retry_initial_s, self.retry_max_s, self.max_attempts = \
            retry_initial_s, retry_max_s, max_attempts

    def put(self, payload: dict[str, Any], evidence_path: str | None) -> bool:
        """Queue an event. False if this detection id is already queued."""
        with self._lock:
            cur = self._db.execute(
                "insert or ignore into outbox(detection_id, created_at, payload, "
                "evidence_path, next_attempt_at, evidence_state) values (?,?,?,?,?,?)",
                (payload["detection_id"], time.time(), json.dumps(payload), evidence_path,
                 0.0, "PENDING" if evidence_path else "NONE"))
            return cur.rowcount == 1

    def due(self, now: float | None = None, limit: int = 20) -> list[OutboxItem]:
        now = time.time() if now is None else now
        with self._lock:
            rows = self._db.execute(
                "select detection_id, payload, evidence_path, attempts, created_at, "
                "evidence_state, state from outbox where (state='PENDING' or (state='SENT' and "
                "evidence_state='PENDING')) and next_attempt_at <= ? order by created_at "
                "limit ?", (now, limit)).fetchall()
        return [OutboxItem(r[0], json.loads(r[1]), r[2], r[3], r[4], r[5], r[6])
                for r in rows]

    def sent(self, detection_id: str, response: dict[str, Any] | None) -> None:
        with self._lock:
            self._db.execute("update outbox set state='SENT', gcs_response=?, last_error=null "
                             "where detection_id=?", (json.dumps(response), detection_id))

    def evidence_sent(self, detection_id: str) -> None:
        with self._lock:
            self._db.execute("update outbox set evidence_state='SENT' where detection_id=?",
                             (detection_id,))

    def rejected(self, detection_id: str, reason: str) -> None:
        with self._lock:
            self._db.execute("update outbox set state='REJECTED', last_error=? where "
                             "detection_id=?", (reason[:500], detection_id))

    def retry_later(self, detection_id: str, attempts: int, reason: str,
                    now: float | None = None) -> None:
        now = time.time() if now is None else now
        delay = min(self.retry_max_s, self.retry_initial_s * (2 ** min(attempts, 16)))
        state = "DEAD" if attempts + 1 >= self.max_attempts else None
        with self._lock:
            self._db.execute(
                "update outbox set attempts=attempts+1, next_attempt_at=?, last_error=?"
                + (", state='DEAD'" if state else "") + " where detection_id=?",
                (now + delay, reason[:500], detection_id))

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("select state, count(*) from outbox group by state")
            return {state: n for state, n in rows.fetchall()}

    def close(self) -> None:
        self._db.close()

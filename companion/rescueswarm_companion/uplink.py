"""Delivery of queued detections to the GCS.

    POST /api/v1/survivors/events                       (detection, JSON)
    PUT  /api/v1/survivors/events/{id}/evidence         (JPEG + X-Evidence-Sha256)

Authenticated per aircraft with ``X-Drone-Id`` + ``X-Api-Key`` (the GCS binds
the key to the drone id). TLS is verified by default.

Response handling -- what makes retries safe:

* 201                -> SENT.
* 409 / duplicate     -> SENT (the GCS already has it; idempotent on detection id).
* 422 / 400 / 403     -> REJECTED: the GCS refused this event on its merits
                         (stale, outside the fence, invalid). Retrying would not
                         change that; the reason is kept.
* 401                 -> retried (credentials may be fixed), logged loudly.
* 5xx, timeout, network down -> retried with exponential backoff.

This client has no endpoint for anything else. The detection interface cannot
command an aircraft.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from rescueswarm_companion.outbox import Outbox

EVENTS_PATH = "/api/v1/survivors/events"


class GcsUplink:
    def __init__(self, base_url: str, drone_id: str, api_key: str, outbox: Outbox,
                 verify: bool | str = True, timeout_s: float = 5.0,
                 client: httpx.Client | None = None) -> None:
        self.drone_id = drone_id
        self.outbox = outbox
        self._client = client or httpx.Client(base_url=base_url, verify=verify,
                                              timeout=timeout_s)
        self._headers = {"X-Drone-Id": drone_id, "X-Api-Key": api_key}
        self.stats = {"sent": 0, "duplicates": 0, "rejected": 0, "retries": 0,
                      "evidence_sent": 0, "latency_ms": []}

    def flush(self, now: float | None = None) -> int:
        """Try every due item once. Returns the number of events delivered this pass."""
        delivered = 0
        for item in self.outbox.due(now):
            if item.state == "PENDING":
                payload = dict(item.payload)
                payload["sent_at"] = datetime.now(UTC).isoformat()
                # Held back by a failed attempt or a queue backlog: tell the GCS,
                # which then judges it with the pose recorded at capture.
                payload["buffered"] = item.attempts > 0 or _capture_age_s(payload) > 5.0
                if not self._post_event(item.detection_id, payload, item.attempts):
                    continue
                delivered += 1
            if item.evidence_path and item.evidence_state == "PENDING":
                self._put_evidence(item.detection_id, Path(item.evidence_path), item.attempts)
        return delivered

    def _post_event(self, detection_id: str, payload: dict[str, Any], attempts: int) -> bool:
        started = time.perf_counter()
        try:
            r = self._client.post(EVENTS_PATH, json=payload, headers=self._headers)
        except httpx.HTTPError as exc:
            self.stats["retries"] += 1
            self.outbox.retry_later(detection_id, attempts, f"network: {exc}")
            return False
        self.stats["latency_ms"].append(round((time.perf_counter() - started) * 1000, 1))
        if r.status_code in (200, 201):
            self.stats["sent"] += 1
            self.outbox.sent(detection_id, r.json())
            return True
        body = _text(r)
        if r.status_code == 409 or "already ingested" in body:
            self.stats["duplicates"] += 1
            self.outbox.sent(detection_id, {"duplicate": True, "body": body})
            return True
        if r.status_code in (400, 403, 404, 422):
            self.stats["rejected"] += 1
            self.outbox.rejected(detection_id, f"{r.status_code}: {body}")
            return False
        self.stats["retries"] += 1
        self.outbox.retry_later(detection_id, attempts, f"{r.status_code}: {body}")
        return False

    def _put_evidence(self, detection_id: str, path: Path, attempts: int) -> None:
        import hashlib

        if not path.exists():
            self.outbox.evidence_sent(detection_id)  # nothing to send; do not loop
            return
        data = path.read_bytes()
        headers = {**self._headers, "Content-Type": "image/jpeg",
                   "X-Evidence-Sha256": hashlib.sha256(data).hexdigest()}
        try:
            r = self._client.put(f"{EVENTS_PATH}/{detection_id}/evidence", content=data,
                                 headers=headers)
        except httpx.HTTPError as exc:
            self.outbox.retry_later(detection_id, attempts, f"evidence network: {exc}")
            return
        if r.status_code in (200, 201):
            self.stats["evidence_sent"] += 1
            self.outbox.evidence_sent(detection_id)
        elif r.status_code >= 500:
            self.outbox.retry_later(detection_id, attempts, f"evidence {r.status_code}")
        else:
            self.outbox.evidence_sent(detection_id)  # refused for good; keep the file

    def close(self) -> None:
        self._client.close()


def _capture_age_s(payload: dict[str, Any]) -> float:
    try:
        captured = datetime.fromisoformat(str(payload["timestamp"]))
    except (KeyError, ValueError):
        return 0.0
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=UTC)
    return (datetime.now(UTC) - captured).total_seconds()


def _text(r: httpx.Response) -> str:
    try:
        return str(r.json())[:400]
    except Exception:
        return r.text[:400]

"""Companion app -> GCS detection interface, end to end over HTTP.

The companion's own code (companion/rescueswarm_companion: geolocation, v1
message builder, outbox, uplink) talks HTTP to the GCS's real survivors router,
DetectionEventRequest schema, companion authentication, SurvivorEventIngestion
and DetectionValidator. Only the survivor *database* layer is replaced by a
recorder (unit tests run without PostgreSQL; tests/integration covers it).

Evidence class: UNIT/CONTRACT (no camera, no aircraft, no ArduPilot).
"""

from __future__ import annotations

import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app.ai.detection_validator import DetectionValidator
from app.ai.survivor_event_ingestion import SurvivorEventIngestion
from app.api import survivors as survivors_api
from app.api.deps import get_session
from app.core.enums import MissionState
from app.core.exceptions import GCSError
from app.core.geo import haversine_m
from app.models.mission import Mission
from app.services.geofence_service import GeofenceService

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "companion"))

from rescueswarm_companion.camera import Frame  # noqa: E402
from rescueswarm_companion.config import CameraConfig  # noqa: E402
from rescueswarm_companion.detector import Detection  # noqa: E402
from rescueswarm_companion.geolocate import project  # noqa: E402
from rescueswarm_companion.messages import build_message  # noqa: E402
from rescueswarm_companion.outbox import Outbox  # noqa: E402
from rescueswarm_companion.pose import VehiclePose  # noqa: E402
from rescueswarm_companion.uplink import GcsUplink  # noqa: E402

KEYS = {"D1": "d1-companion-key-0123456789abcdef", "D2": "d2-companion-key-0123456789abcdef"}
CAM = CameraConfig(camera_id="cam0", horizontal_fov_deg=80, vertical_fov_deg=60)
MISSION_ID = uuid.uuid4()


class RecordingSurvivors:
    """Stands in for the database-backed survivor manager; merges within 25 m."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.survivors: list[tuple[float, float, Any]] = []
        self.lock = threading.Lock()

    async def ingest_detection(self, session: Any, **kw: Any) -> Any:
        with self.lock:
            self.calls.append(kw)
            match = next((s for s in self.survivors
                          if haversine_m(s[0], s[1], kw["latitude"], kw["longitude"]) < 25), None)
            if match is None:
                code = f"S-{len(self.survivors) + 1:03d}"
                survivor = SimpleNamespace(id=uuid.uuid4(), survivor_code=code, state="DETECTED")
                self.survivors.append((kw["latitude"], kw["longitude"], survivor))
            else:
                survivor = match[2]
        from app.services.survivor_manager import IngestResult

        detection = SimpleNamespace(id=uuid.uuid4(),
                                    external_detection_id=kw["external_detection_id"])
        return IngestResult(detection=detection, survivor=survivor, created_new=match is None,
                            warnings=list(kw.get("warnings") or []))

    async def record_rejected_detection(self, session: Any, **kw: Any) -> None:
        self.calls.append({"rejected": True, **kw})


class FakeSession:
    async def get(self, model: Any, key: Any) -> Any:
        return Mission(id=MISSION_ID, name="t", state=MissionState.SEARCHING,
                       search_altitude_m=40, delivery_altitude_m=20, max_duration_s=1800)


@pytest.fixture
def gcs(live_fleet, settings, monkeypatch, tmp_path):
    settings = settings.model_copy(update={"companion_api_keys": KEYS})
    settings.survivor.evidence_dir = str(tmp_path / "evidence")
    import app.api.survivors as api_mod
    import app.core.security as security

    monkeypatch.setattr(security, "get_settings", lambda: settings)
    monkeypatch.setattr(api_mod, "get_settings", lambda: settings)
    for drone in ("D1", "D2", "D3"):
        live_fleet.assign_mission(drone, str(MISSION_ID))
    recorder = RecordingSurvivors()
    ingestion = SurvivorEventIngestion(
        live_fleet, recorder, DetectionValidator(settings, GeofenceService(settings)), settings)
    app = FastAPI()
    app.state.container = SimpleNamespace(ingestion=ingestion, fleet=live_fleet)

    async def session():
        yield FakeSession()

    app.dependency_overrides[get_session] = session

    from app.main import gcs_error_handler, validation_error_handler

    app.add_exception_handler(GCSError, gcs_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.include_router(survivors_api.router, prefix="/api/v1")
    return SimpleNamespace(client=TestClient(app, base_url="https://gcs"), recorder=recorder,
                           settings=settings)


def _pose(drone: int = 1) -> VehiclePose:
    return VehiclePose(100.0, 11.04 + 0.001 * drone, 77.06, 40.0, 1.0, -2.0, 30.0, 3, 14, 1.2)


def _message(drone: str = "D1", *, ago_s: float = 1.0, pose: bool = True,
             companion_fix: bool = True, x: float = 700, n: int = 1) -> dict[str, Any]:
    frame = Frame(__import__("numpy").zeros((720, 1280, 3), "uint8"),
                  datetime.now(UTC) - timedelta(seconds=ago_s), 100.0, n, "cam0", "test")
    det = Detection(x, 300, x + 30, 360, 0.82, 0)
    p = _pose(int(drone[1])) if pose else None
    fix, reason = project(*det.foot_point, 1280, 720, CAM, p) if companion_fix else (None, "")
    return build_message(drone_id=drone, detection_id=f"{drone}-{uuid.uuid4().hex[:8]}",
                         frame=frame, det=det, status="POSSIBLE_SURVIVOR",
                         track_id=f"{drone}-T1", camera=CAM, pose=p, fix=fix,
                         geo_reason=reason, model_name="yolox-nano-coco",
                         model_version="0.1.1rc0", evidence=None,
                         track_frames=3)  # the pipeline sends only after min_hits (3)


def _send(gcs: Any, msg: dict[str, Any], drone: str = "D1", key: str | None = None,
          tmp: Path | None = None) -> tuple[Outbox, GcsUplink]:
    box = Outbox((tmp or Path(".")) / f"{uuid.uuid4().hex}.sqlite3", retry_initial_s=0)
    box.put(msg, None)
    up = GcsUplink("https://gcs", drone, key or KEYS[drone], box, client=gcs.client)
    up.flush()
    return box, up


def test_companion_event_is_accepted_and_located_with_the_pose_at_capture(gcs, tmp_path):
    msg = _message()
    box, up = _send(gcs, msg, tmp=tmp_path)
    assert box.counts() == {"SENT": 1}, box.due()
    call = gcs.recorder.calls[-1]
    assert call["latitude"] == msg["latitude"] and call["longitude"] == msg["longitude"]
    assert call["drone_position"] == (msg["vehicle_pose"]["latitude"],
                                      msg["vehicle_pose"]["longitude"]), \
        "the GCS used the pose recorded at capture, not the live position"
    assert call["estimated_accuracy_m"] >= msg["estimated_accuracy_m"] - 1e-6
    assert call["geolocation_method"] == "COMPANION_FLAT_EARTH_PINHOLE"
    payload = call["payload"]["event"]
    assert payload["tracking_id"] == "D1-T1" and payload["schema_version"] == "2"
    assert payload["track_frames"] == 3 and payload["track_best_confidence"] == 0.82
    assert payload["bbox"] == msg["bbox"] and payload["sent_at"]


def test_gcs_projection_of_the_pixel_agrees_with_the_companion(gcs, tmp_path):
    companion = _message()
    pixel_only = {k: v for k, v in _message().items()
                  if k not in ("latitude", "longitude", "estimated_accuracy_m")}
    pixel_only["geolocation_method"] = "UNGEOLOCATED"
    box, _ = _send(gcs, pixel_only, tmp=tmp_path)
    assert box.counts() == {"SENT": 1}
    call = gcs.recorder.calls[-1]
    gap = haversine_m(call["latitude"], call["longitude"], companion["latitude"],
                      companion["longitude"])
    assert gap <= call["estimated_accuracy_m"] + companion["estimated_accuracy_m"], gap


def test_buffered_late_event_needs_the_pose_at_capture(gcs, tmp_path):
    late = _message(ago_s=600)
    late["buffered"] = True
    box, _ = _send(gcs, late, tmp=tmp_path)
    assert box.counts() == {"SENT": 1}
    assert any("offline buffer" in w for w in gcs.recorder.calls[-1]["warnings"])
    no_pose = _message(ago_s=600, pose=False, companion_fix=False)
    no_pose["latitude"], no_pose["longitude"] = 11.041, 77.061
    box, _ = _send(gcs, no_pose, tmp=tmp_path)
    assert box.counts() == {"REJECTED": 1}, "late without a pose at capture is not evidence"


def test_old_pixel_only_event_is_never_projected_with_the_live_position(gcs, tmp_path):
    msg = _message(ago_s=30, pose=False, companion_fix=False)
    box, _ = _send(gcs, msg, tmp=tmp_path)
    assert box.counts() == {"REJECTED": 1}
    with sqlite_row(box) as err:
        assert "NO_POSE_AT_CAPTURE" in err or "pose" in err


class sqlite_row:  # noqa: N801 - tiny context helper
    def __init__(self, box: Outbox) -> None:
        self.box = box

    def __enter__(self) -> str:
        row = self.box._db.execute("select last_error from outbox").fetchone()
        return row[0] or ""

    def __exit__(self, *exc: Any) -> None:
        return None


def test_a_scout_cannot_post_as_another_aircraft(gcs, tmp_path):
    msg = _message("D2")
    box, _ = _send(gcs, msg, drone="D1", tmp=tmp_path)  # D1's key, D2 in the body
    assert box.counts() == {"REJECTED": 1}
    assert not any(c.get("drone_id") == "D2" for c in gcs.recorder.calls)


def test_wrong_key_is_retried_not_accepted(gcs, tmp_path):
    box, up = _send(gcs, _message(), key="wrong-key-wrong-key-wrong-key", tmp=tmp_path)
    assert box.counts() == {"PENDING": 1} and up.stats["retries"] == 1
    assert gcs.recorder.calls == []


@pytest.mark.parametrize("field,value", [
    ("latitude", 95.0), ("longitude", -200.0), ("confidence", 1.5),
    ("bbox", [10, 10, 5, 5]), ("bbox", [0, 0, 2000, 50]), ("pixel_x", 5000),
])
def test_malformed_or_impossible_values_are_refused(gcs, tmp_path, field, value):
    msg = _message()
    msg[field] = value
    box, _ = _send(gcs, msg, tmp=tmp_path)
    assert box.counts() == {"REJECTED": 1}
    assert gcs.recorder.calls == []


def test_retransmission_reaches_the_gcs_with_the_same_detection_id(gcs, tmp_path):
    msg = _message()
    box = Outbox(tmp_path / "o.sqlite3", retry_initial_s=0)
    box.put(msg, None)
    box.put(msg, None)  # pipeline re-queues: still one row
    GcsUplink("https://gcs", "D1", KEYS["D1"], box, client=gcs.client).flush()
    ids = [c["external_detection_id"] for c in gcs.recorder.calls]
    assert ids == [msg["detection_id"]]


def test_d1_and_d2_detections_arrive_simultaneously_and_stay_separate(gcs, tmp_path):
    msgs = {d: [_message(d, n=i, x=200 + 80 * i) for i in range(5)] for d in ("D1", "D2")}

    def run(drone: str) -> None:
        box = Outbox(tmp_path / f"{drone}.sqlite3", retry_initial_s=0)
        for m in msgs[drone]:
            box.put(m, None)
        GcsUplink("https://gcs", drone, KEYS[drone], box, client=gcs.client).flush()

    threads = [threading.Thread(target=run, args=(d,)) for d in ("D1", "D2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    by_drone: dict[str, set[str]] = {}
    for c in gcs.recorder.calls:
        by_drone.setdefault(c["drone_id"], set()).add(c["external_detection_id"])
    for d in ("D1", "D2"):
        assert by_drone[d] == {m["detection_id"] for m in msgs[d]}
    d1 = [c for c in gcs.recorder.calls if c["drone_id"] == "D1"]
    assert all(c["drone_position"][0] == pytest.approx(11.041) for c in d1)


def test_repeated_sightings_merge_into_one_survivor(gcs, tmp_path):
    for i in range(3):
        _send(gcs, _message(n=i), tmp=tmp_path)
    assert len(gcs.recorder.survivors) == 1


def test_evidence_upload_is_hash_checked_and_idempotent(gcs, tmp_path):
    import hashlib

    data = b"\xff\xd8\xff\xe0" + b"jpeg-bytes" * 50
    sha = hashlib.sha256(data).hexdigest()
    headers = {"X-Drone-Id": "D1", "X-Api-Key": KEYS["D1"], "Content-Type": "image/jpeg"}
    url = "/api/v1/survivors/events/D1-abc123/evidence"
    bad = gcs.client.put(url, content=data, headers={**headers, "X-Evidence-Sha256": "0" * 64})
    assert bad.status_code == 422
    ok = gcs.client.put(url, content=data, headers={**headers, "X-Evidence-Sha256": sha})
    assert ok.status_code == 201 and ok.json()["reference"] == "evidence:D1/D1-abc123"
    stored = Path(gcs.settings.survivor.evidence_dir) / "D1" / "D1-abc123.jpg"
    assert stored.read_bytes() == data
    again = gcs.client.put(url, content=data, headers={**headers, "X-Evidence-Sha256": sha})
    assert again.status_code == 201
    other = data + b"x"
    clash = gcs.client.put(url, content=other, headers={
        **headers, "X-Evidence-Sha256": hashlib.sha256(other).hexdigest()})
    assert clash.status_code == 409
    traversal = gcs.client.put("/api/v1/survivors/events/..%2F..%2Fx/evidence", content=data,
                               headers={**headers, "X-Evidence-Sha256": sha})
    assert traversal.status_code in (404, 422)


def test_companion_with_a_wrong_clock_is_corrected_not_refused(gcs, tmp_path):
    """No NTP/GPS time in the field: the companion clock runs 10 minutes fast."""
    skew = timedelta(minutes=10)
    msg = _message()
    msg["timestamp"] = (datetime.fromisoformat(msg["timestamp"]) + skew).isoformat()
    msg["sent_at"] = (datetime.now(UTC) + skew).isoformat()
    r = gcs.client.post("/api/v1/survivors/events", json=msg,
                        headers={"X-Drone-Id": "D1", "X-Api-Key": KEYS["D1"]})
    assert r.status_code == 201, r.text
    call = gcs.recorder.calls[-1]
    assert abs((call["detected_at"] - datetime.now(UTC)).total_seconds()) < 30
    assert any("clock is off" in w for w in call["warnings"])
    raw = call["payload"]["event"]["extra"]
    assert raw["companion_clock_offset_s"] < -590


def test_without_sent_at_a_future_timestamp_is_still_refused(gcs):
    msg = _message()
    msg["timestamp"] = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    msg["schema_version"] = "0"
    msg.pop("sent_at", None)
    r = gcs.client.post("/api/v1/survivors/events", json=msg,
                        headers={"X-Drone-Id": "D1", "X-Api-Key": KEYS["D1"]})
    assert r.status_code == 422 and "future" in r.text

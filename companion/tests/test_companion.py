"""Companion detection pipeline tests.

Evidence classes, kept apart:
* MODEL INFERENCE  -- the real YOLOX ONNX model on one public COCO photograph
  (ground-level, indoor). Proves the inference pipeline runs and decodes
  correctly. It says nothing about aerial, flood, water or night accuracy.
* UNIT             -- tracking, filtering, geolocation, outbox and uplink with
  scripted detections and a mocked GCS.
"""

from __future__ import annotations

import json
import math
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest

from rescueswarm_companion.camera import Frame, SyntheticCamera
from rescueswarm_companion.config import (
    CameraConfig,
    CompanionConfig,
    DetectorConfig,
    FilterConfig,
    TrackerConfig,
)
from rescueswarm_companion.detector import (
    Detection,
    ScriptedDetector,
    YoloxOnnxDetector,
    letterbox,
    nms,
    tiles,
)
from rescueswarm_companion.geolocate import project
from rescueswarm_companion.messages import build_message
from rescueswarm_companion.outbox import Outbox
from rescueswarm_companion.pipeline import DetectionPipeline
from rescueswarm_companion.pose import StaticPoseSource, VehiclePose
from rescueswarm_companion.tracking import IouTracker, classify, filter_detections
from rescueswarm_companion.uplink import GcsUplink

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "models" / "yolox_nano.onnx"
COCO = ROOT / "testdata" / "coco_000000397133.jpg"
CAM = CameraConfig(camera_id="cam0", horizontal_fov_deg=80, vertical_fov_deg=60)
POSE = dict(latitude=11.04, longitude=77.06, relative_altitude_m=40.0, roll_deg=0.0,
            pitch_deg=0.0, yaw_deg=0.0, gps_fix_type=3, satellites=14,
            gps_horizontal_accuracy_m=1.2)


def _frame(w: int = 1280, h: int = 720, seq: int = 1, t: float = 100.0) -> Frame:
    return Frame(np.zeros((h, w, 3), np.uint8), datetime.now(UTC), t, seq, "cam0", "test")


def _det(x: float, y: float, s: float = 0.8, size: float = 30) -> Detection:
    return Detection(x, y, x + size, y + size * 2, s, 0)


# ---------------------------------------------------------------------------
# model inference (real model, real image)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not MODEL.exists() or not COCO.exists(), reason="model/test image absent")
def test_yolox_finds_the_person_in_a_coco_photo() -> None:
    from PIL import Image

    img = np.asarray(Image.open(COCO).convert("RGB"))
    det = YoloxOnnxDetector(DetectorConfig(model_path=str(MODEL), input_size=416))
    out = det.detect(img, 0.3)
    assert out, "the person in the photo was not found"
    best = max(out, key=lambda d: d.score)
    assert best.score > 0.6 and best.class_id == 0
    h, w = img.shape[:2]
    assert 0 <= best.x0 < best.x1 <= w and 0 <= best.y0 < best.y1 <= h
    assert best.height > best.width, "a standing person is taller than wide"


@pytest.mark.skipif(not MODEL.exists(), reason="model absent")
def test_blank_frame_yields_no_person() -> None:
    det = YoloxOnnxDetector(DetectorConfig(model_path=str(MODEL), input_size=416))
    assert det.detect(np.full((480, 640, 3), 110, np.uint8), 0.3) == []


def test_letterbox_tiles_and_nms() -> None:
    canvas, scale = letterbox(np.zeros((300, 600, 3), np.uint8), 416)
    assert canvas.shape == (416, 416, 3) and abs(scale - 416 / 600) < 1e-6
    t = tiles(1080, 1920, 640, 0.2)
    assert t[0] == (0, 0, 640, 640) and max(x1 for *_, x1, _ in t) == 1920
    assert max(y1 for *_, y1 in t) == 1080
    boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]], float)
    assert nms(boxes, np.array([0.9, 0.8, 0.7]), 0.45) == [0, 2]


# ---------------------------------------------------------------------------
# filtering and tracking
# ---------------------------------------------------------------------------
def test_scores_map_to_companion_labels_never_survivor() -> None:
    f = FilterConfig(min_score=0.25, possible_survivor_score=0.5)
    assert classify(0.2, f) is None
    assert classify(0.3, f) == "UNCERTAIN"
    assert classify(0.9, f) == "POSSIBLE_SURVIVOR"
    big = Detection(0, 0, 1200, 700, 0.9, 0)
    tiny = Detection(0, 0, 3, 3, 0.9, 0)
    assert filter_detections([big, tiny, _det(10, 10)], 1280, 720, f) == [_det(10, 10)]


def test_one_person_over_many_frames_is_one_track_and_few_events() -> None:
    tr = IouTracker(TrackerConfig(min_hits=3, update_interval_s=10))
    events = 0
    for i in range(40):  # 40 frames at 5 fps = 8 s, slowly moving
        for t in tr.update([_det(100 + i, 200)]):
            if tr.due(t, now=i * 0.2):
                t.last_sent_at = i * 0.2
                events += 1
    assert len(tr.tracks) == 1 and events == 1


def test_two_people_close_together_are_two_tracks() -> None:
    tr = IouTracker(TrackerConfig())
    for i in range(5):
        tr.update([_det(100 + i, 200), _det(160 + i, 200)])
    assert len(tr.tracks) == 2


def test_flicker_below_min_hits_produces_no_event() -> None:
    tr = IouTracker(TrackerConfig(min_hits=3))
    t = tr.update([_det(10, 10)])[0]
    tr.update([])
    assert not tr.due(t, 0.0)


def test_lost_track_is_dropped_after_max_missed() -> None:
    tr = IouTracker(TrackerConfig(max_missed_frames=2))
    tr.update([_det(10, 10)])
    for _ in range(3):
        tr.update([])
    assert tr.tracks == {}


# ---------------------------------------------------------------------------
# geolocation
# ---------------------------------------------------------------------------
def test_nadir_centre_is_below_the_aircraft() -> None:
    fix, reason = project(640, 360, 1280, 720, CAM, VehiclePose(0, **POSE))
    assert reason == "ok" and fix is not None
    assert abs(fix.latitude - 11.04) < 1e-7 and abs(fix.longitude - 77.06) < 1e-7
    assert 1.0 < fix.uncertainty_m < 10


def test_image_top_is_ahead_and_error_grows_off_nadir() -> None:
    centre, _ = project(640, 360, 1280, 720, CAM, VehiclePose(0, **POSE))
    top, _ = project(640, 0, 1280, 720, CAM, VehiclePose(0, **POSE))
    assert top and centre
    north_m = (top.latitude - 11.04) * 111_320
    assert abs(north_m - 40 * math.tan(math.radians(30))) < 0.5
    assert top.uncertainty_m > centre.uncertainty_m


def test_uncertainty_grows_with_altitude() -> None:
    low, _ = project(900, 500, 1280, 720, CAM,
                     VehiclePose(0, **{**POSE, "relative_altitude_m": 20}))
    high, _ = project(900, 500, 1280, 720, CAM,
                      VehiclePose(0, **{**POSE, "relative_altitude_m": 120}))
    assert low and high and high.uncertainty_m > low.uncertainty_m


@pytest.mark.parametrize(("pose", "reason"), [
    (None, "no vehicle pose"),
    (VehiclePose(0, **{**POSE, "gps_fix_type": 2}), "below 3D"),
    (VehiclePose(0, **{**POSE, "relative_altitude_m": 0.5}), "height"),
])
def test_never_fabricates_a_position(pose, reason) -> None:
    fix, why = project(640, 360, 1280, 720, CAM, pose)
    assert fix is None and reason in why


def test_ray_above_the_horizon_is_refused() -> None:
    forward = CameraConfig(horizontal_fov_deg=80, vertical_fov_deg=60, mount_pitch_deg=0)
    fix, why = project(640, 100, 1280, 720, forward, VehiclePose(0, **POSE))
    assert fix is None and "horizon" in why


def test_missing_camera_geometry_is_refused() -> None:
    fix, why = project(640, 360, 1280, 720, CameraConfig(), VehiclePose(0, **POSE))
    assert fix is None and "field of view" in why


# ---------------------------------------------------------------------------
# messages
# ---------------------------------------------------------------------------
def test_message_keeps_image_and_ground_coordinates_apart() -> None:
    frame = _frame()
    det = _det(600, 300)
    pose = VehiclePose(100.0, **POSE)
    fix, reason = project(*det.foot_point, 1280, 720, CAM, pose)
    msg = build_message(drone_id="D1", detection_id="D1-x", frame=frame, det=det,
                        status="POSSIBLE_SURVIVOR", track_id="D1-T1", camera=CAM, pose=pose,
                        fix=fix, geo_reason=reason, model_name="m", model_version="1",
                        evidence=None, track_frames=4, track_best_confidence=0.91)
    assert msg["schema_version"] == "2" and msg["bbox"] == [600, 300, 630, 360]
    assert msg["tracking_id"] == "D1-T1"
    assert (msg["track_frames"], msg["track_best_confidence"]) == (4, 0.91)
    assert (msg["pixel_x"], msg["pixel_y"]) == (615, 359)  # foot point, not box centre
    assert msg["longitude"] < 77.06, "left of centre on a north-facing nadir camera = west"
    assert msg["estimated_accuracy_m"] > 0
    assert msg["vehicle_pose"]["satellites"] == 14
    nopose = build_message(drone_id="D1", detection_id="D1-y", frame=frame, det=det,
                           status="UNCERTAIN", track_id="D1-T1", camera=CAM, pose=None,
                           fix=None, geo_reason="no vehicle pose at capture",
                           model_name="m", model_version="1", evidence=None,
                           track_frames=3)
    assert "latitude" not in nopose and nopose["geolocation_method"] == "UNGEOLOCATED"
    assert nopose["extra"]["geolocation_reason"] == "no vehicle pose at capture"


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------
def _config(tmp: Path) -> CompanionConfig:
    cfg = CompanionConfig.from_dict({
        "camera": {"camera_id": "cam0", "kind": "synthetic", "horizontal_fov_deg": 80,
                   "vertical_fov_deg": 60, "fps_limit": 0},
        "tracker": {"min_hits": 3, "update_interval_s": 1000},
        "uplink": {"drone_id": "D1", "outbox_path": str(tmp / "o.sqlite3"),
                   "evidence_dir": str(tmp / "ev")}})
    return cfg


def test_pipeline_queues_one_event_per_person_with_evidence(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    script = {i: [_det(300 + i, 200, 0.85), _det(800, 400 + i, 0.4)] for i in range(1, 21)}
    outbox = Outbox(cfg.uplink.outbox_path)
    pipe = DetectionPipeline(cfg, ScriptedDetector(script), StaticPoseSource(**POSE), outbox,
                             "D1")
    cam = SyntheticCamera(cfg.camera, count=20)
    for frame in cam.frames():
        pipe.process(frame)
    items = outbox.due()
    statuses = sorted(i.payload["detection_status"] for i in items)
    assert statuses == ["POSSIBLE_SURVIVOR", "UNCERTAIN"], "one event per tracked person"
    for item in items:
        assert Path(item.evidence_path).exists()
        assert len(item.payload["evidence_sha256"]) == 64
        assert item.payload["latitude"] and item.payload["estimated_accuracy_m"]
    s = pipe.metrics.summary()
    assert s["frames"] == 20 and s["timings_ms"]["total"]["n"] == 20


def test_pipeline_without_pose_marks_events_ungeolocated(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    outbox = Outbox(cfg.uplink.outbox_path)
    pipe = DetectionPipeline(cfg, ScriptedDetector({i: [_det(300, 200)] for i in range(1, 6)}),
                             StaticPoseSource(), outbox, "D1")
    for frame in SyntheticCamera(cfg.camera, count=5).frames():
        pipe.process(frame)
    (item,) = outbox.due()
    assert "latitude" not in item.payload and pipe.metrics.ungeolocated == 1


def test_camera_dropout_is_reported_and_reopened(monkeypatch) -> None:
    calls = {"opened": 0}

    class FakeCap:
        def __init__(self, src) -> None:
            calls["opened"] += 1
            self.n = 0

        def isOpened(self) -> bool:  # noqa: N802
            return True

        def read(self):
            self.n += 1
            if calls["opened"] == 1 and self.n > 2:
                return False, None  # camera unplugged
            return True, np.zeros((10, 10, 3), np.uint8)

        def release(self) -> None:
            pass

    fake = types.SimpleNamespace(VideoCapture=FakeCap, COLOR_BGR2RGB=4,
                                 cvtColor=lambda img, code: img)
    monkeypatch.setitem(sys.modules, "cv2", fake)
    from rescueswarm_companion.camera import OpenCVCamera

    cam = OpenCVCamera(CameraConfig(source="0", fps_limit=0, reconnect_s=0))
    got = [f.sequence for _, f in zip(range(4), cam.frames(), strict=False)]
    assert got == [1, 2, 3, 4]
    assert cam.health.disconnects == 1 and calls["opened"] == 2


# ---------------------------------------------------------------------------
# outbox + uplink against a mocked GCS
# ---------------------------------------------------------------------------
def _event(i: int = 1) -> dict:
    return {"detection_id": f"D1-{i}", "drone_id": "D1", "confidence": 0.8,
            "schema_version": "1"}


def _uplink(outbox: Outbox, handler) -> GcsUplink:
    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://gcs")
    return GcsUplink("https://gcs", "D1", "k" * 32, outbox, client=client)


def test_network_loss_buffers_and_retransmits_the_same_event(tmp_path: Path) -> None:
    seen: list[dict] = []
    up = {"on": False}

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["on"]:
            raise httpx.ConnectError("network unreachable")
        assert req.headers["X-Drone-Id"] == "D1" and req.headers["X-Api-Key"]
        seen.append(json.loads(req.content))
        return httpx.Response(201, json={"created_new_survivor": True})

    path = tmp_path / "o.sqlite3"
    box = Outbox(path, retry_initial_s=0.0)
    box.put(_event(), None)
    assert _uplink(box, handler).flush() == 0
    box.close()
    # companion reboots; the event is still queued
    box = Outbox(path, retry_initial_s=0.0)
    assert box.counts() == {"PENDING": 1}
    up["on"] = True
    assert _uplink(box, handler).flush(now=1e12) == 1
    assert box.counts() == {"SENT": 1}
    assert seen[0]["detection_id"] == "D1-1" and seen[0]["buffered"] is True
    assert seen[0]["sent_at"]
    assert _uplink(box, handler).flush(now=1e12) == 0, "never sent twice"


def test_duplicate_and_rejection_responses_stop_retries(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if body["detection_id"] == "D1-1":
            return httpx.Response(201, json={"warnings": ["Detection was already ingested"]})
        return httpx.Response(422, json={"error": {"code": "DETECTION_TOO_OLD"}})

    box = Outbox(tmp_path / "o.sqlite3", retry_initial_s=0.0)
    box.put(_event(1), None)
    box.put(_event(2), None)
    up = _uplink(box, handler)
    up.flush()
    assert box.counts() == {"SENT": 1, "REJECTED": 1}
    assert up.flush(now=1e12) == 0


def test_server_errors_back_off(tmp_path: Path) -> None:
    box = Outbox(tmp_path / "o.sqlite3", retry_initial_s=2.0, retry_max_s=60)
    box.put(_event(), None)
    up = _uplink(box, lambda req: httpx.Response(503))
    up.flush(now=0)
    assert box.due(now=time_now() + 1) == []          # waiting
    assert len(box.due(now=time_now() + 61)) == 1     # due again
    assert box.counts() == {"PENDING": 1}


def time_now() -> float:
    import time

    return time.time()


def test_same_event_queued_twice_is_one_row(tmp_path: Path) -> None:
    box = Outbox(tmp_path / "o.sqlite3")
    assert box.put(_event(), None) is True
    assert box.put(_event(), None) is False


def test_evidence_is_uploaded_with_its_hash(tmp_path: Path) -> None:
    import hashlib

    img = tmp_path / "D1-1.jpg"
    img.write_bytes(b"\xff\xd8fakejpeg")
    puts: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT":
            puts.append(req)
        return httpx.Response(201, json={})

    box = Outbox(tmp_path / "o.sqlite3")
    box.put(_event(), str(img))
    _uplink(box, handler).flush()
    assert puts and puts[0].url.path == "/api/v1/survivors/events/D1-1/evidence"
    assert puts[0].headers["X-Evidence-Sha256"] == hashlib.sha256(img.read_bytes()).hexdigest()
    assert box.due(now=1e12) == []


def test_disk_full_while_saving_evidence_still_reports_the_detection(tmp_path, monkeypatch):
    import rescueswarm_companion.pipeline as pipeline_mod

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pipeline_mod, "save_evidence", full)
    cfg = _config(tmp_path)
    outbox = Outbox(cfg.uplink.outbox_path)
    pipe = DetectionPipeline(cfg, ScriptedDetector({i: [_det(300, 200)] for i in range(1, 6)}),
                             StaticPoseSource(**POSE), outbox, "D1")
    for frame in SyntheticCamera(cfg.camera, count=5).frames():
        pipe.process(frame)
    (item,) = outbox.due()
    assert item.evidence_path is None and item.payload["evidence_sha256"] is None
    assert pipe.metrics.evidence_failures == 1


def test_queue_failure_does_not_stop_the_pipeline(tmp_path):
    cfg = _config(tmp_path)

    class BrokenOutbox:
        def put(self, *a):
            raise OSError("database or disk is full")

    pipe = DetectionPipeline(cfg, ScriptedDetector({i: [_det(300, 200)] for i in range(1, 8)}),
                             StaticPoseSource(**POSE), BrokenOutbox(), "D1")  # type: ignore[arg-type]
    for frame in SyntheticCamera(cfg.camera, count=7).frames():
        pipe.process(frame)
    assert pipe.metrics.frames == 7 and pipe.metrics.queue_failures >= 1

"""Evidence capture and detection messages (schema v1).

The message is the GCS's ``DetectionEventRequest`` (app/schemas/survivor.py)
with ``schema_version: "1"``. Image coordinates (``bbox``, ``pixel_*``) and the
ground coordinate (``latitude``/``longitude`` + ``estimated_accuracy_m``) are
separate fields; a missing ground coordinate is *absent*, never 0/0.

When the companion cannot place a detection, it still reports the pixel, the
image size, the field of view and the pose at capture, so the GCS can project
it -- or record it as rejected with the reason.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from rescueswarm_companion import SCHEMA_VERSION
from rescueswarm_companion.camera import Frame
from rescueswarm_companion.config import CameraConfig
from rescueswarm_companion.detector import Detection
from rescueswarm_companion.geolocate import GroundFix
from rescueswarm_companion.pose import VehiclePose


@dataclass(frozen=True, slots=True)
class Evidence:
    path: Path
    sha256: str
    content_type: str = "image/jpeg"


def save_evidence(frame: Frame, det: Detection, directory: Path, detection_id: str,
                  margin: float = 0.5, max_side: int = 1280) -> Evidence:
    """JPEG of the frame region around the detection (box + margin), plus the box.

    Kept on local storage until the GCS confirms receipt; the SHA-256 travels
    with the event so the GCS can verify the upload.
    """
    from PIL import Image, ImageDraw

    h, w = frame.image.shape[:2]
    mx, my = det.width * margin + 32, det.height * margin + 32
    x0, y0 = int(max(0, det.x0 - mx)), int(max(0, det.y0 - my))
    x1, y1 = int(min(w, det.x1 + mx)), int(min(h, det.y1 + my))
    crop = Image.fromarray(np.ascontiguousarray(frame.image[y0:y1, x0:x1]))
    ImageDraw.Draw(crop).rectangle(
        [det.x0 - x0, det.y0 - y0, det.x1 - x0, det.y1 - y0], outline=(255, 0, 0), width=2)
    crop.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    crop.save(buf, "JPEG", quality=88)
    data = buf.getvalue()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{detection_id}.jpg"
    path.write_bytes(data)
    return Evidence(path, hashlib.sha256(data).hexdigest())


def new_detection_id(drone_id: str) -> str:
    return f"{drone_id}-{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"


def build_message(*, drone_id: str, detection_id: str, frame: Frame, det: Detection,
                  status: str, track_id: str, camera: CameraConfig, pose: VehiclePose | None,
                  fix: GroundFix | None, geo_reason: str, model_name: str, model_version: str,
                  evidence: Evidence | None, track_frames: int,
                  track_best_confidence: float | None = None) -> dict[str, Any]:
    """``track_frames``: frames the tracker has seen this person in (its
    ``hits``); ``track_best_confidence``: the track's best score. The GCS
    counts one track as one sighting and refuses tracks below its minimum."""
    h, w = frame.image.shape[:2]
    u, v = det.foot_point
    msg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "drone_id": drone_id,
        "detection_id": detection_id,
        "timestamp": frame.captured_at.isoformat(),
        "sent_at": None,                       # stamped by the uplink at each attempt
        "buffered": False,
        "confidence": round(det.score, 4),
        "detection_status": status,
        "tracking_id": track_id,
        "track_frames": int(track_frames),
        "track_best_confidence": round(float(
            det.score if track_best_confidence is None else track_best_confidence), 4),
        "camera_id": camera.camera_id,
        "bbox": [round(det.x0, 1), round(det.y0, 1), round(det.x1, 1), round(det.y1, 1)],
        "pixel_x": int(min(w - 1, max(0, round(u)))),
        "pixel_y": int(min(h - 1, max(0, round(v) - 1))),
        "image_width": w,
        "image_height": h,
        "camera_pitch_deg": camera.mount_pitch_deg,
        "model_name": model_name,
        "model_version": model_version,
        "source": "ONBOARD_AI",
        "image_reference": f"evidence:{drone_id}/{detection_id}" if evidence else None,
        "evidence_sha256": evidence.sha256 if evidence else None,
        "vehicle_pose": pose.as_message(frame.monotonic) if pose else None,
        "camera_metadata": {"frame_sequence": frame.sequence, "source": frame.source,
                            "mount_roll_deg": camera.mount_roll_deg,
                            "mount_yaw_deg": camera.mount_yaw_deg},
        "extra": {"geolocation_reason": geo_reason},
    }
    if camera.horizontal_fov_deg:
        msg["horizontal_fov_deg"] = camera.horizontal_fov_deg
    if camera.vertical_fov_deg:
        msg["vertical_fov_deg"] = camera.vertical_fov_deg
    if fix is not None:
        msg.update(latitude=round(fix.latitude, 7), longitude=round(fix.longitude, 7),
                   estimated_accuracy_m=fix.uncertainty_m, geolocation_method=fix.method)
        msg["extra"].update(ground_range_m=fix.ground_range_m, off_nadir_deg=fix.off_nadir_deg)
    else:
        msg["geolocation_method"] = "UNGEOLOCATED"
    return msg

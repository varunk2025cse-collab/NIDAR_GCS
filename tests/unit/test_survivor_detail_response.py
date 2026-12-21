"""The survivor detail keeps what the companion reported about each detection.

Found in the Evidence Chain panel check (2026-12-21): the detail endpoint
dumped each detection to a dict and validated it again. The dump leaves out
the raw event (``payload`` is excluded), so tracking_id, detection_status and
camera_id came back null in the Detections table while the evidence chain
showed the tracks. SYNTHETIC values only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.core.enums import DetectionSource, SurvivorState
from app.schemas.survivor import DetectionRecordResponse, SurvivorDetailResponse

T = datetime(2026, 12, 21, 7, 14, 28, tzinfo=UTC)


def _detection_row() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), external_detection_id="SYNTHETIC-SYN-S1-1", drone_id=None,
        source=DetectionSource.ONBOARD_AI, detected_at=T, received_at=T, confidence=0.9,
        estimated_accuracy_m=8.0, geolocation_method=None, accepted=True,
        rejection_reason=None, is_duplicate_of_existing=False, duplicate_distance_m=None,
        model_name=None, model_version=None, image_reference=None, pixel_x=None,
        pixel_y=None, image_width=None, image_height=None, camera_metadata={},
        payload={"event": {"tracking_id": "SYN-S1-T000001",
                           "detection_status": "POSSIBLE_SURVIVOR",
                           "camera_id": "SYN-S1-cam"}})


def _detail(detections) -> SurvivorDetailResponse:
    return SurvivorDetailResponse.model_validate({
        "id": uuid.uuid4(), "mission_id": uuid.uuid4(), "survivor_code": "S001",
        "state": SurvivorState.VALIDATING, "observation_count": 1, "priority": 0,
        "first_detected_at": T, "latitude": 10.0, "longitude": 70.0,
        "detections": detections})


def test_the_detail_keeps_the_companion_track_status_and_camera():
    record = DetectionRecordResponse.model_validate(_detection_row())

    sent = _detail([record]).model_dump(mode="json")["detections"][0]

    assert sent["tracking_id"] == "SYN-S1-T000001"
    assert sent["detection_status"] == "POSSIBLE_SURVIVOR"
    assert sent["camera_id"] == "SYN-S1-cam"
    assert "payload" not in sent, "the raw event itself is not sent"


def test_a_dumped_detection_loses_them_which_is_why_the_endpoint_passes_instances():
    record = DetectionRecordResponse.model_validate(_detection_row())

    sent = _detail([record.model_dump()]).model_dump(mode="json")["detections"][0]

    assert sent["tracking_id"] is None  # documents the failure the endpoint avoids

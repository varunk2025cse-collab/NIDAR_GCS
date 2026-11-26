"""Survivor evidence policy: location quality, independent sightings, schema v1."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.ai.evidence import LocationQuality, independent_sightings, location_quality
from app.core.config import SurvivorConfig
from app.schemas.survivor import DetectionEventRequest

T0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


@pytest.mark.parametrize(("accuracy", "has", "quality"), [
    (5.0, True, LocationQuality.VALID), (30.0, True, LocationQuality.VALID),
    (31.0, True, LocationQuality.APPROXIMATE), (75.0, True, LocationQuality.APPROXIMATE),
    (76.0, True, LocationQuality.UNCERTAIN), (None, True, LocationQuality.UNCERTAIN),
    (5.0, False, LocationQuality.UNAVAILABLE),
])
def test_location_quality_bands(accuracy, has, quality) -> None:
    assert location_quality(accuracy, has_position=has, valid_max_m=30,
                            approximate_max_m=75) is quality


def test_consecutive_frames_from_one_scout_are_one_sighting() -> None:
    frames = [("D1", at(i * 0.2)) for i in range(50)]  # 10 s of frames
    assert independent_sightings(frames, gap_s=30) == 1


def test_revisit_and_second_scout_are_independent() -> None:
    sightings = [("D1", at(0)), ("D1", at(5)), ("D1", at(45)), ("D2", at(6))]
    assert independent_sightings(sightings, gap_s=30) == 3


def test_single_detection_never_confirms_by_default() -> None:
    cfg = SurvivorConfig()
    assert cfg.auto_confirm_single_detection is False
    assert cfg.corroborations_for_confirm >= 2


def _v1(**kw) -> dict:
    base = dict(drone_id="D1", detection_id="D1-x", timestamp=T0.isoformat(), confidence=0.8,
                latitude=11.0, longitude=77.0, schema_version="1",
                sent_at=T0.isoformat(), camera_id="cam0", image_width=1280, image_height=720)
    base.update(kw)
    return base


def test_v1_schema_requires_transport_fields() -> None:
    DetectionEventRequest.model_validate(_v1())
    with pytest.raises(ValidationError):
        DetectionEventRequest.model_validate(_v1(sent_at=None))
    with pytest.raises(ValidationError):
        DetectionEventRequest.model_validate(_v1(schema_version="7"))


@pytest.mark.parametrize("bad", [
    {"bbox": [10, 10, 10, 20]}, {"bbox": [0, 0, 1300, 20]}, {"pixel_y": 720},
    {"detection_status": "CONFIRMED_SURVIVOR"},
    {"vehicle_pose": {"latitude": 91, "longitude": 0}},
    {"evidence_sha256": "not-a-hash"},
])
def test_v1_schema_rejects_impossible_values(bad) -> None:
    with pytest.raises(ValidationError):
        DetectionEventRequest.model_validate(_v1(**bad))


def test_legacy_events_without_v1_fields_still_validate() -> None:
    DetectionEventRequest.model_validate(dict(drone_id="D1", detection_id="x",
                                              timestamp=T0.isoformat(), confidence=0.7,
                                              latitude=11.0, longitude=77.0))

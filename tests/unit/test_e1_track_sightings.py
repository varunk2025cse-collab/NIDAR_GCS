"""Stage E1: multi-frame track evidence at the GCS.

User decision (2026-12-20): one companion track is one sighting; tracks below
``min_track_frames`` are refused; a detection with no track evidence is kept
but never counts toward confirmation. Pure rules and schema only -- no
database, no aircraft.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.ai.detection_validator import DetectionValidator
from app.ai.evidence import independent_track_sightings, sighting_track
from app.core.config import SurvivorConfig
from app.core.enums import MissionState
from app.schemas.survivor import DetectionEventRequest

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
GAP = 30.0


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


def payload(track, frames):
    return {"event": {"tracking_id": track, "track_frames": frames}}


# -- which stored detections may count --------------------------------------
@pytest.mark.parametrize(("stored", "expected"), [
    (payload("D1-T1", 3), "D1-T1"),
    (payload("D1-T1", 12), "D1-T1"),
    (payload("D1-T1", 2), None),          # below the minimum
    (payload("D1-T1", None), None),       # schema v0/v1: frame count unknown
    (payload(None, 5), None),             # no track id
    (payload("D1-T1", True), None),       # not a count
    (payload("D1-T1", "5"), None),        # not a count
    ({}, None),
    (None, None),
])
def test_only_a_long_enough_track_is_countable(stored, expected) -> None:
    assert sighting_track(stored, 3) == expected


# -- one track is one sighting ------------------------------------------------
def test_one_track_updating_for_minutes_is_one_sighting() -> None:
    updates = [("D1", "D1-T1", at(i * 10)) for i in range(18)]  # 3 minutes of updates
    assert independent_track_sightings(updates, GAP) == 1


def test_a_split_track_on_one_aircraft_is_not_double_evidence() -> None:
    split = [("D1", "D1-T1", at(0)), ("D1", "D1-T2", at(4))]
    assert independent_track_sightings(split, GAP) == 1


def test_a_revisit_or_another_aircraft_is_independent() -> None:
    assert independent_track_sightings(
        [("D1", "D1-T1", at(0)), ("D1", "D1-T7", at(45))], GAP) == 2
    assert independent_track_sightings(
        [("D1", "D1-T1", at(0)), ("D2", "D2-T1", at(1))], GAP) == 2


def test_a_track_is_dated_by_its_first_detection() -> None:
    # T2 started 40 s after T1 began, though T1 kept updating until 60 s.
    rows = [("D1", "D1-T1", at(0)), ("D1", "D1-T1", at(60)), ("D1", "D1-T2", at(40))]
    assert independent_track_sightings(rows, GAP) == 2


def test_two_sightings_need_two_tracks_not_two_frames() -> None:
    cfg = SurvivorConfig()
    frames = [("D1", "D1-T1", at(i * 0.2)) for i in range(50)]
    assert independent_track_sightings(frames, cfg.independent_observation_gap_s) \
        < cfg.corroborations_for_confirm


# -- message schema v2 ---------------------------------------------------------
def _v2(**kw) -> dict:
    base = dict(drone_id="D1", detection_id="D1-x", timestamp=T0.isoformat(), confidence=0.8,
                latitude=11.0, longitude=77.0, schema_version="2", sent_at=T0.isoformat(),
                camera_id="cam0", tracking_id="D1-T1", track_frames=4,
                track_best_confidence=0.9)
    base.update(kw)
    return base


def test_schema_v2_requires_track_evidence() -> None:
    event = DetectionEventRequest.model_validate(_v2())
    assert (event.tracking_id, event.track_frames) == ("D1-T1", 4)
    for missing in ("tracking_id", "track_frames"):
        with pytest.raises(ValidationError):
            DetectionEventRequest.model_validate(_v2(**{missing: None}))
    with pytest.raises(ValidationError):
        DetectionEventRequest.model_validate(_v2(track_frames=0))
    with pytest.raises(ValidationError):
        DetectionEventRequest.model_validate(_v2(track_best_confidence=1.2))


def test_older_schemas_are_still_accepted_without_track_fields() -> None:
    v1 = _v2(schema_version="1", tracking_id=None, track_frames=None,
             track_best_confidence=None)
    assert DetectionEventRequest.model_validate(v1).track_frames is None


# -- validator -----------------------------------------------------------------
@pytest.fixture
def validator(settings, geofence_service) -> DetectionValidator:
    return DetectionValidator(settings, geofence_service)


def _kwargs(state, **overrides):
    position = state.position.value
    kwargs = {
        "drone_state": state, "mission_id": "mission-1",
        "mission_state": MissionState.SEARCHING,
        "latitude": position.latitude + 0.0002, "longitude": position.longitude + 0.0002,
        "confidence": 0.9, "detected_at": datetime.now(UTC), "estimated_accuracy_m": 8.0,
    }
    kwargs.update(overrides)
    return kwargs


def test_a_too_short_track_is_refused_as_flicker(validator, d1_state, settings) -> None:
    minimum = settings.survivor.min_track_frames
    outcome = validator.validate(**_kwargs(d1_state, track_frames=minimum - 1))
    assert not outcome.accepted and outcome.code == "TRACK_TOO_SHORT"
    assert outcome.context == {"track_frames": minimum - 1, "minimum": minimum}


def test_a_long_enough_track_or_none_reported_passes_validation(validator, d1_state,
                                                                settings) -> None:
    minimum = settings.survivor.min_track_frames
    assert validator.validate(**_kwargs(d1_state, track_frames=minimum)).accepted
    # No track information is not refused: recorded, but never a sighting.
    assert validator.validate(**_kwargs(d1_state, track_frames=None)).accepted


def test_gcs_minimum_matches_the_companion_default() -> None:
    """The GCS refuses below min_track_frames; the companion sends only after
    tracker.min_hits. Their defaults must agree."""
    source = Path(__file__).resolve().parents[2] / "companion" / "rescueswarm_companion" \
        / "config.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    tracker = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "TrackerConfig")
    min_hits = next(n.value.value for n in tracker.body if isinstance(n, ast.AnnAssign)
                    and getattr(n.target, "id", None) == "min_hits")
    assert SurvivorConfig().min_track_frames == min_hits

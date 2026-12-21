"""Stage E5: the evidence classifier and the read-only route. No database."""

from __future__ import annotations

import itertools
import random
from datetime import UTC, datetime, timedelta

import pytest

from app.ai.evidence import (
    COUNTED,
    NOT_COUNTED,
    DetectionRow,
    classify_detections,
    counted_sightings,
    missing_for_confirmation,
    sighting_track,
)
from app.api import survivors as survivor_routes
from app.api.deps import require_viewer

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
_ids = itertools.count()


def row(drone="d1", at=0.0, track="T1", frames=3, *, accepted=True, merged=False,
        reason=None) -> DetectionRow:
    event = {}
    if track is not None:
        event["tracking_id"] = track
    if frames is not None:
        event["track_frames"] = frames
    payload = {"event": event, **({"merged": {"from": "x"}} if merged else {})}
    return DetectionRow(f"det-{next(_ids)}", drone, T0 + timedelta(seconds=at), accepted,
                        payload, reason)


def codes(rows, min_frames=3, gap_s=30.0):
    sightings, verdicts = classify_detections(rows, min_frames, gap_s)
    return sightings, [v.code for v in verdicts]


def test_one_track_is_one_sighting_and_later_frames_say_so() -> None:
    sightings, c = codes([row(at=0), row(at=1, frames=5), row(at=2, frames=8)])
    assert len(sightings) == 1
    assert c == ["SIGHTING_START", "SAME_TRACK", "SAME_TRACK"]


@pytest.mark.parametrize(("kwargs", "code"), [
    ({"accepted": False, "reason": "too old"}, "REFUSED"),
    ({"merged": True}, "MERGED"),
    ({"track": None}, "NO_TRACK"),
    ({"frames": None}, "NO_FRAME_COUNT"),
    ({"frames": 2}, "TRACK_TOO_SHORT"),
])
def test_each_reason_a_detection_does_not_count(kwargs, code) -> None:
    sightings, verdicts = classify_detections([row(**kwargs)], 3, 30.0)
    assert sightings == []
    assert verdicts[0].status == NOT_COUNTED and verdicts[0].code == code


def test_a_split_track_within_the_gap_is_not_a_second_sighting() -> None:
    sightings, c = codes([row(at=0, track="T1"), row(at=5, track="T2"),
                          row(at=40, track="T3")])
    assert len(sightings) == 2
    assert c == ["SIGHTING_START", "WITHIN_GAP", "SIGHTING_START"]


def test_a_frame_count_that_is_not_an_integer_is_unknown() -> None:
    _, verdicts = classify_detections([row(frames=True)], 3, 30.0)  # type: ignore[arg-type]
    assert verdicts[0].code == "NO_FRAME_COUNT"


def test_classifier_agrees_with_the_confirmation_rule_on_random_records() -> None:
    """The chain shown can never disagree with the count acted on."""
    rng = random.Random(20261220)
    for _ in range(300):
        rows = [row(drone=rng.choice(["d1", "d2", "d3"]), at=rng.uniform(0, 200),
                    track=rng.choice(["T1", "T2", "T3", None]),
                    frames=rng.choice([None, 1, 2, 3, 4, 9]),
                    accepted=rng.random() > 0.1, merged=rng.random() < 0.1)
                for _ in range(rng.randint(0, 12))]
        expected = counted_sightings(
            [(r.drone, sighting_track(r.payload, 3), r.detected_at, r.detection_id)
             for r in rows if r.accepted and not r.payload.get("merged")
             and sighting_track(r.payload, 3) is not None], 30.0)
        sightings, verdicts = classify_detections(rows, 3, 30.0)
        assert sightings == expected
        counted_ids = {v.detection_id for v in verdicts if v.status == COUNTED}
        assert counted_ids == {i for s in expected for i in s.detection_ids}
        assert len(verdicts) == len(rows)


def test_missing_states_what_the_rules_still_need() -> None:
    assert missing_for_confirmation(2, 2, 10.0, 30.0) == []
    assert missing_for_confirmation(1, 2, 10.0, 30.0) == [
        "1 more counted sighting(s) (another aircraft, or a revisit after the gap)"]
    assert missing_for_confirmation(2, 2, None, 30.0) == ["a known location accuracy"]
    assert missing_for_confirmation(2, 2, 45.0, 30.0) == [
        "location accuracy of 30 m or better (now +/-45 m)"]


def _calls(dependant) -> set:
    out = set()
    for dep in dependant.dependencies:
        out.add(dep.call)
        out |= _calls(dep)
    return out


def test_evidence_route_is_read_only_and_needs_a_viewer() -> None:
    routes = [r for r in survivor_routes.router.routes
              if getattr(r, "path", "") == "/survivors/{survivor_id}/evidence"]
    assert len(routes) == 1
    (route,) = routes
    assert route.methods == {"GET"}
    assert require_viewer in _calls(route.dependant)

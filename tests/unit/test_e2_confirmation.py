"""Stage E2: per-track fusion, recorded confirmation evidence, ADMIN-only
corrections. Pure rules and route wiring only -- no database, no aircraft."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from app.ai.evidence import CONFIRMATION_POLICY_VERSION, counted_sightings
from app.ai.geolocation import fuse_positions, fuse_tracks
from app.api import survivors as survivor_routes
from app.api.deps import require_admin, require_operator
from app.services.survivor_manager import fusion_track_key

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


# -- per-track fusion ------------------------------------------------------------
def test_frames_of_one_track_never_beat_its_best_frame() -> None:
    frames = [("A", 10.0, 70.0, 40.0)] * 4
    assert fuse_positions([f[1:] for f in frames])[2] == pytest.approx(20.0), "the old error"
    assert fuse_tracks(frames)[2] == pytest.approx(40.0)


def test_independent_tracks_still_improve_the_estimate() -> None:
    lat, lon, acc = fuse_tracks([("A", 10.0, 70.0, 40.0), ("A", 10.0, 70.0, 40.0),
                                 ("B", 10.0002, 70.0, 40.0)])
    assert acc == pytest.approx(40.0 / math.sqrt(2))
    assert lat == pytest.approx(10.0001), "each track weighs once, not once per frame"


def test_a_track_takes_its_best_known_frame_and_unknown_stays_unknown() -> None:
    assert fuse_tracks([("A", 10.0, 70.0, None), ("A", 10.0, 70.0, 25.0),
                        ("A", 10.0, 70.0, 60.0)])[2] == pytest.approx(25.0)
    assert fuse_tracks([("A", 10.0, 70.0, None), ("A", 10.0, 70.0, None)])[2] is None


def test_empty_input_is_refused() -> None:
    with pytest.raises(ValueError):
        fuse_tracks([])


@pytest.mark.parametrize(("payload", "key"), [
    ({"event": {"tracking_id": "D1-T1"}}, ("u1", "D1-T1")),
    ({"event": {"tracking_id": None}}, ("u1", "untracked")),
    ({}, ("u1", "untracked")),
    (None, ("u1", "untracked")),
    ("not a dict", ("u1", "untracked")),
])
def test_untracked_detections_of_one_aircraft_are_one_group(payload, key) -> None:
    assert fusion_track_key("u1", payload) == key


# -- the sightings a confirmation relies on -------------------------------------
def test_counted_sightings_name_their_tracks_and_detections() -> None:
    rows = [("D1", "D1-T1", at(0), "a1"), ("D1", "D1-T1", at(10), "a2"),
            ("D1", "D1-T2", at(5), "split"),          # split track: not counted
            ("D2", "D2-T1", at(3), "b1"), ("D1", "D1-T9", at(40), "c1")]
    counted = counted_sightings(rows, 30.0)
    assert [(s.drone, s.track, s.detection_ids) for s in counted] == [
        ("D1", "D1-T1", ("a1", "a2")), ("D2", "D2-T1", ("b1",)), ("D1", "D1-T9", ("c1",))]
    assert counted[0].as_dict()["first_detected_at"] == T0.isoformat()
    assert CONFIRMATION_POLICY_VERSION == "E2-confirmation-1"


# -- corrections are ADMIN-only ---------------------------------------------------
def _calls(dependant) -> set:
    out = set()
    for dep in dependant.dependencies:
        out.add(dep.call)
        out |= _calls(dep)
    return out


@pytest.mark.parametrize("suffix", ["/confirm", "/reject", "/duplicate"])
def test_survivor_corrections_require_an_administrator(suffix) -> None:
    (route,) = [r for r in survivor_routes.router.routes
                if getattr(r, "path", "").endswith(suffix) and "POST" in r.methods]
    calls = _calls(route.dependant)
    assert require_admin in calls
    assert require_operator not in calls

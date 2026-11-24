"""Planning-input validation and camera playback resolution.

A search area or fence that crosses itself has no defined inside, so it must
be refused at the API boundary rather than partitioned or enforced. And a
camera is only offered to the browser player when there is an endpoint a
browser can actually decode.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.geo import polygon_problem
from app.schemas.common import PolygonInput
from app.services.video_service import CameraDefinition, StreamProtocol

SQUARE = [
    (11.2300, 77.1200),
    (11.2300, 77.1292),
    (11.2390, 77.1292),
    (11.2390, 77.1200),
]
#: The same four corners visited in an order that makes the edges cross.
BOWTIE = [SQUARE[0], SQUARE[2], SQUARE[1], SQUARE[3]]


#: The same cases the console's drawing validator is tested against
#: (frontend/tests/polygon.test.ts), so the two cannot drift apart.
SHARED_CASES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "polygons.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", SHARED_CASES, ids=[c["name"] for c in SHARED_CASES])
def test_shared_polygon_cases(case: dict) -> None:
    problem = polygon_problem([tuple(p) for p in case["points"]])
    if case["valid"]:
        assert problem is None
    else:
        assert problem is not None
        if "problem" in case:
            assert case["problem"] in problem


def _points(ring: list[tuple[float, float]]) -> dict:
    return {"points": [{"latitude": lat, "longitude": lon} for lat, lon in ring]}


def test_simple_polygon_has_no_problem() -> None:
    assert polygon_problem(SQUARE) is None


def test_explicitly_closed_ring_is_accepted() -> None:
    assert polygon_problem([*SQUARE, SQUARE[0]]) is None


def test_concave_polygon_is_accepted() -> None:
    notch = [SQUARE[0], SQUARE[1], (11.2345, 77.1246), SQUARE[2], SQUARE[3]]
    assert polygon_problem(notch) is None


def test_self_intersecting_polygon_is_refused() -> None:
    problem = polygon_problem(BOWTIE)
    assert problem is not None and "cross" in problem


def test_collinear_points_are_refused() -> None:
    line = [(11.23, 77.12), (11.235, 77.12), (11.239, 77.12)]
    assert polygon_problem(line) is not None


def test_repeated_points_are_refused() -> None:
    assert polygon_problem([SQUARE[0], SQUARE[0], SQUARE[1]]) is not None


def test_polygon_input_rejects_bowtie() -> None:
    with pytest.raises(ValidationError, match="cross"):
        PolygonInput.model_validate(_points(BOWTIE))


def test_polygon_input_accepts_square() -> None:
    assert len(PolygonInput.model_validate(_points(SQUARE)).as_tuples()) == 4


def _camera(**overrides) -> CameraDefinition:
    base = {"camera_id": "d1-front", "drone_id": "D1", "label": "D1 front",
            "protocol": StreamProtocol.RTSP, "stream_url": "rtsp://10.0.0.11:8554/front"}
    return CameraDefinition(**{**base, **overrides})


def test_rtsp_without_gateway_is_not_browser_playable() -> None:
    assert _camera().browser_playback() is None


def test_gateway_endpoint_is_used_for_browser_playback() -> None:
    camera = _camera(
        playback_protocol=StreamProtocol.WEBRTC,
        playback_url="http://10.0.0.11:8889/front/whep",
    )
    assert camera.browser_playback() == (StreamProtocol.WEBRTC, "http://10.0.0.11:8889/front/whep")


def test_browser_native_source_needs_no_gateway() -> None:
    camera = _camera(protocol=StreamProtocol.MJPEG, stream_url="http://10.0.0.11:8080/mjpeg")
    assert camera.browser_playback() == (StreamProtocol.MJPEG, "http://10.0.0.11:8080/mjpeg")


def test_gateway_with_unplayable_protocol_is_ignored() -> None:
    camera = _camera(playback_protocol=StreamProtocol.RTP, playback_url="rtp://10.0.0.11:5004")
    assert camera.browser_playback() is None

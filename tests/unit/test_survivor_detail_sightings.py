"""The survivor detail reports independent sightings by the confirmation rule.

The console used to count accepted detections, so two frames of one pass
showed as corroborated. The endpoint now returns the count the survivor
manager confirms with; these tests pin the wiring, not the database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from geoalchemy2.shape import from_shape
from shapely.geometry import Point

from app.api.survivors import get_survivor
from app.core.config import get_settings
from app.core.enums import SurvivorState
from app.services.survivor_manager import SurvivorManager

T0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
D1, D2 = uuid.uuid4(), uuid.uuid4()


class Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


def track(name: str, frames: int = 5) -> dict:
    """A stored detection payload backed by a companion track (Stage E1)."""
    return {"event": {"tracking_id": name, "track_frames": frames}}


class Session:
    """Answers the manager's (drone_uuid, detected_at, payload, id) query."""

    def __init__(self, rows):
        self.rows = rows

    async def execute(self, _statement):
        # 3-tuples in the tests; the detection id column is not under test here.
        return Rows([(*row, f"det-{i}") for i, row in enumerate(self.rows)])


def _survivor():
    return SimpleNamespace(
        id=uuid.uuid4(), mission_id=uuid.uuid4(), survivor_code="S-001",
        state=SurvivorState.DETECTED, state_changed_at=T0, best_confidence=0.7,
        location_accuracy_m=8.0, observation_count=3, priority=1, first_detected_at=T0,
        last_observed_at=T0, confirmed_at=None, delivered_at=None, rejection_reason=None,
        notes=None, duplicate_of_id=None, location=from_shape(Point(78.35, 17.44), srid=4326),
    )


def _services(survivor):
    settings = get_settings()
    manager = SimpleNamespace(_settings=settings)
    manager.sighting_evidence = (  # the real method, on this stand-in
        lambda session, s: SurvivorManager.sighting_evidence(manager, session, s))

    async def get(_session, _id):
        return survivor

    async def detections_for(_session, _id):
        return []

    async def independent(session, s):
        return await SurvivorManager.independent_sightings(manager, session, s)

    async def tasks(_session, _id):
        return []

    return SimpleNamespace(
        survivors=SimpleNamespace(get=get, detections_for=detections_for,
                                  independent_sightings=independent),
        deliveries=SimpleNamespace(tasks_for_survivor=tasks),
        fleet=SimpleNamespace(drone_id_for_uuid=lambda _u: None),
    )


async def _detail(rows):
    survivor = _survivor()
    return await get_survivor(survivor.id, None, _services(survivor), Session(rows))


async def test_frames_of_one_pass_are_one_independent_sighting() -> None:
    gap = get_settings().survivor.independent_observation_gap_s
    detail = await _detail([(D1, T0, track("D1-T1")),
                            (D1, T0 + timedelta(seconds=0.5), track("D1-T1")),
                            (D1, T0 + timedelta(seconds=gap / 2), track("D1-T1"))])
    assert detail.independent_sightings == 1
    assert detail.sightings_required == get_settings().survivor.corroborations_for_confirm
    assert detail.independent_gap_s == gap


async def test_another_aircraft_or_a_revisit_counts() -> None:
    gap = get_settings().survivor.independent_observation_gap_s
    detail = await _detail([(D1, T0, track("D1-T1")),
                            (D2, T0 + timedelta(seconds=1), track("D2-T1")),
                            (D1, T0 + timedelta(seconds=gap), track("D1-T2"))])
    assert detail.independent_sightings == 3


async def test_detections_without_track_evidence_never_count() -> None:
    """Stage E1: an old message (no frame count) or a too-short track is kept
    as a detection but is not a sighting -- unknown stays unknown."""
    gap = get_settings().survivor.independent_observation_gap_s
    detail = await _detail([(D1, T0, {"event": {"tracking_id": None}}),
                            (D2, T0 + timedelta(seconds=1), {}),
                            (D1, T0 + timedelta(seconds=gap), track("D1-T2", frames=1))])
    assert detail.independent_sightings == 0

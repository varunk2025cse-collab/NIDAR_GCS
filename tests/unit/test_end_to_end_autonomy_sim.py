# ruff: noqa: F811 -- pytest fixtures are imported from test_sector_reassignment and
# used as parameters, which ruff reads as redefinitions.
"""Full search -> detect -> confirm -> reassign workflow (protocol simulator).

Evidence class: PROTOCOL SIMULATOR + SCRIPTED DETECTIONS. Three simulated
ArduCopter-protocol vehicles (tests/mavlink_sim.py, not ArduPilot SITL), the
real GCS command/reassignment/ingestion code, and the real companion pipeline
(geolocation, tracking, v1 messages, outbox, uplink) fed with *scripted*
detections instead of camera frames. It demonstrates the integration; it says
nothing about real-world detection accuracy or flight behaviour.

Survivor confirmation is evaluated with the GCS policy functions
(app/ai/evidence.py) over the recorded detections: the database-backed
SurvivorManager is covered by tests/integration (PostGIS).
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app.ai.detection_validator import DetectionValidator
from app.ai.evidence import LocationQuality, independent_sightings, location_quality
from app.ai.survivor_event_ingestion import SurvivorEventIngestion
from app.api import survivors as survivors_api
from app.api.deps import get_session
from app.core.exceptions import GCSError
from app.realtime.event_bus import EventType
from app.services.geofence_service import GeofenceService
from app.services.scout_availability import Availability
from app.services.sector_reassignment import ProposalState
from tests.mavlink_sim import MODES
from tests.unit.test_companion_to_gcs import FakeSession, RecordingSurvivors
from tests.unit.test_sector_reassignment import (  # noqa: F401 - fixtures
    _fast,
    _run,
    settings,
    vehicles,
    world,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "companion"))

from rescueswarm_companion.camera import Frame  # noqa: E402
from rescueswarm_companion.config import CompanionConfig  # noqa: E402
from rescueswarm_companion.detector import Detection, ScriptedDetector  # noqa: E402
from rescueswarm_companion.outbox import Outbox  # noqa: E402
from rescueswarm_companion.pipeline import DetectionPipeline  # noqa: E402
from rescueswarm_companion.pose import VehiclePose  # noqa: E402
from rescueswarm_companion.uplink import GcsUplink  # noqa: E402

KEYS = {"D1": "d1-companion-key-0123456789abcdef", "D2": "d2-companion-key-0123456789abcdef"}


class TelemetryPose:
    """The companion's pose source, fed from the simulated vehicle's own telemetry."""

    def __init__(self, state: Any) -> None:
        self.state = state

    def pose_at(self, monotonic: float) -> VehiclePose | None:
        p, a, g = self.state.position.value, self.state.attitude.value, self.state.gps.value
        if p is None or a is None or g is None:
            return None
        return VehiclePose(monotonic, p.latitude, p.longitude, p.relative_altitude_m or 0.0,
                           a.roll_deg, a.pitch_deg, a.yaw_deg, g.fix_type, g.satellites,
                           g.horizontal_accuracy_m)

    def health(self) -> dict[str, Any]:
        return {}

    def close(self) -> None:
        pass


def _companion(drone: str, tmp: Path, script: dict[int, list[Detection]], world: Any,
               client: TestClient) -> tuple[DetectionPipeline, GcsUplink]:
    cfg = CompanionConfig.from_dict({
        "camera": {"camera_id": f"{drone}-cam0", "kind": "synthetic", "fps_limit": 0,
                   "horizontal_fov_deg": 80, "vertical_fov_deg": 60},
        "tracker": {"min_hits": 3, "update_interval_s": 1000, "max_missed_frames": 1},
        "uplink": {"drone_id": drone, "outbox_path": str(tmp / f"{drone}.sqlite3"),
                   "evidence_dir": str(tmp / f"{drone}-ev")}})
    box = Outbox(cfg.uplink.outbox_path, retry_initial_s=0)
    pipe = DetectionPipeline(cfg, ScriptedDetector(script), TelemetryPose(
        world.manager.states[drone]), box, drone)
    return pipe, GcsUplink("https://gcs", drone, KEYS[drone], box, client=client)


def _frames(drone: str, n: int, start: int = 1) -> list[Frame]:
    return [Frame(np.zeros((720, 1280, 3), np.uint8), datetime.now(UTC), 1000.0 + i, i,
                  f"{drone}-cam0", "scripted") for i in range(start, start + n)]


@pytest.fixture
def gcs_app(world, settings, monkeypatch):
    s = settings.model_copy(update={"companion_api_keys": KEYS})
    s.survivor.independent_observation_gap_s = 1.0
    import app.api.survivors as api_mod
    import app.core.security as security

    monkeypatch.setattr(security, "get_settings", lambda: s)
    monkeypatch.setattr(api_mod, "get_settings", lambda: s)
    for d in ("D1", "D2", "D3"):
        world.fleet.assign_mission(d, world.mission_id)
    recorder = RecordingSurvivors()
    ingestion = SurvivorEventIngestion(world.fleet, recorder,
                                       DetectionValidator(s, GeofenceService(s)), s)
    app = FastAPI()
    app.state.container = SimpleNamespace(ingestion=ingestion, fleet=world.fleet)

    async def session():
        yield FakeSession()

    app.dependency_overrides[get_session] = session
    from app.main import gcs_error_handler, validation_error_handler

    app.add_exception_handler(GCSError, gcs_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.include_router(survivors_api.router, prefix="/api/v1")
    return SimpleNamespace(client=TestClient(app, base_url="https://gcs"), recorder=recorder,
                           settings=s)


async def test_search_detect_confirm_lose_a_scout_reassign(world, gcs_app, tmp_path,
                                                           collected_events) -> None:
    w, g = world, gcs_app
    # 1. D1 and D2 are flying their own sectors in AUTO; D3 holds for delivery.
    assert w.sims["D1"].mode == MODES["AUTO"] and w.sims["D2"].mode == MODES["AUTO"]
    assert w.sims["D3"].mode == MODES["GUIDED"] and w.sims["D3"].missions[0] == []
    await _run(w, lambda: False, 1.0)

    # 2-3. Scripted detections through the real companion pipeline, located with
    # each scout's own telemetry, delivered to the GCS over HTTP.
    person = [Detection(630, 330, 650, 370, 0.81, 0)]
    d1_pipe, d1_up = _companion("D1", tmp_path, {i: person for i in range(1, 6)}, w, g.client)
    d2_pipe, d2_up = _companion("D2", tmp_path, {i: [Detection(200, 500, 224, 548, 0.66, 0)]
                                                 for i in range(1, 6)}, w, g.client)
    for f1, f2 in zip(_frames("D1", 5), _frames("D2", 5), strict=True):
        d1_pipe.process(f1)
        d2_pipe.process(f2)
    assert d1_up.flush() == 1 and d2_up.flush() == 1, "one event per tracked person"

    # Revisit: D1 sees the same person again later, as a new track.
    await _run(w, lambda: False, 1.5)
    d1_pipe.detector = ScriptedDetector({i: person for i in range(1, 6)})
    d1_pipe.tracker.tracks.clear()
    for f in _frames("D1", 5, start=10):
        d1_pipe.process(f)
    assert d1_up.flush() == 1

    calls = [c for c in g.recorder.calls if not c.get("rejected")]
    assert {c["drone_id"] for c in calls} == {"D1", "D2"}
    assert all(c["drone_position"] is not None for c in calls), "located with pose at capture"

    # 4. Duplicate detections merge: D1's two sightings -> one survivor; D2's is another.
    assert len(g.recorder.survivors) == 2

    # 5. Confirmation policy: independent sightings + location quality.
    d1_calls = [c for c in calls if c["drone_id"] == "D1"]
    sightings = independent_sightings([(c["drone_id"], c["detected_at"]) for c in d1_calls],
                                      g.settings.survivor.independent_observation_gap_s)
    quality = location_quality(max(c["estimated_accuracy_m"] for c in d1_calls),
                               has_position=True, valid_max_m=30, approximate_max_m=75)
    assert sightings >= g.settings.survivor.corroborations_for_confirm
    assert quality is LocationQuality.VALID
    d2_calls = [c for c in calls if c["drone_id"] == "D2"]
    assert independent_sightings([(c["drone_id"], c["detected_at"]) for c in d2_calls], 1.0) \
        == 1, "a single sighting is never enough to confirm"

    # 6-12. D1 is lost; the GCS confirms it, computes the unfinished work, assesses
    # D2, and (autonomous SITL mode) hands the work over.
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: any(p.state is ProposalState.HANDOVER_CONFIRMED
                                     for p in w.service.proposals.values()), 40)
    proposal = next(iter(w.service.proposals.values()))
    assert proposal.replacement_drone_id == "D2" and w.sims["D2"].mode == MODES["AUTO"]
    assert w.service.tracker("D1").state is Availability.REASSIGNED

    # 13. D3 was never drafted into search; auto-dispatch stays off by default.
    assert w.sims["D3"].missions[0] == [] and w.sims["D3"].mode == MODES["GUIDED"]
    assert g.settings.auto_dispatch_deliveries is False

    # 14. Everything is in the audit trail / event stream.
    kinds = {e.type for e in collected_events}
    assert EventType.SCOUT_AVAILABILITY_CHANGED in kinds
    assert EventType.SECTOR_REASSIGNMENT_UPDATED in kinds
    actions = [a["action"] for a in proposal.audit]
    assert actions[0] == "FAILURE_CONFIRMED" and actions[-1] == "HANDOVER_CONFIRMED"
    assert uuid.UUID(proposal.mission_id)

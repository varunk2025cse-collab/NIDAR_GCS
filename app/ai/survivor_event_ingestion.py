"""Ingestion pipeline for onboard-AI detection events.

Sits between the authenticated companion-computer endpoint and the survivor
domain, and does the work that must happen before a detection is allowed to
become a survivor record:

    authenticate -> resolve drone and mission -> validate -> estimate
    geolocation accuracy -> ingest -> dedupe -> (maybe) confirm

The companion computer reports what it saw. This module decides what the GCS
believes, and records both.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.detection_validator import NO_REFERENCE, DetectionValidator
from app.ai.geolocation import (
    CameraModel,
    accuracy_for_reported_position,
    project_pixel_to_ground,
)
from app.core.config import Settings
from app.core.enums import MISSION_ACTIVE_STATES, DetectionSource
from app.core.exceptions import DetectionRejectedError
from app.core.logging import get_logger
from app.models.mission import Mission, MissionDroneAssignment
from app.services.fleet_manager import FleetManager
from app.services.survivor_manager import IngestResult, SurvivorManager

logger = get_logger(__name__)


@dataclass(slots=True)
class DetectionEvent:
    """A detection exactly as reported by a companion computer."""

    drone_id: str
    detection_id: str
    timestamp: datetime
    confidence: float

    latitude: float | None = None
    longitude: float | None = None
    source: DetectionSource = DetectionSource.ONBOARD_AI

    # Optional geolocation inputs. When latitude/longitude are absent these
    # are required so the backend can do the projection itself.
    pixel_x: int | None = None
    pixel_y: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    horizontal_fov_deg: float | None = None
    vertical_fov_deg: float | None = None
    camera_pitch_deg: float | None = None

    reported_accuracy_m: float | None = None
    model_name: str | None = None
    model_version: str | None = None
    image_reference: str | None = None
    camera_metadata: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None
    # message schema v1
    schema_version: str = "0"
    sent_at: datetime | None = None
    buffered: bool = False
    tracking_id: str | None = None
    track_frames: int | None = None
    track_best_confidence: float | None = None
    camera_id: str | None = None
    detection_status: str | None = None
    bbox: list[float] | None = None
    geolocation_method: str | None = None
    vehicle_pose: dict[str, Any] | None = None
    evidence_sha256: str | None = None


@dataclass(slots=True)
class _Pose:
    """The aircraft pose used to judge a detection, and where it came from."""

    latitude: float | None
    longitude: float | None
    relative_altitude_m: float | None
    absolute_altitude_m: float | None
    heading_deg: float | None
    roll_deg: float
    pitch_deg: float
    gps_accuracy_m: float | None
    source: str  # CAPTURE (companion, at the frame) | LIVE (GCS telemetry) | NONE


class SurvivorEventIngestion:
    def __init__(
        self,
        fleet: FleetManager,
        survivors: SurvivorManager,
        validator: DetectionValidator,
        settings: Settings,
    ) -> None:
        self._fleet = fleet
        self._survivors = survivors
        self._validator = validator
        self._settings = settings

    async def ingest(
        self, session: AsyncSession, event: DetectionEvent
    ) -> IngestResult:
        drone_id = event.drone_id.upper()

        if not self._fleet.connection_manager.has(drone_id):
            raise DetectionRejectedError(
                f"Detection references unknown aircraft {drone_id}",
                details={"drone_id": drone_id, "code": "UNKNOWN_DRONE"},
            )
        state = self._fleet.state(drone_id)
        skew_warnings = self._correct_clock_skew(event)

        mission = await self._resolve_mission(session, drone_id)
        mission_id = mission.id if mission else None

        # --- work out where the survivor is, and how well we know it -------
        pose = self._pose_for(event, state)
        latitude, longitude, accuracy_m, method, geo_warnings = self._resolve_position(
            event, pose
        )

        # --- validate -------------------------------------------------------
        outcome = self._validator.validate(
            drone_state=state,
            mission_id=str(mission_id) if mission_id else None,
            mission_state=mission.state if mission else None,
            latitude=latitude,
            longitude=longitude,
            confidence=event.confidence,
            detected_at=event.timestamp,
            estimated_accuracy_m=accuracy_m,
            buffered=event.buffered,
            pose_at_capture=pose.source == "CAPTURE",
            reference=(
                NO_REFERENCE if pose.source == "NONE"
                else (pose.latitude, pose.longitude, pose.relative_altitude_m,
                      (event.vehicle_pose or {}).get("satellites")
                      if pose.source == "CAPTURE" else _live_satellites(state))
            ),
            track_frames=event.track_frames,
        )
        if not outcome.accepted:
            await self._survivors.record_rejected_detection(
                session,
                mission_id=mission_id,
                drone_id=drone_id,
                external_detection_id=event.detection_id,
                detected_at=event.timestamp,
                latitude=latitude,
                longitude=longitude,
                confidence=event.confidence,
                reason=outcome.reason or "rejected",
                code=outcome.code or "REJECTED",
                payload={"event": _event_payload(event), "validation": outcome.as_dict()},
            )
            raise DetectionRejectedError(
                outcome.reason or "Detection rejected",
                details={
                    "code": outcome.code,
                    "drone_id": drone_id,
                    "detection_id": event.detection_id,
                    **outcome.context,
                },
            )

        assert mission_id is not None  # validation guarantees an active mission

        # --- ingest ----------------------------------------------------------
        # The pose recorded with the detection is the one the frame was taken
        # from -- not wherever the aircraft happens to be when it arrives.
        result = await self._survivors.ingest_detection(
            session,
            mission_id=mission_id,
            drone_id=drone_id,
            external_detection_id=event.detection_id,
            detected_at=event.timestamp,
            latitude=latitude,
            longitude=longitude,
            confidence=event.confidence,
            estimated_accuracy_m=accuracy_m,
            source=event.source,
            geolocation_method=method,
            drone_position=(
                (pose.latitude, pose.longitude)
                if pose.latitude is not None and pose.longitude is not None else None
            ),
            drone_relative_altitude_m=pose.relative_altitude_m,
            drone_absolute_altitude_m=pose.absolute_altitude_m,
            drone_heading_deg=pose.heading_deg,
            drone_attitude=(
                (pose.roll_deg, pose.pitch_deg, pose.heading_deg or 0.0)
                if pose.source != "NONE" else None
            ),
            pixel=(
                (event.pixel_x, event.pixel_y)
                if event.pixel_x is not None and event.pixel_y is not None
                else None
            ),
            image_size=(
                (event.image_width, event.image_height)
                if event.image_width and event.image_height
                else None
            ),
            camera_metadata=event.camera_metadata or {},
            model_name=event.model_name,
            model_version=event.model_version,
            image_reference=event.image_reference,
            payload={"event": _event_payload(event), "validation": outcome.as_dict()},
            warnings=[*skew_warnings, *outcome.warnings, *geo_warnings,
                      *self._sighting_warnings(event)],
        )
        from app.ai.evidence import location_quality

        cfg = self._settings.survivor
        result.location_quality = str(location_quality(
            accuracy_m, has_position=True, valid_max_m=cfg.max_auto_confirm_accuracy_m,
            approximate_max_m=cfg.approximate_accuracy_m))
        return result

    def _sighting_warnings(self, event: DetectionEvent) -> list[str]:
        """Say so when a detection is kept but cannot count as a sighting."""
        from app.ai.evidence import sighting_track

        minimum = self._settings.survivor.min_track_frames
        if sighting_track({"event": {"tracking_id": event.tracking_id,
                                     "track_frames": event.track_frames}},
                          minimum) is not None:
            return []
        return [f"Not counted as a sighting: no multi-frame track evidence "
                f"(tracking_id and at least {minimum} track frames)"]

    def _correct_clock_skew(self, event: DetectionEvent) -> list[str]:
        """Correct a wrong companion clock using sent_at (stamped at transmission).

        offset = GCS receive time - companion send time. It includes network
        latency (sub-second normally), so only offsets above
        ``clock_skew_correction_s`` are corrected. The raw timestamps are kept
        in the stored event.
        """
        if event.sent_at is None:
            return []
        sent = event.sent_at if event.sent_at.tzinfo else event.sent_at.replace(tzinfo=UTC)
        offset = (datetime.now(UTC) - sent).total_seconds()
        if abs(offset) <= self._settings.survivor.clock_skew_correction_s:
            return []
        raw = event.timestamp if event.timestamp.tzinfo else event.timestamp.replace(tzinfo=UTC)
        event.extra = {**(event.extra or {}), "companion_clock_offset_s": round(offset, 2),
                       "companion_timestamp_raw": raw.isoformat(),
                       "companion_sent_at_raw": sent.isoformat()}
        event.timestamp = raw + timedelta(seconds=offset)
        event.sent_at = sent + timedelta(seconds=offset)
        logger.warning("companion_clock_skew_corrected", drone_id=event.drone_id,
                       offset_s=round(offset, 2))
        return [f"{event.drone_id} companion clock is off by {offset:+.1f}s; detection time "
                "corrected using its send time"]

    def _pose_for(self, event: DetectionEvent, state: Any) -> _Pose:
        """Which aircraft pose this detection is judged against.

        1. The pose the companion recorded at capture (always preferred).
        2. The GCS's live telemetry -- only if the detection is fresh enough
           (``max_pose_skew_s``) that the aircraft has not moved meaningfully.
        3. None: the detection keeps whatever position it carries, and its
           accuracy is reported as unknown rather than guessed.
        """
        if event.vehicle_pose:
            p = event.vehicle_pose
            return _Pose(p["latitude"], p["longitude"], p.get("relative_altitude_m"), None,
                         p.get("yaw_deg"), p.get("roll_deg") or 0.0, p.get("pitch_deg") or 0.0,
                         p.get("gps_horizontal_accuracy_m"), "CAPTURE")
        at = event.timestamp if event.timestamp.tzinfo else event.timestamp.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - at).total_seconds()
        position = state.position.value
        if position is not None and abs(age) <= self._settings.survivor.max_pose_skew_s:
            attitude = state.attitude.value
            gps = state.gps.value
            return _Pose(position.latitude, position.longitude, position.relative_altitude_m,
                         position.absolute_altitude_m,
                         state.heading.value or (attitude.yaw_deg if attitude else None),
                         attitude.roll_deg if attitude else 0.0,
                         attitude.pitch_deg if attitude else 0.0,
                         gps.horizontal_accuracy_m if gps else None, "LIVE")
        return _Pose(None, None, None, None, None, 0.0, 0.0, None, "NONE")

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _resolve_position(
        self, event: DetectionEvent, pose: _Pose
    ) -> tuple[float, float, float | None, str, list[str]]:
        """Determine the survivor coordinate and its error estimate.

        Either the companion computer supplied a coordinate (and the GCS
        computes an independent error bar), or it supplied pixel coordinates
        and camera geometry (and the GCS does the projection itself). Anything
        less is rejected: a survivor record without a defensible position is
        worse than no record.
        """
        if event.latitude is not None and event.longitude is not None:
            accuracy, warnings = accuracy_for_reported_position(
                drone_latitude=pose.latitude,
                drone_longitude=pose.longitude,
                survivor_latitude=event.latitude,
                survivor_longitude=event.longitude,
                height_above_ground_m=pose.relative_altitude_m,
                gps_accuracy_m=pose.gps_accuracy_m,
            )
            if pose.source == "NONE":
                warnings.append(
                    "No aircraft pose at capture: the GCS cannot check this position")
            # A companion-reported accuracy is trusted only when it is more
            # pessimistic than our own estimate.
            if event.reported_accuracy_m is not None:
                if accuracy is None or event.reported_accuracy_m > accuracy:
                    accuracy = event.reported_accuracy_m
                    warnings.append(
                        "Using the accuracy reported by the companion computer; "
                        "it is more conservative than the GCS estimate"
                    )
            method = "COMPANION_REPORTED"
            if event.geolocation_method:
                method = f"COMPANION_{event.geolocation_method}"[:32]
            return (event.latitude, event.longitude, accuracy, method, warnings)

        # No coordinate: project the pixel ourselves.
        required = (
            event.pixel_x is not None
            and event.pixel_y is not None
            and event.image_width
            and event.image_height
            and event.horizontal_fov_deg
        )
        if not required:
            raise DetectionRejectedError(
                "Detection carries neither a coordinate nor the pixel and camera "
                "geometry needed to compute one",
                details={"detection_id": event.detection_id, "code": "NO_GEOLOCATION"},
            )
        if pose.source == "NONE" or pose.latitude is None or pose.longitude is None:
            raise DetectionRejectedError(
                "Cannot project this detection: no aircraft pose recorded at capture, and "
                "it is too old to use the live position",
                details={"detection_id": event.detection_id, "code": "NO_POSE_AT_CAPTURE"},
            )
        if not pose.relative_altitude_m or pose.relative_altitude_m <= 0:
            raise DetectionRejectedError(
                "Cannot project a detection without the aircraft's height above ground",
                details={"detection_id": event.detection_id, "code": "NO_AIRCRAFT_POSITION"},
            )

        camera = CameraModel(
            image_width=int(event.image_width),
            image_height=int(event.image_height),
            horizontal_fov_deg=float(event.horizontal_fov_deg),
            vertical_fov_deg=event.vertical_fov_deg,
        )
        try:
            projected = project_pixel_to_ground(
                drone_latitude=pose.latitude,
                drone_longitude=pose.longitude,
                height_above_ground_m=pose.relative_altitude_m,
                heading_deg=pose.heading_deg or 0.0,
                pixel_x=int(event.pixel_x),
                pixel_y=int(event.pixel_y),
                camera=camera,
                camera_pitch_deg=(
                    event.camera_pitch_deg if event.camera_pitch_deg is not None else -90.0
                ),
                roll_deg=pose.roll_deg,
                pitch_deg=pose.pitch_deg,
            )
        except ValueError as exc:
            raise DetectionRejectedError(
                f"Detection geolocation failed: {exc}",
                details={"detection_id": event.detection_id, "code": "PROJECTION_FAILED"},
            ) from exc

        return (
            projected.latitude,
            projected.longitude,
            projected.accuracy_m,
            projected.method,
            projected.warnings,
        )

    async def _resolve_mission(
        self, session: AsyncSession, drone_id: str
    ) -> Mission | None:
        """Find the active mission this aircraft is flying.

        Preference is the live assignment held in fleet state; the database is
        the fallback after a backend restart.
        """
        state = self._fleet.state(drone_id)
        if state.mission_id:
            mission = await session.get(Mission, uuid.UUID(state.mission_id))
            if mission is not None and mission.state in MISSION_ACTIVE_STATES:
                return mission

        drone_uuid = self._fleet.drone_uuid(drone_id)
        if drone_uuid is None:
            return None
        result = await session.execute(
            select(Mission)
            .join(MissionDroneAssignment, MissionDroneAssignment.mission_id == Mission.id)
            .where(
                MissionDroneAssignment.drone_uuid == drone_uuid,
                MissionDroneAssignment.released_at.is_(None),
                Mission.state.in_(list(MISSION_ACTIVE_STATES)),
            )
            .order_by(Mission.started_at.desc())
            .limit(1)
        )
        mission = result.scalar_one_or_none()
        if mission is not None:
            # Re-sync the live view so subsequent events skip the query.
            self._fleet.assign_mission(drone_id, str(mission.id))
        return mission


def _live_satellites(state: Any) -> int | None:
    gps = state.gps.value
    return gps.satellites if gps is not None else None


def _event_payload(event: DetectionEvent) -> dict[str, Any]:
    """Preserve the raw event as reported, for later re-examination."""
    return {
        "drone_id": event.drone_id,
        "detection_id": event.detection_id,
        "timestamp": event.timestamp.isoformat()
        if event.timestamp.tzinfo
        else event.timestamp.replace(tzinfo=UTC).isoformat(),
        "confidence": event.confidence,
        "latitude": event.latitude,
        "longitude": event.longitude,
        "pixel": [event.pixel_x, event.pixel_y]
        if event.pixel_x is not None
        else None,
        "image_size": [event.image_width, event.image_height]
        if event.image_width
        else None,
        "horizontal_fov_deg": event.horizontal_fov_deg,
        "camera_pitch_deg": event.camera_pitch_deg,
        "reported_accuracy_m": event.reported_accuracy_m,
        "model": {"name": event.model_name, "version": event.model_version},
        "image_reference": event.image_reference,
        "source": str(event.source),
        "extra": event.extra or {},
        "schema_version": event.schema_version,
        "sent_at": event.sent_at.isoformat() if event.sent_at else None,
        "buffered": event.buffered,
        "tracking_id": event.tracking_id,
        "track_frames": event.track_frames,
        "track_best_confidence": event.track_best_confidence,
        "camera_id": event.camera_id,
        "detection_status": event.detection_status,
        "bbox": event.bbox,
        "geolocation_method": event.geolocation_method,
        "vehicle_pose": event.vehicle_pose,
        "evidence_sha256": event.evidence_sha256,
        "received_at": datetime.now(UTC).isoformat(),
    }

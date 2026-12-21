"""Survivor, detection and delivery schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, computed_field, model_validator

from app.core.enums import (
    DeliveryConfirmationSource,
    DeliveryState,
    DetectionSource,
    SurvivorState,
)
from app.schemas.common import ORMModel


class VehiclePoseAtCapture(BaseModel):
    """Where the aircraft was, and how well it knew it, when the frame was taken.

    Recorded by the companion computer from its own (read-only) MAVLink feed.
    Lets the GCS judge a detection that arrives late -- buffered during a link
    outage -- without using the aircraft's *current* position by mistake.
    """

    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    relative_altitude_m: float | None = Field(default=None, ge=-100, le=5000)
    roll_deg: float | None = Field(default=None, ge=-180, le=180)
    pitch_deg: float | None = Field(default=None, ge=-180, le=180)
    yaw_deg: float | None = Field(default=None, ge=-360, le=360)
    gps_fix_type: int | None = Field(default=None, ge=0, le=8)
    satellites: int | None = Field(default=None, ge=0, le=255)
    gps_horizontal_accuracy_m: float | None = Field(default=None, ge=0, le=10000)
    #: Age of the pose sample relative to the frame (s).
    pose_age_s: float | None = Field(default=None, ge=0, le=60)


class DetectionEventRequest(BaseModel):
    """A detection reported by an onboard perception system.

    Either a computed coordinate, or the pixel plus camera geometry for the
    backend to project. A detection with neither is rejected: a survivor
    record needs a position that can be defended.
    """

    drone_id: str = Field(..., min_length=1, max_length=32)
    detection_id: str = Field(..., min_length=1, max_length=64,
                              description="Unique per drone, e.g. DET-001")
    timestamp: datetime
    confidence: float = Field(..., ge=0.0, le=1.0,
                              description="Classifier confidence, not position accuracy")

    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    #: Position error in metres, if the companion computed one.
    estimated_accuracy_m: float | None = Field(default=None, ge=0, le=10000)

    pixel_x: int | None = Field(default=None, ge=0)
    pixel_y: int | None = Field(default=None, ge=0)
    image_width: int | None = Field(default=None, gt=0)
    image_height: int | None = Field(default=None, gt=0)
    horizontal_fov_deg: float | None = Field(default=None, gt=0, lt=180)
    vertical_fov_deg: float | None = Field(default=None, gt=0, lt=180)
    camera_pitch_deg: float | None = Field(default=None, ge=-90, le=90)

    source: DetectionSource = DetectionSource.ONBOARD_AI
    model_name: str | None = Field(default=None, max_length=64)
    model_version: str | None = Field(default=None, max_length=32)
    image_reference: str | None = Field(default=None, max_length=255)
    camera_metadata: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)

    # -- message schema v1 (companion app, companion/) ----------------------
    schema_version: str = Field(default="0", pattern=r"^[012]$")
    #: When the companion transmitted (first attempt or retry).
    sent_at: datetime | None = None
    #: True when the event waited in the companion's offline buffer.
    buffered: bool = False
    tracking_id: str | None = Field(default=None, max_length=64)
    #: Schema v2 (Stage E1): frames the companion tracker saw this person in,
    #: and the track's best confidence. One track counts as one sighting.
    track_frames: int | None = Field(default=None, ge=1)
    track_best_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    camera_id: str | None = Field(default=None, max_length=64)
    #: The companion's own classification; the GCS decides survivor status.
    detection_status: str | None = Field(
        default=None, pattern=r"^(PERSON_DETECTED|POSSIBLE_SURVIVOR|UNCERTAIN)$")
    #: [x_min, y_min, x_max, y_max] in image pixels.
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    #: How the companion computed latitude/longitude, if it did.
    geolocation_method: str | None = Field(default=None, max_length=32)
    vehicle_pose: VehiclePoseAtCapture | None = None
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    model_config = {"protected_namespaces": ()}

    @model_validator(mode="after")
    def _image_geometry_is_consistent(self) -> DetectionEventRequest:
        w, h = self.image_width, self.image_height
        if self.pixel_x is not None and w is not None and self.pixel_x >= w:
            raise ValueError("pixel_x is outside the image")
        if self.pixel_y is not None and h is not None and self.pixel_y >= h:
            raise ValueError("pixel_y is outside the image")
        if self.bbox is not None:
            x0, y0, x1, y1 = self.bbox
            if not (0 <= x0 < x1 and 0 <= y0 < y1):
                raise ValueError("bbox must be [x_min, y_min, x_max, y_max] with min < max")
            if (w is not None and x1 > w) or (h is not None and y1 > h):
                raise ValueError("bbox extends outside the image")
        if self.schema_version in ("1", "2") and (self.sent_at is None
                                                   or self.camera_id is None):
            raise ValueError(f"schema_version {self.schema_version} requires sent_at "
                             "and camera_id")
        if self.schema_version == "2" and (self.tracking_id is None
                                           or self.track_frames is None):
            raise ValueError("schema_version 2 requires tracking_id and track_frames")
        return self

    @model_validator(mode="after")
    def _needs_a_position(self) -> DetectionEventRequest:
        has_coordinate = self.latitude is not None and self.longitude is not None
        has_pixel_geometry = (
            self.pixel_x is not None
            and self.pixel_y is not None
            and self.image_width is not None
            and self.image_height is not None
            and self.horizontal_fov_deg is not None
        )
        if not has_coordinate and not has_pixel_geometry:
            raise ValueError(
                "supply either latitude/longitude, or pixel coordinates with "
                "image size and horizontal_fov_deg"
            )
        return self


class DetectionIngestResponse(BaseModel):
    detection_id: uuid.UUID
    external_detection_id: str
    survivor_id: uuid.UUID | None = None
    survivor_code: str | None = None
    survivor_state: str | None = None
    created_new_survivor: bool
    matched_existing: bool
    match_distance_m: float | None = None
    confirmed: bool
    location_quality: str | None = None
    warnings: list[str] = Field(default_factory=list)


class SurvivorResponse(ORMModel):
    id: uuid.UUID
    mission_id: uuid.UUID
    survivor_code: str
    state: SurvivorState
    state_changed_at: datetime | None = None
    #: Classifier confidence of the best detection.
    best_confidence: float | None = None
    #: Position error in metres. Deliberately distinct from confidence.
    location_accuracy_m: float | None = None
    observation_count: int
    priority: int
    first_detected_at: datetime
    last_observed_at: datetime | None = None
    confirmed_at: datetime | None = None
    delivered_at: datetime | None = None
    rejection_reason: str | None = None
    notes: str | None = None
    duplicate_of_id: uuid.UUID | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def location_quality(self) -> str:
        from app.ai.evidence import location_quality
        from app.core.config import get_settings

        cfg = get_settings().survivor
        return str(location_quality(self.location_accuracy_m, has_position=True,
                                    valid_max_m=cfg.max_auto_confirm_accuracy_m,
                                    approximate_max_m=cfg.approximate_accuracy_m))


class SurvivorDetailResponse(SurvivorResponse):
    latitude: float
    longitude: float
    detections: list[DetectionRecordResponse] = Field(default_factory=list)
    delivery_tasks: list[DeliveryTaskResponse] = Field(default_factory=list)
    #: Computed with the same rule confirmation uses (app/ai/evidence.py):
    #: a different aircraft, or the same aircraft after ``independent_gap_s``.
    #: Frames and re-sent tracks are not evidence; the console shows this, not
    #: a raw count of detections.
    independent_sightings: int | None = None
    sightings_required: int | None = None
    independent_gap_s: float | None = None


# ---------------------------------------------------------------------------
# Stage E5: evidence chain (read-only)
# ---------------------------------------------------------------------------
class EvidencePolicy(BaseModel):
    confirmation_policy_version: str
    relook_policy_version: str
    sightings_required: int
    independent_gap_s: float
    min_track_frames: int
    max_accuracy_m: float
    single_detection_confirmation: bool
    relook_max_attempts: int | None = None


class EvidenceConfirmation(BaseModel):
    at: datetime
    #: DETECTION_EVIDENCE or OPERATOR (an administrator correction, never evidence).
    source: str | None = None
    operator_id: uuid.UUID | None = None
    reason: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)


class EvidenceVerdict(BaseModel):
    counted_sightings: int
    sightings_required: int
    #: What the detection rules still need, in words (open records only).
    missing: list[str] = Field(default_factory=list)
    confirmation: EvidenceConfirmation | None = None


class EvidenceSighting(BaseModel):
    index: int
    drone_id: str | None = None
    track: str
    first_detected_at: datetime
    detection_ids: list[str] = Field(default_factory=list)


class EvidenceDetection(BaseModel):
    detection_id: uuid.UUID
    external_detection_id: str
    drone_id: str | None = None
    detected_at: datetime
    confidence: float
    estimated_accuracy_m: float | None = None
    track: str | None = None
    #: COUNTED or NOT_COUNTED; ``code``/``reason`` say why.
    status: str
    code: str
    reason: str
    sighting: int | None = None


class EvidenceRelookAttempt(BaseModel):
    attempt: int
    outcome: str | None = None
    ended_at: str | None = None


class EvidenceRelook(BaseModel):
    task_id: uuid.UUID
    state: str
    retries: int
    assigned_drone_id: str | None = None
    dispatch_state: str | None = None
    blocked_reason: str | None = None
    seen_by: list[str] = Field(default_factory=list)
    flown_at: str | None = None
    attempts: list[EvidenceRelookAttempt] = Field(default_factory=list)


class DeliveryAttemptView(BaseModel):
    """One flight of a kit delivery. ``outcome`` None = under way."""

    number: int
    drone_id: str | None = None
    task_code: str | None = None
    assigned_at: str | None = None
    ended_at: str | None = None
    outcome: str | None = None
    kit_used: bool = False
    release_state: str | None = None
    release_accepted_at: str | None = None
    #: Where the aircraft was at the release. Where the kit landed is unknown.
    aircraft_to_drop_point_m: float | None = None
    aircraft_to_estimate_m: float | None = None
    estimate_accuracy_m: float | None = None


class DeliveryDecisionView(BaseModel):
    at: datetime
    kind: str | None = None
    outcome: str | None = None
    code: str | None = None
    reason: str = ""


class DeliveryProgressView(BaseModel):
    """One orchestrated kit delivery as recorded (Stage F6, read-only)."""

    task_id: uuid.UUID
    survivor_id: uuid.UUID | None = None
    survivor_code: str | None = None
    state: str
    stage: str
    drone_id: str | None = None
    dispatch_state: str | None = None
    blocked_reason: str | None = None
    kits_used: int = 0
    attempts: list[DeliveryAttemptView] = Field(default_factory=list)
    last_decision: DeliveryDecisionView | None = None


class KitAircraftView(BaseModel):
    drone_id: str
    #: ABOARD, or USED once its release was commanded.
    kit: str


class KitsView(BaseModel):
    kit_mass_g: int | None = None
    recorded_at: datetime | None = None
    aircraft: list[KitAircraftView] = Field(default_factory=list)


class MissionDeliveriesResponse(BaseModel):
    mission_id: uuid.UUID
    #: True only while the orchestrator's loop runs in this process.
    orchestrator_live: bool
    kits: KitsView
    deliveries: list[DeliveryProgressView] = Field(default_factory=list)


class EvidenceRecordRef(BaseModel):
    survivor_id: uuid.UUID
    survivor_code: str


class EvidenceRefused(BaseModel):
    detection_id: uuid.UUID
    external_detection_id: str
    drone_id: str | None = None
    detected_at: datetime
    distance_m: float
    rejection_reason: str | None = None


class EvidenceTimelineEntry(BaseModel):
    at: datetime
    event_type: str
    #: The record the entry belongs to (this one, or one merged into it).
    subject: str | None = None
    message: str
    from_state: str | None = None
    to_state: str | None = None
    reason: str | None = None
    confirmation_source: str | None = None
    operator_id: uuid.UUID | None = None
    drone_id: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    decision_kind: str | None = None
    code: str | None = None


class SurvivorEvidenceResponse(BaseModel):
    """Why a survivor record is in its state, from what is stored (Stage E5)."""

    version: str
    survivor_id: uuid.UUID
    survivor_code: str
    mission_id: uuid.UUID
    state: str
    latitude: float
    longitude: float
    location_accuracy_m: float | None = None
    policy: EvidencePolicy
    verdict: EvidenceVerdict
    sightings: list[EvidenceSighting] = Field(default_factory=list)
    detections: list[EvidenceDetection] = Field(default_factory=list)
    relooks: list[EvidenceRelook] = Field(default_factory=list)
    deliveries: list[DeliveryProgressView] = Field(default_factory=list)
    merged_into: EvidenceRecordRef | None = None
    merged_from: list[EvidenceRecordRef] = Field(default_factory=list)
    #: Refused detections near the record. Never linked to it, never evidence.
    refused_nearby: list[EvidenceRefused] = Field(default_factory=list)
    timeline: list[EvidenceTimelineEntry] = Field(default_factory=list)
    timeline_truncated: bool = False


class DetectionRecordResponse(ORMModel):
    id: uuid.UUID
    external_detection_id: str
    #: The aircraft that made the detection, resolved from its airframe record.
    drone_id: str | None = None
    source: DetectionSource
    detected_at: datetime
    received_at: datetime
    confidence: float
    estimated_accuracy_m: float | None = None
    geolocation_method: str | None = None
    accepted: bool
    rejection_reason: str | None = None
    is_duplicate_of_existing: bool
    duplicate_distance_m: float | None = None
    model_name: str | None = None
    model_version: str | None = None
    image_reference: str | None = None
    pixel_x: int | None = None
    pixel_y: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    #: As reported by the companion computer (camera id, gimbal angles...).
    camera_metadata: dict[str, Any] = Field(default_factory=dict)
    #: Raw event as stored (not serialised; the fields below are read from it).
    payload: dict[str, Any] = Field(default_factory=dict, exclude=True)

    def _event(self) -> dict[str, Any]:
        event = self.payload.get("event") if isinstance(self.payload, dict) else None
        return event if isinstance(event, dict) else {}

    @computed_field  # type: ignore[prop-decorator]
    @property
    def tracking_id(self) -> str | None:
        return self._event().get("tracking_id")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def detection_status(self) -> str | None:
        """The companion's own label: PERSON_DETECTED / POSSIBLE_SURVIVOR / UNCERTAIN."""
        return self._event().get("detection_status")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def camera_id(self) -> str | None:
        return self._event().get("camera_id")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def buffered(self) -> bool:
        return bool(self._event().get("buffered"))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def bbox(self) -> list[float] | None:
        return self._event().get("bbox")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def location_quality(self) -> str:
        from app.ai.evidence import location_quality
        from app.core.config import get_settings

        cfg = get_settings().survivor
        return str(location_quality(self.estimated_accuracy_m, has_position=self.accepted,
                                    valid_max_m=cfg.max_auto_confirm_accuracy_m,
                                    approximate_max_m=cfg.approximate_accuracy_m))

    model_config = {"from_attributes": True, "protected_namespaces": ()}


class SurvivorConfirmRequest(BaseModel):
    notes: str | None = Field(default=None, max_length=2000)


class SurvivorRejectRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=255)


class SurvivorDuplicateRequest(BaseModel):
    primary_survivor_id: uuid.UUID


class SurvivorSummaryResponse(BaseModel):
    found: int
    delivered: int
    pending_delivery: int
    confirmed: int
    duplicates: int
    rejected: int
    by_state: dict[str, int]


# ---------------------------------------------------------------------------
# delivery
# ---------------------------------------------------------------------------
class DeliveryCreateRequest(BaseModel):
    survivor_id: uuid.UUID
    #: Leave unset to let the dispatcher choose the safest available aircraft.
    drone_id: str | None = Field(default=None, max_length=32)
    priority: int = Field(default=0, ge=0, le=100)
    payload_type: str | None = Field(default=None, max_length=64)
    payload_mass_g: int | None = Field(default=None, ge=0, le=100000)
    dispatch_immediately: bool = True
    idempotency_key: str | None = Field(default=None, max_length=128)


class DeliveryTaskResponse(ORMModel):
    id: uuid.UUID
    mission_id: uuid.UUID
    survivor_id: uuid.UUID
    drone_uuid: uuid.UUID | None = None
    task_code: str
    state: DeliveryState
    state_changed_at: datetime | None = None
    priority: int
    planned_distance_m: float | None = None
    estimated_duration_s: float | None = None
    delivery_altitude_m: float | None = None
    payload_type: str | None = None
    payload_mass_g: int | None = None
    assigned_at: datetime | None = None
    departed_at: datetime | None = None
    arrived_at: datetime | None = None
    delivered_at: datetime | None = None
    completed_at: datetime | None = None
    confirmation_source: DeliveryConfirmationSource | None = None
    confirmation_detail: str | None = None
    failure_reason: str | None = None
    cancellation_reason: str | None = None
    safety_evaluation: dict[str, Any] = Field(default_factory=dict)


class DeliveryDetailResponse(DeliveryTaskResponse):
    drone_id: str | None = None
    survivor_code: str | None = None
    target: dict[str, float] | None = None
    events: list[DeliveryEventResponse] = Field(default_factory=list)


class DeliveryEventResponse(ORMModel):
    id: uuid.UUID
    occurred_at: datetime
    event_type: str
    from_state: str | None = None
    to_state: str | None = None
    message: str | None = None
    automatic: bool
    evidence: dict[str, Any] = Field(default_factory=dict)


class DeliveryDispatchResponse(BaseModel):
    task_code: str
    drone_id: str | None = None
    dispatched: bool
    target: dict[str, float] | None = None
    command: dict[str, Any] | None = None
    safety: dict[str, Any] | None = None
    detail: str | None = None


class DeliveryConfirmationRequest(BaseModel):
    """Physical confirmation that a payload was released.

    ``confirmed=false`` records a failed release, which is as important to
    capture as a successful one.
    """

    source: DeliveryConfirmationSource
    confirmed: bool = True
    detail: str = Field(..., min_length=1, max_length=255)
    evidence: dict[str, Any] = Field(default_factory=dict)


class DeliveryReleaseRequest(BaseModel):
    confirmation_timeout_s: float = Field(default=60.0, ge=1.0, le=600.0)


class DeliveryCancelRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=255)


class DeliverySafetyResponse(BaseModel):
    drone_id: str
    safe: bool
    distance_m: float | None = None
    estimated_duration_s: float | None = None
    estimated_battery_cost_pct: float | None = None
    battery_after_pct: float | None = None
    checks: list[dict[str, Any]]


SurvivorDetailResponse.model_rebuild()
DeliveryDetailResponse.model_rebuild()

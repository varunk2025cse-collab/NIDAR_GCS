"""System, alert, event and video schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.enums import AlertCategory, AlertSeverity, ComponentStatus
from app.schemas.common import ORMModel
from app.schemas.mission import MissionResponse


class ComponentHealthResponse(BaseModel):
    component: str
    status: ComponentStatus
    detail: str | None = None
    latency_ms: float | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class SystemHealthResponse(BaseModel):
    """Measured subsystem status.

    Every entry is the result of an actual check. A component that cannot be
    measured reports UNKNOWN rather than OK.
    """

    status: ComponentStatus
    checked_at: datetime
    uptime_s: float
    environment: str
    components: list[ComponentHealthResponse]


class AlertResponse(ORMModel):
    id: uuid.UUID
    mission_id: uuid.UUID | None = None
    drone_uuid: uuid.UUID | None = None
    category: AlertCategory
    severity: AlertSeverity
    code: str
    message: str
    raised_at: datetime
    cleared_at: datetime | None = None
    active: bool
    acknowledged_at: datetime | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)


class ActiveAlertResponse(BaseModel):
    alert_id: uuid.UUID | None = None
    code: str
    category: str
    severity: str
    message: str
    drone_id: str | None = None
    mission_id: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    raised_at: datetime
    last_seen_at: datetime
    acknowledged_at: datetime | None = None


class MissionEventResponse(ORMModel):
    id: uuid.UUID
    mission_id: uuid.UUID | None = None
    drone_uuid: uuid.UUID | None = None
    survivor_id: uuid.UUID | None = None
    delivery_task_id: uuid.UUID | None = None
    occurred_at: datetime
    event_type: str
    severity: AlertSeverity
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class AuditLogResponse(ORMModel):
    id: uuid.UUID
    occurred_at: datetime
    operator_username: str | None = None
    operator_role: str | None = None
    mission_id: uuid.UUID | None = None
    drone_uuid: uuid.UUID | None = None
    command_id: uuid.UUID | None = None
    action: str
    request_id: str | None = None
    result: str
    acknowledgement: str | None = None
    failure_reason: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class ExecutionStateResponse(BaseModel):
    """What the execution gate answers for a protected command right now."""

    state: Literal["DISABLED", "AVAILABLE"]
    reason_code: str | None = None
    reason: str


class FleetCountsResponse(BaseModel):
    configured: int
    enabled: int
    linked: int
    identity_verified: int


class SafetyAircraftResponse(BaseModel):
    drone_id: str
    role: str
    enabled: bool
    connection_state: str | None = None
    identity_verified: bool


class SafetyStateResponse(BaseModel):
    """The facts every console workspace shows permanently.

    ``environment`` is the configured deployment profile; ``aircraft_source``
    is evidence from verified identities; ``execution`` is read from the real
    execution gate. See app.services.safety_state.
    """

    environment: str
    drone_connections_enabled: bool
    aircraft_source: str
    execution: ExecutionStateResponse
    fleet: FleetCountsResponse
    aircraft: list[SafetyAircraftResponse]
    generated_at: datetime


class DashboardResponse(BaseModel):
    """One call backing the dashboard header and side panels.

    Everything here is derived from live state and the database at request
    time; nothing is cached from an earlier mission.
    """

    mission_active: bool
    mission: MissionResponse | None = None
    drones_online: int
    drones_total: int
    survivors_found: int
    survivors_delivered: int
    mission_elapsed_s: float | None = None
    mission_remaining_s: float | None = None
    fleet: list[dict[str, Any]]
    active_alerts: list[ActiveAlertResponse]
    recent_events: list[MissionEventResponse]
    system_health: SystemHealthResponse
    safety: SafetyStateResponse
    generated_at: datetime


class StreamStatusResponse(BaseModel):
    camera_id: str
    reachable: bool
    status: str
    checked_at: datetime | None = None
    latency_ms: float | None = None
    detail: str | None = None


class CameraResponse(BaseModel):
    """Camera metadata. Video itself never passes through this backend."""

    camera_id: str
    drone_id: str
    label: str
    kind: str
    protocol: str
    stream_url: str
    resolution: str | None = None
    framerate: int | None = None
    ai_overlay: bool
    enabled: bool
    attributes: dict[str, Any] = Field(default_factory=dict)
    stream_status: dict[str, Any]
    #: NOT_CONFIGURED | SOURCE_UNREACHABLE | CONNECTING | LIVE | STALE |
    #: PLAYBACK_ERROR, as measured by the backend (TCP probe + gateway API).
    #: The browser player refines this with what it actually decodes.
    video_state: dict[str, Any] = Field(default_factory=dict)
    #: The gateway serving this camera and what its status API last reported.
    gateway: dict[str, Any] | None = None
    #: How a browser plays this camera. For gateway cameras ``url`` is null:
    #: the browser must open a session to get a token-bearing endpoint.
    playback: dict[str, Any] = Field(default_factory=dict)
    transport_note: str


class PlaybackSessionResponse(BaseModel):
    """What a browser needs to start one playback session."""

    camera_id: str
    protocol: str
    url: str
    #: TOKEN (gateway admission) or NONE (legacy direct endpoint).
    auth: str
    #: Present as ``Authorization: Bearer`` on the WHEP request. Null when the
    #: token is already in ``url`` or no admission control exists.
    token: str | None = None
    expires_at: datetime | None = None


class GatewayAuthPayload(BaseModel):
    """The body MediaMTX posts to its ``authHTTPAddress``."""

    model_config = {"extra": "ignore"}

    action: str = ""
    path: str = ""
    protocol: str = ""
    ip: str = ""
    user: str | None = None
    password: str | None = None
    token: str | None = None
    query: str | None = None
    id: str | None = None


class RecentDetectionResponse(BaseModel):
    """A detection as the camera overlay needs it. Raw evidence, not belief."""

    detection_id: uuid.UUID
    external_detection_id: str
    drone_id: str | None
    #: From the companion computer's camera_metadata.camera_id. Without it a
    #: detection cannot be placed on a particular feed.
    camera_id: str | None
    survivor_id: uuid.UUID | None
    accepted: bool
    rejection_reason: str | None
    confidence: float
    detected_at: datetime
    received_at: datetime
    #: Seconds since the backend received it, at response time.
    age_s: float
    pixel_x: int | None
    pixel_y: int | None
    image_width: int | None
    image_height: int | None
    #: [x, y, w, h] in image pixels, only if the companion computer sent one.
    bbox: list[float] | None = None
    model_name: str | None = None
    image_reference: str | None = None


class VideoSummaryResponse(BaseModel):
    total: int
    enabled: int
    reachable: int
    unreachable: list[str]
    checked: int
    gateways: int = 0
    states: dict[str, int] = Field(default_factory=dict)

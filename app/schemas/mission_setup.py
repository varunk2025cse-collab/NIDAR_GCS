"""Schemas for boundary import, automatic planning, setup summary and the
decision log."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.enums import MissionState


class ImportIssueSchema(BaseModel):
    code: str
    message: str


class LatLonSchema(BaseModel):
    latitude: float
    longitude: float


class BoundaryImportResponse(BaseModel):
    valid: bool
    applied: bool
    filename: str
    size_bytes: int
    sha256: str
    format: str | None = None
    boundary: list[LatLonSchema] | None = None
    launch_point: LatLonSchema | None = None
    area_m2: float | None = None
    crs: dict[str, str] = Field(default_factory=dict)
    planning_crs: str | None = None
    errors: list[ImportIssueSchema] = Field(default_factory=list)
    warnings: list[ImportIssueSchema] = Field(default_factory=list)
    imported_at: datetime | None = None


class AutoPlanRequest(BaseModel):
    #: Ground spacing between passes, from the camera footprint at the search
    #: altitude. Required: there is no camera model to derive it from.
    line_spacing_m: float = Field(..., gt=0, le=500)
    altitude_m: float | None = Field(default=None, gt=0, le=500)
    #: Optional cruise speed; without it no duration is estimated.
    speed_mps: float | None = Field(default=None, gt=0, le=30)


class PlanIssueSchema(BaseModel):
    code: str
    message: str


class PlannedSectorSchema(BaseModel):
    sector_code: str
    area_m2: float
    route_length_m: float | None = None
    estimated_duration_s: float | None = None
    drone_id: str | None = None


class GeometryStatusSchema(BaseModel):
    status: Literal["VALID", "INVALID", "MISSING", "UNKNOWN"]
    area_m2: float | None = None


class PlanningStatusSchema(BaseModel):
    status: Literal["PLANNED", "PARTIAL", "FAILED"]
    scouts: list[str]
    sectors: list[PlannedSectorSchema]
    allocation_basis: str | None = None
    total_route_length_m: float | None = None
    estimated_search_duration_s: float | None = None
    issues: list[PlanIssueSchema]


class StatusDetailSchema(BaseModel):
    status: str
    detail: str


class AutoPlanResponse(BaseModel):
    mission_id: uuid.UUID
    geometry: GeometryStatusSchema
    planning: PlanningStatusSchema
    readiness: StatusDetailSchema
    execution_authorization: StatusDetailSchema


class OperatorInputsSchema(BaseModel):
    interventions: int
    safety_actions: int
    by_category: dict[str, int]
    source: str


class MissionSetupResponse(BaseModel):
    mission_id: uuid.UUID
    state: MissionState
    mode: Literal["SETUP", "EXECUTION", "DEBRIEF"]
    permitted_actions: list[str]
    operator_inputs: OperatorInputsSchema
    boundary: dict[str, Any]
    plan: dict[str, int]
    preflight: dict[str, Any] | None = None
    execution_authorization: Literal["UNAVAILABLE"]


class DecisionSchema(BaseModel):
    event_id: str
    mission_id: str | None = None
    occurred_at: datetime
    provenance: str | None = None
    kind: str
    outcome: str
    reason: str
    drone_id: str | None = None
    sector_code: str | None = None
    task_id: str | None = None
    survivor_id: str | None = None
    delivery_task_id: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = None
    uncertainty_m: float | None = None


class DecisionLogResponse(BaseModel):
    mission_id: uuid.UUID
    decisions: list[DecisionSchema]
    not_yet_implemented: list[str]

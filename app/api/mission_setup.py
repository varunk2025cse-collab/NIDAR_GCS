"""Mission setup endpoints: boundary import, automatic plan, setup summary,
and the decision log.

Everything that changes the mission here is refused outside SETUP mode
(``MISSION_CONFIGURATION_LOCKED``). Nothing here sends anything to an
aircraft, and a successful plan never grants execution authority.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, UploadFile
from geoalchemy2.shape import from_shape
from shapely.geometry import Point
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import desc, select

from app.api.deps import DbSession, OperatorPrincipal, Services, ViewerPrincipal
from app.core.enums import AlertSeverity, SectorState
from app.core.exceptions import ConflictError, ValidationError
from app.core.logging import get_logger
from app.core.mission_import import MAX_IMPORT_BYTES, CsvMapping, import_boundary
from app.models.event import MissionEvent
from app.schemas.mission_setup import (
    AutoPlanRequest,
    AutoPlanResponse,
    BoundaryImportResponse,
    DecisionLogResponse,
    MissionSetupResponse,
)
from app.services.auto_planner import auto_plan
from app.services.decision_log import DECISION_EVENT, FUTURE_KINDS, decision_view
from app.services.mission_mode import (
    PERMITTED_ACTIONS,
    operating_mode,
    operator_input_counts,
    require_setup_mode,
    summarise_inputs,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/missions", tags=["mission setup"])

BOUNDARY_IMPORTED_EVENT = "MISSION_BOUNDARY_IMPORTED"


@router.post("/{mission_id}/boundary-import", response_model=BoundaryImportResponse)
async def import_mission_boundary(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    file: Annotated[UploadFile, File(description="KML, GeoJSON or CSV boundary file")],
    apply: Annotated[bool, Query(description="false = validate and preview only")] = False,
    file_format: Annotated[str | None, Form()] = None,
    csv_latitude: Annotated[str | None, Form()] = None,
    csv_longitude: Annotated[str | None, Form()] = None,
    csv_role: Annotated[str | None, Form()] = None,
) -> BoundaryImportResponse:
    """Validate an organiser-provided boundary file; with ``apply=true`` also
    make it the mission's search area (and launch point, if the file names one).

    Parsing is offline and never repairs an ambiguous file. Applying is
    refused outside SETUP mode and while a sector plan exists.
    """
    mission = await services.missions.get(session, mission_id)
    require_setup_mode(mission.state, "Boundary import")

    data = await file.read(MAX_IMPORT_BYTES + 1)
    mapping = (
        CsvMapping(csv_latitude, csv_longitude, csv_role or None)
        if csv_latitude and csv_longitude
        else None
    )
    result = import_boundary(
        data, file.filename or "upload", fmt=file_format or None, csv_mapping=mapping
    )
    payload: dict[str, Any] = {**result.as_dict(), "applied": False}

    if not apply:
        return BoundaryImportResponse.model_validate(payload)
    if not result.valid or result.boundary is None:
        raise ValidationError(
            "The boundary file is not valid; nothing was changed",
            details={"errors": [e.as_dict() for e in result.errors]},
        )
    sectors = await services.search.list_sectors(session, mission_id)
    if sectors:
        raise ConflictError(
            "The search area cannot change while sectors exist; clear the sector plan first",
            details={"sector_count": len(sectors)},
        )

    mission.search_area = from_shape(
        ShapelyPolygon([(lon, lat) for lat, lon in result.boundary]), srid=4326
    )
    if result.launch_point is not None:
        lat, lon = result.launch_point
        mission.launch_point = from_shape(Point(lon, lat), srid=4326)
    await session.flush()
    event = await services.events.record(
        event_type=BOUNDARY_IMPORTED_EVENT,
        message=(
            f"Search boundary imported from {result.filename} "
            f"({result.format}, {result.area_m2:.0f} m²)"
        ),
        severity=AlertSeverity.WARNING if result.warnings else AlertSeverity.INFO,
        mission_id=mission.id,
        operator_id=principal.operator_id,
        session=session,
        data={
            "filename": result.filename,
            "format": str(result.format),
            "sha256": result.sha256,
            "size_bytes": result.size_bytes,
            "area_m2": result.area_m2,
            "vertex_count": len(result.boundary),
            "launch_point_set": result.launch_point is not None,
            "crs": result.crs,
            "planning_crs": result.planning_crs,
            "warnings": [w.as_dict() for w in result.warnings],
        },
    )
    logger.info("mission_boundary_imported", mission_id=str(mission_id),
                file_sha256=result.sha256, operator=principal.username)
    payload["applied"] = True
    payload["imported_at"] = event.occurred_at if event else None
    return BoundaryImportResponse.model_validate(payload)


@router.post("/{mission_id}/auto-plan", response_model=AutoPlanResponse)
async def generate_auto_plan(
    mission_id: uuid.UUID,
    payload: AutoPlanRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> AutoPlanResponse:
    """Partition the search area, generate routes and allocate scouts.

    Planning only: no aircraft is contacted and nothing is uploaded.
    """
    mission = await services.missions.get(session, mission_id)
    result = await auto_plan(
        session,
        mission,
        services=services,
        line_spacing_m=payload.line_spacing_m,
        speed_mps=payload.speed_mps,
        altitude_m=payload.altitude_m,
        principal=principal,
    )
    return AutoPlanResponse.model_validate(result.as_dict())


@router.get("/{mission_id}/setup", response_model=MissionSetupResponse)
async def mission_setup(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> MissionSetupResponse:
    """Mode, permitted actions, recorded operator inputs and setup progress,
    all derived from persisted mission data."""
    mission = await services.missions.get(session, mission_id)
    mode = operating_mode(mission.state)
    sectors = await services.search.list_sectors(session, mission_id)
    routed = [s for s in sectors if (s.attributes or {}).get("route_metrics")]
    assigned = [s for s in sectors if s.state is not SectorState.UNASSIGNED]

    async def latest(event_type: str) -> MissionEvent | None:
        row = await session.execute(
            select(MissionEvent)
            .where(MissionEvent.mission_id == mission_id, MissionEvent.event_type == event_type)
            .order_by(desc(MissionEvent.occurred_at))
            .limit(1)
        )
        return row.scalar_one_or_none()

    imported = await latest(BOUNDARY_IMPORTED_EVENT)
    preflight = await latest("PREFLIGHT_RUN")
    counts = await operator_input_counts(session, mission_id)
    return MissionSetupResponse.model_validate({
        "mission_id": mission_id,
        "state": mission.state,
        "mode": mode,
        "permitted_actions": list(PERMITTED_ACTIONS[mode]),
        "operator_inputs": summarise_inputs(counts),
        "boundary": {
            "present": mission.search_area is not None,
            "imported_file": (
                {
                    "filename": imported.data.get("filename"),
                    "format": imported.data.get("format"),
                    "sha256": imported.data.get("sha256"),
                    "area_m2": imported.data.get("area_m2"),
                    "imported_at": imported.occurred_at,
                    "warning_count": len(imported.data.get("warnings") or []),
                }
                if imported
                else None
            ),
        },
        "plan": {
            "sector_count": len(sectors),
            "routed_sector_count": len(routed),
            "assigned_sector_count": len(assigned),
        },
        "preflight": (
            {
                "ran_at": preflight.occurred_at,
                "ready": bool((preflight.data or {}).get("ready")),
                "blocking_count": int((preflight.data or {}).get("blocking_count") or 0),
            }
            if preflight
            else None
        ),
        "execution_authorization": "UNAVAILABLE",
    })


@router.get("/{mission_id}/decisions", response_model=DecisionLogResponse)
async def mission_decisions(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> DecisionLogResponse:
    """Autonomous decisions recorded for this mission, newest first."""
    await services.missions.get(session, mission_id)
    events = await services.events.timeline(
        session, mission_id=mission_id, limit=limit, event_types=[DECISION_EVENT]
    )
    decisions = [d for e in events if (d := decision_view(e)) is not None]
    return DecisionLogResponse.model_validate({
        "mission_id": mission_id,
        "decisions": decisions,
        "not_yet_implemented": [str(k) for k in FUTURE_KINDS],
    })

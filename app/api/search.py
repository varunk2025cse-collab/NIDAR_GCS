"""Search sector planning, assignment and progress."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from geoalchemy2.shape import to_shape

from app.api.deps import (
    DbSession,
    OperatorPrincipal,
    RequestId,
    Services,
    ViewerPrincipal,
)
from app.core.enums import MissionState
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.schemas.common import MessageResponse
from app.schemas.mission import (
    SectorAssignRequest,
    SectorAutoPartitionRequest,
    SectorCoverageResponse,
    SectorCreateRequest,
    SectorResponse,
    WaypointGenerateRequest,
    WaypointResponse,
)
from app.services.search_manager import (
    estimate_line_spacing_m,
    progress_status,
    reported_progress,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/missions/{mission_id}/sectors", tags=["search"])


@router.get("", response_model=list[SectorResponse])
async def list_sectors(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> list[SectorResponse]:
    sectors = await services.search.list_sectors(session, mission_id)
    return [_sector_response(s) for s in sectors]


def _waypoint_response(waypoint) -> WaypointResponse:
    point = to_shape(waypoint.position)
    return WaypointResponse(
        id=waypoint.id,
        sequence=waypoint.sequence,
        latitude=point.y,
        longitude=point.x,
        relative_altitude_m=waypoint.relative_altitude_m,
        speed_mps=waypoint.speed_mps,
        acceptance_radius_m=waypoint.acceptance_radius_m,
        action=waypoint.action,
    )


def _sector_response(sector) -> SectorResponse:
    """Render a sector without presenting unmeasured coverage as zero."""
    payload = SectorResponse.model_validate(sector).model_dump()
    payload["progress"] = reported_progress(sector)
    payload["progress_status"] = str(progress_status(sector))
    route_metrics = (sector.attributes or {}).get("route_metrics", {})
    payload["route_length_m"] = route_metrics.get("route_length_m")
    payload["estimated_duration_s"] = route_metrics.get("estimated_duration_s")
    payload["workload_basis"] = route_metrics.get("workload_basis")
    return SectorResponse.model_validate(payload)


@router.post("", response_model=SectorResponse, status_code=status.HTTP_201_CREATED)
async def create_sector(
    mission_id: uuid.UUID,
    payload: SectorCreateRequest,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> SectorResponse:
    mission = await services.missions.get(session, mission_id)
    await services.geofence.load_for_mission(session, mission_id)
    sector = await services.search.create_sector(
        session,
        mission,
        sector_code=payload.sector_code,
        polygon=payload.polygon.as_tuples(),
        priority=payload.priority,
        search_altitude_m=payload.search_altitude_m,
    )
    return _sector_response(sector)


@router.post("/auto-partition", response_model=list[SectorResponse])
async def auto_partition(
    mission_id: uuid.UUID,
    payload: SectorAutoPartitionRequest,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> list[SectorResponse]:
    """Split the mission search area into strips, one per aircraft."""
    mission = await services.missions.get(session, mission_id)
    sectors = await services.search.auto_partition(
        session, mission, payload.sector_count, prefix=payload.prefix
    )
    return [_sector_response(s) for s in sectors]


@router.get("/coverage", response_model=SectorCoverageResponse)
async def coverage(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> SectorCoverageResponse:
    """Coverage, computed from real ArduPilot mission-item progress."""
    return SectorCoverageResponse.model_validate(
        await services.search.coverage_summary(session, mission_id)
    )


@router.get("/geojson")
async def sectors_geojson(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> dict:
    return await services.search.sectors_geojson(session, mission_id)


@router.post("/auto-assign", response_model=MessageResponse)
async def auto_assign(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MessageResponse:
    """Spread unassigned sectors across the connected scouts."""
    mission = await services.missions.get(session, mission_id)
    assignments, workload_basis = await services.search.auto_assign(
        session, mission, principal
    )
    return MessageResponse(
        message=f"{len(assignments)} sector(s) assigned",
        detail={
            "assignments": [{"sector": s, "drone_id": d} for s, d in assignments],
            "workload_basis": workload_basis,
        },
    )


@router.post("/{sector_id}/assign", response_model=SectorResponse)
async def assign_sector(
    mission_id: uuid.UUID,
    sector_id: uuid.UUID,
    payload: SectorAssignRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> SectorResponse:
    """Request a sector for an aircraft. Judged by D2 like every assignment:
    stale telemetry, low battery, missing capability evidence, another mission
    or an existing task refuse it (409, with the refusal persisted)."""
    mission = await services.missions.get(session, mission_id)
    sector = await _mission_sector(services, session, mission_id, sector_id)
    outcome = await services.orchestrator.assign_sector_by_request(
        session, mission, sector, payload.drone_id, principal)
    await _refuse_if_needed(services, session, mission_id, outcome, "operator sector request")
    return _sector_response(sector)


async def _mission_sector(services, session, mission_id: uuid.UUID, sector_id: uuid.UUID):
    sector = await services.search.get_sector(session, sector_id)
    if sector.mission_id != mission_id:
        raise NotFoundError("Sector not found in this mission",
                            details={"sector_id": str(sector_id)})
    return sector


async def _refuse_if_needed(services, session, mission_id: uuid.UUID, outcome,
                            source: str) -> None:
    """Persist a refusal, then report it. The request transaction would roll
    back on the error, so the explanation is committed first."""
    if outcome.accepted:
        return
    await session.rollback()
    await services.orchestrator.record_ownership_refusal(
        session, mission_id, outcome, source=source, recovery=False)
    await session.commit()
    raise ConflictError(outcome.message, code=outcome.code, details=outcome.as_dict())


@router.post("/{sector_id}/waypoints", response_model=list[WaypointResponse])
async def generate_waypoints(
    mission_id: uuid.UUID,
    sector_id: uuid.UUID,
    payload: WaypointGenerateRequest,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> list[WaypointResponse]:
    """Generate the lawnmower plan for a sector.

    Give either an explicit ``line_spacing_m`` or the camera
    ``horizontal_fov_deg``, from which the spacing is computed for the search
    altitude at the configured overlap.
    """
    sector = await services.search.get_sector(session, sector_id)
    altitude = payload.altitude_m or sector.search_altitude_m

    spacing = payload.line_spacing_m
    if spacing is None:
        if payload.horizontal_fov_deg is None or not altitude:
            raise ValidationError(
                "Provide line_spacing_m, or horizontal_fov_deg together with a "
                "search altitude, so the spacing actually covers the ground",
                details={"altitude_m": altitude},
            )
        spacing = estimate_line_spacing_m(
            altitude, payload.horizontal_fov_deg, payload.overlap_fraction
        )

    waypoints = await services.search.generate_waypoints(
        session,
        sector,
        line_spacing_m=spacing,
        altitude_m=payload.altitude_m,
        speed_mps=payload.speed_mps,
    )
    return [_waypoint_response(w) for w in waypoints]


@router.get("/{sector_id}/waypoints", response_model=list[WaypointResponse])
async def list_waypoints(
    mission_id: uuid.UUID,
    sector_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> list[WaypointResponse]:
    """The planned path for a sector, in flight order, for review on the map."""
    sector = await services.search.get_sector(session, sector_id)
    return [_waypoint_response(w) for w in await services.search.waypoints_of(session, sector)]


@router.delete("", response_model=MessageResponse)
async def clear_sector_plan(
    mission_id: uuid.UUID,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MessageResponse:
    """Discard the sector plan so the search area can be re-partitioned.

    Only before launch, and only while no sector has been started.
    """
    mission = await services.missions.get(session, mission_id)
    if mission.state not in (MissionState.DRAFT, MissionState.READY):
        raise ConflictError(
            f"Mission is {mission.state}; the sector plan can only be cleared before launch",
            details={"state": str(mission.state)},
        )
    # Open tasks are cancelled with history first (the task rows outlive the
    # sectors: sector_id is SET NULL); clear_plan refuses if any remain.
    cancelled = await services.orchestrator.cancel_for_plan_clear(session, mission)
    deleted = await services.search.clear_plan(session, mission)
    if cancelled.cancelled:
        return MessageResponse(message=f"{deleted} sector(s) deleted",
                               detail={"deleted": deleted,
                                       "tasks_cancelled": cancelled.cancelled})
    return MessageResponse(message=f"{deleted} sector(s) deleted", detail={"deleted": deleted})


@router.post("/{sector_id}/start")
async def start_sector(
    mission_id: uuid.UUID,
    sector_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
) -> dict:
    """Upload the sector plan to its aircraft and start it.

    The sector becomes IN_PROGRESS only when ArduPilot confirms the mission started.
    """
    sector = await services.search.get_sector(session, sector_id)
    return await services.search.upload_and_start(
        session, sector, principal, request_id=request_id
    )


@router.post("/{sector_id}/release", response_model=SectorResponse)
async def release_sector(
    mission_id: uuid.UUID,
    sector_id: uuid.UUID,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
    reason: Annotated[str, Query(min_length=3, max_length=255)] = "released by operator",
) -> SectorResponse:
    mission = await services.missions.get(session, mission_id)
    sector = await _mission_sector(services, session, mission_id, sector_id)
    outcome = await services.orchestrator.release_sector_by_request(
        session, mission, sector, reason)
    await _refuse_if_needed(services, session, mission_id, outcome, "operator sector release")
    return _sector_response(sector)


@router.post("/sync-progress", response_model=MessageResponse)
async def sync_progress(
    mission_id: uuid.UUID,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MessageResponse:
    """Pull current sector coverage from live aircraft mission progress."""
    updated = await services.search.sync_progress(session, mission_id)
    return MessageResponse(
        message=f"{updated} sector(s) updated from live telemetry",
        detail={"updated": updated},
    )

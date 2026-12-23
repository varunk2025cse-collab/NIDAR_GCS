"""Mission lifecycle endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from geoalchemy2.shape import from_shape
from shapely.geometry import Point
from shapely.geometry import Polygon as ShapelyPolygon

from app.api.deps import (
    ClientIp,
    DbSession,
    OperatorPrincipal,
    RequestId,
    Services,
    ViewerPrincipal,
)
from app.core.enums import MissionState
from app.core.exceptions import ConflictError, PreflightFailedError
from app.core.logging import get_logger
from app.schemas.common import MessageResponse
from app.schemas.mission import (
    AbortRequest,
    AssignDronesRequest,
    MissionCreateRequest,
    MissionPlanReviewRequest,
    MissionPlanReviewResponse,
    MissionResponse,
    MissionStartResponse,
    MissionStatusResponse,
    MissionUpdateRequest,
    PreflightResponse,
    WorkflowResponse,
)
from app.services.delivery_kits import kit_candidates, kit_evidence, validate_kits
from app.services.execution_authorization import validate_execution_gate
from app.services.mission_budget import mission_budget
from app.services.mission_review import (
    latest_approval,
    plan_fingerprint,
    preflight_fingerprint,
    warning_fingerprint,
    warning_snapshot,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/missions", tags=["missions"])


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
@router.get("", response_model=list[MissionResponse])
async def list_missions(
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[MissionResponse]:
    missions = await services.missions.list_missions(session, limit=limit, offset=offset)
    return [MissionResponse.model_validate(m) for m in missions]


@router.post("", response_model=MissionResponse, status_code=status.HTTP_201_CREATED)
async def create_mission(
    payload: MissionCreateRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MissionResponse:
    mission = await services.missions.create(
        session,
        name=payload.name,
        principal=principal,
        description=payload.description,
        launch_point=payload.launch_point.as_tuple() if payload.launch_point else None,
        launch_altitude_amsl_m=payload.launch_altitude_amsl_m,
        search_area=payload.search_area.as_tuples() if payload.search_area else None,
        search_altitude_m=payload.search_altitude_m,
        delivery_altitude_m=payload.delivery_altitude_m,
        max_duration_s=payload.max_duration_s,
        parameters=payload.parameters,
    )
    if payload.drone_ids:
        await services.missions.assign_drones(session, mission, payload.drone_ids)
    return MissionResponse.model_validate(mission)


@router.get("/active", response_model=MissionResponse | None)
async def active_mission(
    _: ViewerPrincipal, services: Services, session: DbSession
) -> MissionResponse | None:
    mission = await services.missions.active_mission(session)
    return MissionResponse.model_validate(mission) if mission else None


@router.get("/{mission_id}", response_model=MissionResponse)
async def get_mission(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> MissionResponse:
    mission = await services.missions.get(session, mission_id)
    return MissionResponse.model_validate(mission)


@router.patch("/{mission_id}", response_model=MissionResponse)
async def update_mission(
    mission_id: uuid.UUID,
    payload: MissionUpdateRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MissionResponse:
    """Edit a mission plan.

    Only permitted before the mission goes live: changing the plan under a
    flying aircraft would put the GCS view and the uploaded plan out of step.
    """
    mission = await services.missions.get(session, mission_id)
    if mission.state not in (MissionState.DRAFT, MissionState.READY):
        raise PreflightFailedError(
            f"Mission is {mission.state}; only DRAFT or READY missions can be edited",
            details={"state": str(mission.state)},
        )

    if payload.name is not None:
        mission.name = payload.name
    if payload.description is not None:
        mission.description = payload.description
    if payload.launch_point is not None:
        mission.launch_point = from_shape(
            Point(payload.launch_point.longitude, payload.launch_point.latitude), srid=4326
        )
    if payload.launch_altitude_amsl_m is not None:
        mission.launch_altitude_amsl_m = payload.launch_altitude_amsl_m
    if payload.search_area is not None:
        sectors = await services.search.list_sectors(session, mission_id)
        if sectors:
            raise ConflictError(
                "The search area cannot change while sectors exist; clear the sector "
                "plan first",
                details={"sector_count": len(sectors)},
            )
        mission.search_area = from_shape(
            ShapelyPolygon([(lon, lat) for lat, lon in payload.search_area.as_tuples()]),
            srid=4326,
        )
    if payload.search_altitude_m is not None:
        mission.search_altitude_m = payload.search_altitude_m
    if payload.delivery_altitude_m is not None:
        mission.delivery_altitude_m = payload.delivery_altitude_m
    if payload.max_duration_s is not None:
        mission.max_duration_s = payload.max_duration_s

    await session.flush()
    logger.info("mission_updated", mission_id=str(mission_id),
                operator=principal.username)
    return MissionResponse.model_validate(mission)


@router.get("/{mission_id}/state", response_model=MissionStatusResponse)
async def mission_state(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> MissionStatusResponse:
    mission = await services.missions.get(session, mission_id)
    return MissionStatusResponse.model_validate(
        await services.missions.status(session, mission)
    )


@router.get("/{mission_id}/budget")
async def mission_budget_view(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> dict:
    """Stage 2: the time and battery budget, each figure with its basis
    (MEASURED / CALCULATED / CONFIGURED / UNKNOWN). Read-only."""
    mission = await services.missions.get(session, mission_id)
    members = await services.missions.mission_drone_ids(session, mission_id)
    area = services.missions.launch_area
    return await mission_budget(
        session, mission.id, fleet=services.fleet, members=members,
        energy_model=services.energy_model, settings=services.settings,
        launch_history=[e for e in (area.history if area else ())
                        if e.get("mission_id") in (None, str(mission.id))],
        kits=await kit_evidence(session, mission.id))


@router.get("/{mission_id}/launch-area")
async def launch_area_view(
    mission_id: uuid.UUID, _: ViewerPrincipal, services: Services, session: DbSession
) -> dict:
    """Stage 1A: the shared launch area -- its state, holder, queue, what
    keeps it from a launch, landings in progress and its recent history.
    Read-only: nothing here reserves or frees it."""
    mission = await services.missions.get(session, mission_id)
    members = await services.missions.mission_drone_ids(session, mission_id)
    area = services.missions.launch_area
    if area is None:
        raise ConflictError("The launch area is not available in this backend")
    climb = float(mission.search_altitude_m) if mission.search_altitude_m is not None else None
    return await area.view(members, climb, mission_id=str(mission.id))


@router.post("/{mission_id}/drones", response_model=MessageResponse)
async def assign_drones(
    mission_id: uuid.UUID,
    payload: AssignDronesRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MessageResponse:
    mission = await services.missions.get(session, mission_id)
    assignments = await services.missions.assign_drones(
        session, mission, payload.drone_ids
    )
    return MessageResponse(
        message=f"{len(assignments)} aircraft assigned to {mission.name}",
        detail={"drone_ids": payload.drone_ids},
    )


# ---------------------------------------------------------------------------
# preflight and lifecycle
# ---------------------------------------------------------------------------
@router.post("/{mission_id}/preflight", response_model=PreflightResponse)
async def run_preflight(
    mission_id: uuid.UUID,
    _: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> PreflightResponse:
    """Query the real aircraft and report readiness.

    Safe to run at any time -- it sends no commands, it only reads.
    """
    mission = await services.missions.get(session, mission_id)
    report = await services.missions.run_preflight(session, mission)
    return PreflightResponse.model_validate(report.as_dict())


async def _mission_review_status(
    mission_id: uuid.UUID, services: Services, session: DbSession
) -> MissionPlanReviewResponse:
    mission = await services.missions.get(session, mission_id)
    await services.geofence.load_for_mission(session, mission_id)
    drone_ids = await services.missions.mission_drone_ids(session, mission_id)
    report = await services.preflight.run(session, mission, drone_ids)
    warnings, warning_hash = warning_snapshot(report)
    plan_hash = await plan_fingerprint(session, mission)
    preflight_hash = preflight_fingerprint(report)
    approval = await latest_approval(session, mission_id)

    stale_reason: str | None = None
    approved_at = None
    approved = False
    if approval is None:
        stale_reason = "This mission plan has not been approved by an operator."
    else:
        data = approval.data or {}
        approved_at = approval.occurred_at
        if data.get("plan_fingerprint") != plan_hash:
            stale_reason = "The saved mission plan changed after approval."
        elif data.get("warning_fingerprint") != warning_hash:
            stale_reason = "The current preflight warning set differs from the reviewed set."
        elif data.get("preflight_fingerprint") != preflight_hash:
            stale_reason = "Current preflight evidence differs from the approved review."
        elif not report.ready:
            stale_reason = "Current preflight has blocking FAIL or UNKNOWN checks."
        else:
            approved = True

    return MissionPlanReviewResponse(
        mission_id=mission_id,
        plan_fingerprint=plan_hash,
        preflight_fingerprint=preflight_hash,
        preflight_passed=report.ready,
        operator_approved=approved,
        execution_authorized=False,
        approved_at=approved_at,
        stale_reason=stale_reason,
        warnings=warnings,
        checks=report.as_dict()["checks"],
        kits=(approval.data or {}).get("kits") if approval is not None else None,
        kit_aircraft=kit_candidates(services.fleet, drone_ids),
    )


@router.get("/{mission_id}/review", response_model=MissionPlanReviewResponse)
async def mission_review_status(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> MissionPlanReviewResponse:
    """Read the current plan approval, warning acknowledgements and preflight."""
    return await _mission_review_status(mission_id, services, session)


@router.post("/{mission_id}/review", response_model=MissionPlanReviewResponse)
async def approve_mission_plan(
    mission_id: uuid.UUID,
    payload: MissionPlanReviewRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MissionPlanReviewResponse:
    """Record review of one exact saved plan and current warning set.

    This records operator approval only. It never authorizes execution.
    """
    status = await _mission_review_status(mission_id, services, session)
    if not status.preflight_passed:
        raise ConflictError(
            "Mission plan cannot be approved while preflight has FAIL or UNKNOWN checks",
            details={"checks": [c.model_dump(mode="json") for c in status.checks
                                 if c.status in ("FAIL", "UNKNOWN")]},
        )
    current_warning_ids = {warning["id"] for warning in status.warnings}
    acknowledged_ids = set(payload.acknowledged_warning_ids)
    if acknowledged_ids != current_warning_ids:
        raise ConflictError(
            "Acknowledge every current warning exactly as shown before approving this plan",
            details={
                "required_warning_ids": sorted(current_warning_ids),
                "missing_warning_ids": sorted(current_warning_ids - acknowledged_ids),
                "stale_warning_ids": sorted(acknowledged_ids - current_warning_ids),
            },
        )

    # Stage F: the pre-Start kit checklist, validated against this mission's
    # aircraft and recorded with the approval (the only kit evidence).
    kits = validate_kits(services.fleet,
                         await services.missions.mission_drone_ids(session, mission_id),
                         payload.kits_loaded, payload.kit_mass_g)
    await services.events.record(
        event_type="MISSION_PLAN_APPROVED",
        message=f"Mission plan {mission_id} approved by {principal.username}",
        mission_id=mission_id,
        operator_id=principal.operator_id,
        session=session,
        data={
            "plan_fingerprint": status.plan_fingerprint,
            "preflight_fingerprint": status.preflight_fingerprint,
            "warning_fingerprint": warning_fingerprint(status.warnings),
            "acknowledged_warnings": status.warnings,
            "kits": kits,
            "execution_authorized": False,
        },
    )
    return await _mission_review_status(mission_id, services, session)


@router.post("/{mission_id}/start", response_model=MissionStartResponse)
async def start_mission(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
) -> MissionStartResponse:
    """Validate the approval chain before any execution dispatch.

    There is no execution-authorization issuer in this release, so this route
    always fails closed before calling the mission manager.
    """
    mission = await services.missions.get(session, mission_id)
    review = await _mission_review_status(mission_id, services, session)
    approval = await latest_approval(session, mission_id)
    # There is intentionally no execution-authorization issuer or request
    # field. This validates the review chain, then fails closed before the
    # mission manager can upload a fence/plan or issue any aircraft command.
    validate_execution_gate(
        mission_id=mission_id,
        plan_fingerprint=review.plan_fingerprint,
        preflight_fingerprint=review.preflight_fingerprint,
        preflight_passed=review.preflight_passed,
        checks=review.checks,
        warnings=review.warnings,
        approval_event=approval,
        authorization=None,
    )
    workflow, report = await services.missions.start(
        session, mission, principal, request_id=request_id
    )
    return MissionStartResponse(
        workflow=WorkflowResponse.model_validate(workflow.as_dict()),
        preflight=PreflightResponse.model_validate(report.as_dict()),
    )


@router.post("/{mission_id}/pause", response_model=WorkflowResponse)
async def pause_mission(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
) -> WorkflowResponse:
    mission = await services.missions.get(session, mission_id)
    result = await services.missions.pause(
        session, mission, principal, request_id=request_id
    )
    return WorkflowResponse.model_validate(result.as_dict())


@router.post("/{mission_id}/resume", response_model=WorkflowResponse)
async def resume_mission(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
) -> WorkflowResponse:
    mission = await services.missions.get(session, mission_id)
    result = await services.missions.resume(
        session, mission, principal, request_id=request_id
    )
    return WorkflowResponse.model_validate(result.as_dict())


@router.post("/{mission_id}/abort", response_model=WorkflowResponse)
async def abort_mission(
    mission_id: uuid.UUID,
    payload: AbortRequest,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
    source_ip: ClientIp,
) -> WorkflowResponse:
    """Emergency abort.

    Airborne aircraft are sent home; aircraft on the ground are disarmed. The
    response lists what each aircraft actually did. If any aircraft did not
    comply the mission ends in PARTIAL_ABORT_FAILURE, not ABORTED.
    """
    mission = await services.missions.get(session, mission_id)
    result = await services.missions.abort(
        session, mission, principal, payload.reason, request_id=request_id
    )
    return WorkflowResponse.model_validate(result.as_dict())


@router.post("/{mission_id}/rtl-all", response_model=WorkflowResponse)
async def rtl_all(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
    request_id: RequestId,
) -> WorkflowResponse:
    """Send every mission aircraft home, and report which ones confirmed."""
    mission = await services.missions.get(session, mission_id)
    result = await services.missions.rtl_all(
        session, mission, principal, request_id=request_id
    )
    return WorkflowResponse.model_validate(result.as_dict())


@router.post("/{mission_id}/complete", response_model=MissionResponse)
async def complete_mission(
    mission_id: uuid.UUID,
    principal: OperatorPrincipal,
    services: Services,
    session: DbSession,
) -> MissionResponse:
    """Close out a mission. Refused while any aircraft is still airborne."""
    mission = await services.missions.get(session, mission_id)
    mission = await services.missions.complete(session, mission, principal)
    return MissionResponse.model_validate(mission)


@router.get("/{mission_id}/timeline")
async def mission_timeline(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """The mission narrative, newest first, every entry timestamped."""
    events = await services.events.timeline(
        session, mission_id=mission_id, limit=limit, offset=offset
    )
    return {
        "mission_id": str(mission_id),
        "count": len(events),
        "events": [
            {
                "occurred_at": e.occurred_at.isoformat(),
                "event_type": e.event_type,
                "severity": str(e.severity),
                "message": e.message,
                "drone_uuid": str(e.drone_uuid) if e.drone_uuid else None,
                "data": e.data,
            }
            for e in events
        ],
    }

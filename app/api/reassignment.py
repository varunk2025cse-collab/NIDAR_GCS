"""Scout availability and sector reassignment (operator review and approval)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.api.deps import OperatorPrincipal, Services, ViewerPrincipal

router = APIRouter(prefix="/reassignment", tags=["reassignment"])


class ReasonRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=255)


@router.get("/scouts")
async def scout_availability(services: Services, _: ViewerPrincipal) -> list[dict[str, Any]]:
    """Each scout's availability state, reason, evidence and recent transitions."""
    return services.reassignment.availability()


@router.get("/proposals")
async def proposals(services: Services, _: ViewerPrincipal,
                    mission_id: str | None = Query(default=None)) -> list[dict[str, Any]]:
    """Reassignment proposals with their checks, remaining work and audit trail."""
    return services.reassignment.list_proposals(mission_id)


@router.post("/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, services: Services,
                  principal: OperatorPrincipal) -> dict[str, Any]:
    """Approve a PROPOSED reassignment. Feasibility is re-checked first.

    The mission change is sent only through the command service, whose link
    gates refuse it on every real (telemetry-only) aircraft.
    """
    return (await services.reassignment.approve(proposal_id, principal)).as_dict()


@router.post("/proposals/{proposal_id}/reject")
async def reject(proposal_id: str, body: ReasonRequest, services: Services,
                 principal: OperatorPrincipal) -> dict[str, Any]:
    return (await services.reassignment.reject(proposal_id, principal, body.reason)).as_dict()


@router.post("/proposals/{proposal_id}/reevaluate")
async def reevaluate(proposal_id: str, services: Services,
                     _: OperatorPrincipal) -> dict[str, Any]:
    return (await services.reassignment.reevaluate(proposal_id)).as_dict()


@router.post("/scouts/{drone_id}/unavailable")
async def mark_unavailable(drone_id: str, body: ReasonRequest, services: Services,
                           principal: OperatorPrincipal) -> dict[str, str]:
    services.reassignment.mark_unavailable(drone_id, f"{body.reason} ({principal.username})")
    return {"drone_id": drone_id.upper(), "status": "marked; confirmed on the next evaluation"}


@router.post("/scouts/{drone_id}/accept-recovery")
async def accept_recovery(drone_id: str, services: Services,
                          principal: OperatorPrincipal) -> dict[str, Any]:
    """Return a RECOVERED scout to service. Its old sector is NOT restored."""
    return services.reassignment.accept_recovery(drone_id, principal.username)

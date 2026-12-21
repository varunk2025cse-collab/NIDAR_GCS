"""One-action automatic mission planning, built on the existing planner.

Chains the services that already exist -- equal-area partition, lawnmower
route generation, workload-balanced scout assignment -- and records each
decision with its reason in the decision log. It adds no geometry of its own.

The result keeps four questions apart, because answering one never answers
another:

* geometry  -- is the imported boundary a usable polygon?
* planning  -- were sectors, routes and allocations produced?
* readiness -- not evaluated here; it needs live aircraft evidence (preflight).
* execution -- never granted here; the execution-authorisation gate decides,
  and in this build it refuses every aircraft action.

A partial plan (sectors and routes, but no allocation because no scout has a
live link) is kept and reported as PARTIAL with the reason, not as success.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DroneRole
from app.core.exceptions import ConflictError, DroneNotReadyError, ValidationError
from app.core.geo import polygon_problem
from app.core.planning_geometry import polygon_area_m2
from app.core.security import TokenPrincipal
from app.models.mission import Mission
from app.services.decision_log import Decision, DecisionKind, Outcome, record_decision
from app.services.mission_mode import require_setup_mode


@dataclass(slots=True)
class PlanIssue:
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(slots=True)
class AutoPlanResult:
    mission_id: uuid.UUID
    geometry_status: str = "UNKNOWN"
    area_m2: float | None = None
    planning_status: str = "FAILED"
    scouts: list[str] = field(default_factory=list)
    sectors: list[dict[str, Any]] = field(default_factory=list)
    allocation_basis: str | None = None
    total_route_length_m: float | None = None
    longest_sector_duration_s: float | None = None
    issues: list[PlanIssue] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mission_id": str(self.mission_id),
            "geometry": {"status": self.geometry_status, "area_m2": self.area_m2},
            "planning": {
                "status": self.planning_status,
                "scouts": self.scouts,
                "sectors": self.sectors,
                "allocation_basis": self.allocation_basis,
                "total_route_length_m": self.total_route_length_m,
                "estimated_search_duration_s": self.longest_sector_duration_s,
                "issues": [i.as_dict() for i in self.issues],
            },
            "readiness": {
                "status": "NOT_EVALUATED",
                "detail": "Aircraft readiness needs live evidence; run preflight.",
            },
            "execution_authorization": {
                "status": "NOT_GRANTED",
                "detail": "A plan never authorises aircraft execution.",
            },
        }


async def auto_plan(
    session: AsyncSession,
    mission: Mission,
    *,
    services: Any,
    line_spacing_m: float,
    speed_mps: float | None,
    altitude_m: float | None,
    principal: TokenPrincipal | None,
) -> AutoPlanResult:
    require_setup_mode(mission.state, "Automatic planning")
    result = AutoPlanResult(mission_id=mission.id)

    # --- geometry --------------------------------------------------------
    if mission.search_area is None:
        result.geometry_status = "MISSING"
        result.issues.append(PlanIssue("NO_BOUNDARY", "Import or draw the search boundary first."))
        return result
    ring = [(lat, lon) for lon, lat in to_shape(mission.search_area).exterior.coords]
    problem = polygon_problem(ring)
    if problem:
        result.geometry_status = "INVALID"
        result.issues.append(PlanIssue("INVALID_BOUNDARY", problem))
        return result
    result.geometry_status = "VALID"
    result.area_m2 = round(polygon_area_m2(ring), 1)

    if await services.search.list_sectors(session, mission.id):
        raise ConflictError(
            "This mission already has a sector plan; clear it before generating a new one",
            code="PLAN_EXISTS",
        )
    altitude = altitude_m or mission.search_altitude_m
    if not altitude or altitude <= 0:
        result.issues.append(PlanIssue(
            "NO_SEARCH_ALTITUDE", "Set the mission search altitude before planning routes.",
        ))
        return result

    # --- which aircraft search ------------------------------------------
    fleet = services.fleet
    drone_ids = await services.missions.mission_drone_ids(session, mission.id)
    scouts = sorted(
        d for d in drone_ids
        if (cfg := fleet.drone_config(d)) is not None and cfg.role == DroneRole.SCOUT
    )
    result.scouts = scouts
    if not scouts:
        result.issues.append(PlanIssue(
            "NO_SCOUTS", "Assign at least one scout aircraft to the mission before planning.",
        ))
        return result

    # --- sectors ---------------------------------------------------------
    try:
        sectors = await services.search.auto_partition(session, mission, len(scouts))
    except (ValidationError, ConflictError) as exc:
        result.issues.append(PlanIssue("PARTITION_FAILED", exc.message))
        return result
    await record_decision(services.events, session, mission.id, Decision(
        kind=DecisionKind.SECTORS_PARTITIONED,
        outcome=Outcome.APPLIED,
        reason=(
            f"{len(sectors)} approximately equal-area sector(s) for {len(scouts)} scout(s), "
            "so each scout has a similar area to search"
        ),
        evidence={
            "scouts": scouts,
            "area_m2": result.area_m2,
            "sector_areas_m2": {s.sector_code: round(s.area_m2 or 0.0, 1) for s in sectors},
        },
    ))

    # --- routes ----------------------------------------------------------
    total = 0.0
    durations: list[float] = []
    for sector in sectors:
        try:
            await services.search.generate_waypoints(
                session, sector, line_spacing_m=line_spacing_m,
                altitude_m=altitude, speed_mps=speed_mps,
            )
        except (ValidationError, ConflictError) as exc:
            result.issues.append(PlanIssue(
                "ROUTE_FAILED", f"{sector.sector_code}: {exc.message}",
            ))
            # A failed step belongs in the decision record as much as a
            # successful one, and so does the step it stops.
            await record_decision(services.events, session, mission.id, Decision(
                kind=DecisionKind.ROUTE_GENERATED,
                outcome=Outcome.FAILED,
                sector_code=sector.sector_code,
                reason=exc.message,
                evidence={
                    "line_spacing_m": line_spacing_m,
                    "altitude_m": altitude,
                    "error_code": getattr(exc, "code", None),
                },
            ))
            await record_decision(services.events, session, mission.id, Decision(
                kind=DecisionKind.ALLOCATION_BLOCKED,
                outcome=Outcome.BLOCKED,
                reason=(
                    f"scouts not allocated: planning stopped because {sector.sector_code} "
                    "has no valid route"
                ),
                evidence={"scouts": scouts, "unrouted_sector": sector.sector_code},
            ))
            return result
        metrics = (sector.attributes or {}).get("route_metrics", {})
        length = metrics.get("route_length_m")
        duration = metrics.get("estimated_duration_s")
        if length is not None:
            total += float(length)
        if duration is not None:
            durations.append(float(duration))
        result.sectors.append({
            "sector_code": sector.sector_code,
            "area_m2": round(sector.area_m2 or 0.0, 1),
            "route_length_m": length,
            "estimated_duration_s": duration,
            "drone_id": None,
        })
        await record_decision(services.events, session, mission.id, Decision(
            kind=DecisionKind.ROUTE_GENERATED,
            outcome=Outcome.APPLIED,
            sector_code=sector.sector_code,
            reason=(
                f"lawnmower route with {line_spacing_m:g} m line spacing at {altitude:g} m"
                + (f", {length:.0f} m long" if length is not None else "")
            ),
            evidence={
                "line_spacing_m": line_spacing_m,
                "altitude_m": altitude,
                "speed_mps": speed_mps,
                "route_metrics": metrics,
            },
        ))
    result.total_route_length_m = round(total, 1)
    # Scouts search in parallel, so the search takes as long as its longest
    # sector. Only known when every sector has a duration (needs a speed).
    if speed_mps and len(durations) == len(sectors):
        result.longest_sector_duration_s = max(durations) if durations else None
    else:
        result.issues.append(PlanIssue(
            "DURATION_UNKNOWN",
            "No cruise speed given, so search duration is not estimated (route length only).",
        ))

    # --- allocation ------------------------------------------------------
    try:
        assignments, basis = await services.search.auto_assign(session, mission, principal)
    except DroneNotReadyError as exc:
        result.planning_status = "PARTIAL"
        result.issues.append(PlanIssue("ALLOCATION_BLOCKED", exc.message))
        await record_decision(services.events, session, mission.id, Decision(
            kind=DecisionKind.ALLOCATION_BLOCKED,
            outcome=Outcome.BLOCKED,
            reason=exc.message,
            evidence={"scouts": scouts},
        ))
        return result

    result.allocation_basis = basis
    by_code = {s["sector_code"]: s for s in result.sectors}
    for code, drone_id in assignments:
        if code in by_code:
            by_code[code]["drone_id"] = drone_id
        await record_decision(services.events, session, mission.id, Decision(
            kind=DecisionKind.SECTOR_ASSIGNED,
            outcome=Outcome.APPLIED,
            drone_id=drone_id,
            sector_code=code,
            reason=f"balances search workload across scouts (basis: {basis})",
            evidence={"workload_basis": basis},
        ))
    unassigned = [s["sector_code"] for s in result.sectors if not s["drone_id"]]
    if unassigned:
        result.planning_status = "PARTIAL"
        result.issues.append(PlanIssue(
            "SECTORS_UNASSIGNED", f"No scout available for {', '.join(unassigned)}.",
        ))
        await record_decision(services.events, session, mission.id, Decision(
            kind=DecisionKind.ALLOCATION_BLOCKED,
            outcome=Outcome.BLOCKED,
            reason=f"no scout available for {', '.join(unassigned)}",
            evidence={"scouts": scouts, "unassigned_sectors": unassigned, "basis": basis},
        ))
    else:
        result.planning_status = "PLANNED"
    return result

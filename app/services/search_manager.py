"""SearchSectorManager -- dividing the real search area and tracking coverage.

A sector is a geographic polygon with an owning aircraft and a coverage
percentage. The percentage is not a guess: it comes from the mission-item
progress ArduPilot reports for the plan that was uploaded to that aircraft, so
"Sector 3B 60% searched" means the aircraft has actually flown 60% of the
uploaded items.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from geoalchemy2.shape import from_shape, to_shape
from shapely.geometry import LineString, Point, box
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DroneRole, Settings
from app.core.enums import SECTOR_TRANSITIONS, CommandType, GeofenceType, SectorState
from app.core.exceptions import (
    ConflictError,
    DroneNotReadyError,
    InvalidStateTransitionError,
    NotFoundError,
    ValidationError,
)
from app.core.geo import (
    Polygon,
    polygon_area_m2,
    polygon_centroid,
)
from app.core.logging import get_logger
from app.core.planning_geometry import metric_projection_for, path_covered_by
from app.core.security import TokenPrincipal
from app.drone.types import MissionItemSpec
from app.models.drone import Drone
from app.models.mission import Mission, MissionDroneAssignment
from app.models.search_sector import SearchAssignment, SearchSector, Waypoint
from app.realtime.event_bus import EventBus, EventType
from app.services.command_service import CommandService
from app.services.event_service import TIMELINE_HANDLED, EventService
from app.services.fleet_manager import FleetManager
from app.services.geofence_service import GeofenceService

logger = get_logger(__name__)
MAX_GENERATED_WAYPOINTS = 20_000


def _line_parts(geometry: Any) -> list[LineString]:
    if geometry.is_empty:
        return []
    if geometry.geom_type == "LineString":
        return [geometry] if geometry.length > 0 else []
    if hasattr(geometry, "geoms"):
        return [part for child in geometry.geoms for part in _line_parts(child)]
    return []


# Waypoints are laid on the sector shrunk inward by this much, so that a leg
# running along a sector edge sits strictly inside it. Without the inset, the
# end points come from intersecting scanlines with the sector's own edges and
# lie exactly on the boundary; a leg along a slightly tilted edge (any
# lat/lon rectangle once projected) then misses containment by ~1e-11 m of
# floating-point error and a valid rectangle is refused. The finished route is
# still checked against the ORIGINAL sector, so the containment check is as
# strict as before.
ROUTE_EDGE_INSET_M = 0.01


def sweep_points(
    metric_shape: Any, line_spacing_m: float
) -> tuple[list[tuple[float, float]], list[int]]:
    """Boustrophedon end points over a projected sector, in sweep order,
    with the scan-row index of each point.

    Rows start at the sector's lowest y and step by ``line_spacing_m``. A row
    that falls in the inset margin (the sector's own top or bottom edge) is
    moved the inset distance inward rather than dropped, so the strip along
    that edge is still flown. Raises ``ValidationError`` if the waypoint
    budget would be exceeded.
    """
    min_x, min_y, max_x, max_y = metric_shape.bounds
    row_count = int(math.floor((max_y - min_y) / line_spacing_m)) + 1
    if row_count * 2 > MAX_GENERATED_WAYPOINTS:
        raise ValidationError(
            "Line spacing would create too many waypoints",
            details={
                "estimated_minimum_waypoints": row_count * 2,
                "maximum_waypoints": MAX_GENERATED_WAYPOINTS,
            },
        )
    inset = metric_shape.buffer(-ROUTE_EDGE_INSET_M, join_style="mitre")
    points: list[tuple[float, float]] = []
    rows: list[int] = []
    if inset.is_empty:
        return points, rows
    _, inset_min_y, _, inset_max_y = inset.bounds
    for line_index in range(row_count):
        y = min(max(min_y + line_index * line_spacing_m, inset_min_y), inset_max_y)
        scanline = LineString([(min_x - 1, y), (max_x + 1, y)])
        parts = _line_parts(inset.intersection(scanline))
        parts.sort(key=lambda part: part.bounds[0])
        if line_index % 2:
            parts.reverse()
        for part in parts:
            # A row lying along an edge comes back in that edge's direction;
            # order every segment west to east before alternating.
            coords = sorted((float(x), float(y)) for x, y in part.coords)
            if line_index % 2:
                coords.reverse()
            points.extend([coords[0], coords[-1]])
            rows.extend([line_index, line_index])
            if len(points) > MAX_GENERATED_WAYPOINTS:
                raise ValidationError(
                    "Line spacing would create too many waypoints",
                    details={"maximum_waypoints": MAX_GENERATED_WAYPOINTS},
                )
    return points, rows


def equal_area_bands(metric_area: Any, band_count: int) -> tuple[list[list[Any]], float]:
    """Divide a projected polygon into near-equal-area bands on its best axis.

    Returns connected polygon components per band and the maximum component
    area deviation from the target. Every component is retained.
    """
    if band_count < 1:
        raise ValueError("band_count must be positive")
    if metric_area.is_empty or metric_area.area <= 0 or not metric_area.is_valid:
        raise ValueError("metric search area must be a valid polygon with area")

    min_x, min_y, max_x, max_y = metric_area.bounds
    total_area = float(metric_area.area)

    def candidate(axis: str) -> tuple[list[list[Any]], int, float]:
        low, high = (min_x, max_x) if axis == "x" else (min_y, max_y)
        cuts = [low]
        for division in range(1, band_count):
            target = total_area * division / band_count
            left, right = low, high
            for _ in range(48):
                middle = (left + right) / 2
                clip = (
                    box(min_x, min_y, middle, max_y)
                    if axis == "x"
                    else box(min_x, min_y, max_x, middle)
                )
                if metric_area.intersection(clip).area < target:
                    left = middle
                else:
                    right = middle
            cuts.append((left + right) / 2)
        cuts.append(high)

        groups: list[list[Any]] = []
        deviation = 0.0
        for start, end in zip(cuts, cuts[1:]):
            clip = (
                box(start, min_y, end, max_y)
                if axis == "x"
                else box(min_x, start, max_x, end)
            )
            result = metric_area.intersection(clip)
            components = (
                [g for g in result.geoms if g.geom_type == "Polygon"]
                if result.geom_type in ("MultiPolygon", "GeometryCollection")
                else [result]
            )
            components = [g for g in components if g.geom_type == "Polygon" and g.area > 0]
            components.sort(key=lambda g: (g.centroid.x, g.centroid.y))
            groups.append(components)
            deviation = max(
                deviation,
                abs(sum(g.area for g in components) - total_area / band_count),
            )
        fragmentation = sum(max(0, len(group) - 1) for group in groups)
        return groups, fragmentation, deviation

    x_groups, x_fragmentation, x_deviation = candidate("x")
    y_groups, y_fragmentation, y_deviation = candidate("y")
    if (x_fragmentation, x_deviation) <= (y_fragmentation, y_deviation):
        groups = x_groups
    else:
        groups = y_groups

    pieces = [piece for group in groups for piece in group]
    from shapely.ops import unary_union

    union = unary_union(pieces)
    tolerance = max(total_area * 1e-8, 1e-4)
    uncovered_area = metric_area.symmetric_difference(union).area
    overlap_area = sum(piece.area for piece in pieces) - union.area
    if uncovered_area > tolerance or overlap_area > tolerance:
        raise ValueError(
            f"partition does not preserve area (uncovered={uncovered_area}, "
            f"overlap={overlap_area}, tolerance={tolerance})"
        )
    if len(groups) != band_count or any(not group for group in groups):
        raise ValueError("partition produced an empty band")
    deviation = x_deviation if groups is x_groups else y_deviation
    return groups, float(deviation)


class ProgressStatus(StrEnum):
    """How much the coverage figure for a sector can be trusted."""

    #: No aircraft has flown it yet. Coverage is not zero, it is unmeasured.
    NOT_STARTED = "NOT_STARTED"
    #: Assigned or in progress, but ArduPilot has not reported mission progress.
    #: Usually a link or telemetry problem, and worth showing as such.
    UNKNOWN = "UNKNOWN"
    #: Real mission-item progress was received from the aircraft.
    MEASURED = "MEASURED"


def progress_status(sector: SearchSector) -> ProgressStatus:
    """Classify a sector coverage figure.

    The distinction that matters: a sector nobody has flown and a sector
    genuinely 0% searched look identical in the ``progress`` column, and only
    one of them means the ground has been looked at.
    """
    if sector.progress_observed_at is not None:
        return ProgressStatus.MEASURED
    if sector.state in (SectorState.UNASSIGNED, SectorState.ASSIGNED):
        return ProgressStatus.NOT_STARTED
    if sector.state is SectorState.COMPLETED:
        # Completed without ever reporting progress: the record says done but
        # nothing measured it. Say so rather than claiming 100%.
        return ProgressStatus.UNKNOWN
    return ProgressStatus.UNKNOWN


def reported_progress(sector: SearchSector) -> float | None:
    """Coverage fraction, or None when it was never measured."""
    return (
        sector.progress
        if progress_status(sector) is ProgressStatus.MEASURED
        else None
    )


@dataclass(slots=True)
class SectorPlan:
    sector_code: str
    polygon: Polygon
    priority: int = 0


class SearchSectorManager:
    def __init__(
        self,
        fleet: FleetManager,
        commands: CommandService,
        geofence: GeofenceService,
        events: EventService,
        bus: EventBus,
        settings: Settings,
    ) -> None:
        self._fleet = fleet
        self._commands = commands
        self._geofence = geofence
        self._events = events
        self._bus = bus
        self._settings = settings
        self._progress_task: asyncio.Task[None] | None = None
        self._progress_interval_s = 2.0

    # ------------------------------------------------------------------
    # background progress monitoring
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Follow every IN_PROGRESS sector from live ArduPilot mission progress.

        Without this, coverage only moves when an operator presses "sync".
        """
        if self._progress_task is None:
            self._progress_task = asyncio.create_task(
                self._progress_loop(), name="search-progress-monitor"
            )

    async def stop(self) -> None:
        task, self._progress_task = self._progress_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _progress_loop(self) -> None:
        from app.database.session import session_scope_optional

        while True:
            await asyncio.sleep(self._progress_interval_s)
            try:
                async with session_scope_optional() as session:
                    if session is None:
                        continue
                    await self.sync_all_progress(session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.error("search_progress_monitor_failed", error=str(exc))

    async def restore_assignments(self, session: AsyncSession) -> int:
        """After a restart, tell the fleet which sector each scout is flying."""
        result = await session.execute(
            select(SearchSector).where(
                SearchSector.state.in_([SectorState.ASSIGNED, SectorState.IN_PROGRESS]),
                SearchSector.assigned_drone_uuid.isnot(None),
            )
        )
        restored = 0
        for sector in result.scalars().all():
            drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            if drone_id is None or not self._fleet.connection_manager.has(drone_id):
                continue
            if sector.state is SectorState.IN_PROGRESS or self._fleet.state(
                drone_id
            ).sector_id is None:
                self._fleet.assign_sector(drone_id, str(sector.id), sector.sector_code)
                restored += 1
        return restored

    async def sync_all_progress(self, session: AsyncSession) -> int:
        result = await session.execute(
            select(SearchSector.mission_id)
            .where(SearchSector.state == SectorState.IN_PROGRESS)
            .distinct()
        )
        updated = 0
        for (mission_id,) in result.all():
            updated += await self.sync_progress(session, mission_id)
        return updated

    # ------------------------------------------------------------------
    # creation
    # ------------------------------------------------------------------
    async def create_sector(
        self,
        session: AsyncSession,
        mission: Mission,
        *,
        sector_code: str,
        polygon: Polygon,
        priority: int = 0,
        search_altitude_m: float | None = None,
    ) -> SearchSector:
        if len(polygon) < 3:
            raise ValidationError(
                "A sector polygon needs at least three vertices",
                details={"vertex_count": len(polygon)},
            )
        sector_shape = ShapelyPolygon([(lon, lat) for lat, lon in polygon])
        if not sector_shape.is_valid or sector_shape.area <= 0:
            raise ValidationError(
                "Sector boundary is not a valid polygon",
                details={"sector_code": sector_code},
            )
        if mission.search_area is None:
            raise ValidationError("Mission has no search area for sector containment")
        search_shape = to_shape(mission.search_area)
        projection = metric_projection_for(search_shape)
        metric_sector = projection.project(sector_shape)
        if not projection.project(search_shape).covers(metric_sector):
            raise ValidationError(
                f"Sector {sector_code} extends outside the mission search area",
                details={"sector_code": sector_code},
            )

        # Refuse a sector that would send an aircraft outside an inclusion
        # fence or through an exclusion fence. Vertex checks alone miss
        # concave fences that cut across a sector edge or interior.
        for lat, lon in polygon:
            self._geofence.require_inside(
                mission.id, lat, lon, what=f"sector {sector_code} vertex"
            )
        for fence in self._geofence.fences_for(mission.id):
            fence_shape = ShapelyPolygon(
                [(lon, lat) for lat, lon in fence.polygon]
            )
            metric_fence = projection.project(fence_shape)
            if (
                fence.fence_type is GeofenceType.INCLUSION
                and not metric_fence.covers(metric_sector)
            ):
                raise ValidationError(
                    f"Sector {sector_code} is not fully contained by "
                    f"inclusion fence {fence.name}",
                    details={"sector_code": sector_code, "fence": fence.name},
                )
            if (
                fence.fence_type is GeofenceType.EXCLUSION
                and metric_fence.intersects(metric_sector)
            ):
                raise ValidationError(
                    f"Sector {sector_code} intersects exclusion fence {fence.name}",
                    details={"sector_code": sector_code, "fence": fence.name},
                )

        existing = await session.execute(
            select(SearchSector).where(SearchSector.mission_id == mission.id)
        )
        existing_sectors = list(existing.scalars().all())
        if any(s.sector_code == sector_code for s in existing_sectors):
            raise ConflictError(
                f"Sector {sector_code} already exists for this mission",
                details={"sector_code": sector_code},
            )
        overlaps = [
            s.sector_code
            for s in existing_sectors
            if metric_sector.intersection(
                projection.project(to_shape(s.boundary))
            ).area > 0
        ]
        if overlaps:
            raise ValidationError(
                f"Sector {sector_code} overlaps existing sector(s): {', '.join(overlaps)}",
                details={"sector_code": sector_code, "overlapping_sectors": overlaps},
            )

        sector = SearchSector(
            mission_id=mission.id,
            sector_code=sector_code,
            boundary=from_shape(sector_shape, srid=4326),
            area_m2=round(polygon_area_m2(polygon), 1),
            priority=priority,
            state=SectorState.UNASSIGNED,
            search_altitude_m=search_altitude_m or mission.search_altitude_m,
        )
        session.add(sector)
        await session.flush()
        await self._emit_update(session, sector, "Sector created")
        return sector

    async def auto_partition(
        self,
        session: AsyncSession,
        mission: Mission,
        sector_count: int,
        *,
        prefix: str = "S",
    ) -> list[SearchSector]:
        """Create approximately equal-area metric bands.

        Both principal axes are evaluated and the less fragmented split is
        chosen. Disconnected components are retained as separate polygon
        sectors, so the database's single-POLYGON geometry never loses area.
        This balances geometric area only; route workload is reported later.
        """
        if mission.search_area is None:
            raise ValidationError("Mission has no search area to partition")
        if sector_count < 1:
            raise ValidationError("sector_count must be at least 1")
        existing = await self.list_sectors(session, mission.id)
        if existing:
            raise ConflictError(
                f"Mission already has {len(existing)} sector(s); clear the sector plan "
                "before partitioning again",
                details={"sector_count": len(existing)},
            )

        shape = to_shape(mission.search_area)
        if not shape.is_valid or shape.is_empty:
            raise ValidationError("Mission search area is not a valid polygon")
        projection = metric_projection_for(shape)
        metric_area = projection.project(shape)
        if metric_area.area <= 0:
            raise ValidationError("Mission search area has no measurable area")

        try:
            bands, area_deviation_m2 = equal_area_bands(metric_area, sector_count)
        except ValueError as exc:
            raise ValidationError(
                str(exc), details={"requested_bands": sector_count}
            ) from exc
        pieces = [piece for band in bands for piece in band]

        sectors: list[SearchSector] = []
        for band_index, band in enumerate(bands, start=1):
            for component_index, piece in enumerate(band, start=1):
                sector_code = (
                    f"{prefix}{band_index}"
                    if len(band) == 1
                    else f"{prefix}{band_index}.{component_index}"
                )
                geographic_piece = projection.unproject(piece)
                sector = SearchSector(
                    mission_id=mission.id,
                    sector_code=sector_code,
                    boundary=from_shape(geographic_piece, srid=4326),
                    area_m2=round(float(piece.area), 1),
                    priority=0,
                    state=SectorState.UNASSIGNED,
                    search_altitude_m=mission.search_altitude_m,
                )
                session.add(sector)
                sectors.append(sector)

        await session.flush()
        logger.info(
            "sectors_auto_partitioned",
            mission_id=str(mission.id),
            requested=sector_count,
            created=len(sectors),
            area_deviation_m2=round(area_deviation_m2, 3),
        )
        for sector in sectors:
            await self._emit_update(session, sector, "Sector created by auto-partition")
        return sectors

    # ------------------------------------------------------------------
    # waypoint generation
    # ------------------------------------------------------------------
    async def generate_waypoints(
        self,
        session: AsyncSession,
        sector: SearchSector,
        *,
        line_spacing_m: float,
        altitude_m: float | None = None,
        speed_mps: float | None = None,
    ) -> list[Waypoint]:
        """Lay a boustrophedon (lawnmower) path over the sector.

        ``line_spacing_m`` should come from the camera footprint at the search
        altitude, not from a guess -- it is what determines whether the ground
        is actually covered.
        """
        if line_spacing_m <= 0:
            raise ValidationError("line_spacing_m must be positive")

        altitude = altitude_m or sector.search_altitude_m
        if not altitude or altitude <= 0:
            raise ValidationError("No search altitude is configured for this sector")

        geographic_shape = to_shape(sector.boundary)
        try:
            projection = metric_projection_for(geographic_shape)
        except ValueError as exc:
            raise ValidationError(str(exc), details={"sector_code": sector.sector_code}) from exc
        metric_shape = projection.project(geographic_shape)
        if not metric_shape.is_valid or metric_shape.is_empty or metric_shape.area <= 0:
            raise ValidationError(
                "Sector geometry is invalid in the selected metric projection",
                details={"sector_code": sector.sector_code},
            )
        metric_points, line_for_point = sweep_points(metric_shape, line_spacing_m)

        if not metric_points:
            raise ValidationError(
                "Sector produced no waypoints; the line spacing is larger than the sector",
                details={
                    "sector_code": sector.sector_code,
                    "line_spacing_m": line_spacing_m,
                    "area_m2": sector.area_m2,
                },
            )

        # The generated items become executable flight paths. Check the full
        # straight-line legs, not only the sampled endpoints, before replacing
        # any previously saved route. This deliberately rejects concave cases
        # whose current sweep ordering would connect across a notch.
        if not path_covered_by(metric_shape, metric_points):
            raise ValidationError(
                "Generated route leaves its sector between waypoints. Split this "
                "irregular sector into simpler sectors before generating a path.",
                details={"sector_code": sector.sector_code},
            )

        route_length_m = sum(
            math.dist(start, end)
            for start, end in zip(metric_points, metric_points[1:], strict=False)
        )
        sector.attributes = {
            **(sector.attributes or {}),
            "route_metrics": {
                "route_length_m": round(route_length_m, 2),
                "estimated_duration_s": (
                    round(route_length_m / speed_mps, 1) if speed_mps else None
                ),
                "workload_basis": "ESTIMATED_DURATION" if speed_mps else "ROUTE_LENGTH_ONLY",
            },
        }

        waypoints: list[Waypoint] = []
        for sequence, ((x, y), line_index) in enumerate(
            zip(metric_points, line_for_point, strict=True)
        ):
            lon, lat = projection.inverse.transform(x, y)
            waypoints.append(
                Waypoint(
                    sector_id=sector.id,
                    sequence=sequence,
                    position=from_shape(Point(lon, lat), srid=4326),
                    relative_altitude_m=float(altitude),
                    speed_mps=speed_mps,
                    acceptance_radius_m=max(2.0, line_spacing_m / 4),
                    action="WAYPOINT",
                    parameters={"line": line_index},
                )
            )

        await session.execute(
            Waypoint.__table__.delete().where(Waypoint.sector_id == sector.id)
        )

        session.add_all(waypoints)
        await session.flush()
        logger.info(
            "sector_waypoints_generated",
            sector_code=sector.sector_code,
            count=len(waypoints),
            spacing_m=line_spacing_m,
            altitude_m=altitude,
        )
        return waypoints

    # ------------------------------------------------------------------
    # assignment
    # ------------------------------------------------------------------
    async def assign(
        self,
        session: AsyncSession,
        sector: SearchSector,
        drone_id: str,
        principal: TokenPrincipal | None = None,
        *,
        capability_verified_by: str | None = None,
    ) -> SearchSector:
        """Give a sector to an aircraft.

        ``capability_verified_by`` is set only by the orchestrator after D2
        committed the assignment: D2 is then the authority on search
        capability. Otherwise (planning) the configured SCOUT role is required.
        A different previous owner's history row is closed in the same flush,
        so ownership history never has two open owners.
        """
        state = self._fleet.state(drone_id)
        if capability_verified_by is None and state.role is not DroneRole.SCOUT:
            raise DroneNotReadyError(
                f"{drone_id} is a {state.role} aircraft; search sectors need a SCOUT",
                details={"drone_id": drone_id, "role": str(state.role)},
            )
        if drone_id not in await self.mission_member_ids(session, sector.mission_id):
            raise DroneNotReadyError(
                f"{drone_id} is not assigned to this mission; a sector can only go to one "
                "of the mission's own aircraft",
                details={"drone_id": drone_id, "mission_id": str(sector.mission_id)},
            )

        drone_uuid = self._fleet.require_drone_uuid(drone_id)
        if sector.assigned_drone_uuid == drone_uuid and sector.state is SectorState.ASSIGNED:
            return sector  # already this aircraft's: no second history row
        if sector.assigned_drone_uuid is not None:
            if sector.state is not SectorState.ASSIGNED:
                raise ConflictError(
                    f"Sector {sector.sector_code} is {sector.state}; its owner can only change "
                    "through a verified handover",
                    details={"sector_code": sector.sector_code, "state": str(sector.state)})
            previous = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            await self._close_open_assignments(session, sector, f"reassigned to {drone_id}")
            if previous and self._fleet.connection_manager.has(previous):
                self._fleet.assign_sector(previous, None, None)
        await self._transition(session, sector, SectorState.ASSIGNED)
        sector.assigned_drone_uuid = drone_uuid

        session.add(
            SearchAssignment(
                sector_id=sector.id,
                drone_uuid=drone_uuid,
                assigned_by=principal.operator_id if principal else None,
                assigned_at=datetime.now(UTC),
            )
        )
        self._fleet.assign_sector(drone_id, str(sector.id), sector.sector_code)
        await session.flush()
        await self._emit_update(
            session, sector, f"Sector {sector.sector_code} assigned to {drone_id}",
            drone_id=drone_id,
        )
        return sector

    async def set_attributes(
        self,
        session: AsyncSession,
        sector: SearchSector,
        updates: dict[str, Any],
        *,
        remove: tuple[str, ...] = (),
        reason: str,
    ) -> SearchSector:
        """Merge orchestration metadata into ``sector.attributes`` (Stage D4:
        the recovery record, released owners, combined-plan segment). Never
        touches state, owner or progress; every change is a recorded update."""
        attrs = dict(sector.attributes or {})
        attrs.update(updates)
        for key in remove:
            attrs.pop(key, None)
        sector.attributes = attrs  # reassign: JSONB change tracking
        await session.flush()
        await self._emit_update(session, sector, reason)
        return sector

    async def transfer_ownership(
        self,
        session: AsyncSession,
        sector: SearchSector,
        drone_id: str,
        reason: str,
        *,
        uploaded_item_count: int | None = None,
    ) -> SearchSector:
        """Move an assigned or in-progress sector to another aircraft, keeping
        its coverage state. Only the orchestrator calls this, after D2 committed
        the new owner's task; the old history row is closed atomically."""
        if sector.state not in (SectorState.ASSIGNED, SectorState.IN_PROGRESS,
                                SectorState.COMPLETED):
            raise ConflictError(f"Sector {sector.sector_code} is {sector.state}; nothing to "
                                "transfer", details={"sector_code": sector.sector_code})
        new_uuid = self._fleet.require_drone_uuid(drone_id)
        if sector.assigned_drone_uuid == new_uuid:
            return sector
        previous = (self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
                    if sector.assigned_drone_uuid else None)
        await self._close_open_assignments(session, sector, reason)
        session.add(SearchAssignment(sector_id=sector.id, drone_uuid=new_uuid,
                                     assigned_at=datetime.now(UTC),
                                     uploaded_item_count=uploaded_item_count))
        sector.assigned_drone_uuid = new_uuid
        if previous and self._fleet.connection_manager.has(previous):
            self._fleet.assign_sector(previous, None, None)
        if sector.state is not SectorState.COMPLETED:
            self._fleet.assign_sector(drone_id, str(sector.id), sector.sector_code)
        await session.flush()
        await self._emit_update(session, sector,
                                f"Sector {sector.sector_code} ownership moved to {drone_id}: "
                                f"{reason}", drone_id=drone_id)
        return sector

    async def _close_open_assignments(
        self, session: AsyncSession, sector: SearchSector, reason: str,
    ) -> None:
        rows = await session.execute(select(SearchAssignment).where(
            SearchAssignment.sector_id == sector.id, SearchAssignment.released_at.is_(None)))
        now = datetime.now(UTC)
        for row in rows.scalars().all():
            row.released_at = now
            row.release_reason = reason[:255]

    async def open_task_count(self, session: AsyncSession, mission_id: uuid.UUID) -> int:
        from app.core.enums import TASK_TERMINAL_STATES
        from app.models.mission_task import MissionTask

        return (await session.execute(select(func.count()).select_from(MissionTask).where(
            MissionTask.mission_id == mission_id,
            MissionTask.state.not_in(TASK_TERMINAL_STATES)))).scalar_one()

    async def mission_member_ids(
        self, session: AsyncSession, mission_id: uuid.UUID,
    ) -> set[str]:
        """drone_ids of the mission's active members (``mission_drones``)."""
        rows = await session.execute(
            select(Drone.drone_id)
            .join(MissionDroneAssignment, MissionDroneAssignment.drone_uuid == Drone.id)
            .where(MissionDroneAssignment.mission_id == mission_id,
                   MissionDroneAssignment.released_at.is_(None)))
        return set(rows.scalars().all())

    async def release(
        self,
        session: AsyncSession,
        sector: SearchSector,
        reason: str,
    ) -> SearchSector:
        """Hand a sector back, e.g. when its scout drops out.

        The assignment history row is closed rather than deleted, so the record
        shows the sector was started by one aircraft and finished by another.
        """
        if sector.assigned_drone_uuid is not None:
            drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            result = await session.execute(
                select(SearchAssignment)
                .where(
                    SearchAssignment.sector_id == sector.id,
                    SearchAssignment.released_at.is_(None),
                )
                .order_by(SearchAssignment.assigned_at.desc())
            )
            open_assignment = result.scalars().first()
            if open_assignment is not None:
                open_assignment.released_at = datetime.now(UTC)
                open_assignment.release_reason = reason[:255]
            if drone_id and self._fleet.connection_manager.has(drone_id):
                self._fleet.assign_sector(drone_id, None, None)

        sector.assigned_drone_uuid = None
        await self._transition(session, sector, SectorState.UNASSIGNED)
        await self._emit_update(session, sector, f"Sector released: {reason}")
        return sector

    async def auto_assign(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal | None = None,
    ) -> tuple[list[tuple[str, str]], str]:
        """Spread unassigned sectors across the mission's connected scouts.

        Only aircraft assigned to *this* mission are candidates -- a scout that
        is connected but belongs to no mission, or to another one, is never
        given a sector. Sectors go to the scout with the fewest so far,
        highest-priority sectors first.
        """
        if await self.open_task_count(session, mission.id):
            raise ConflictError(
                "Orchestration has started for this mission; sectors are assigned only by "
                "the orchestrator through eligibility checks", code="ORCHESTRATION_ACTIVE")
        members = await self.mission_member_ids(session, mission.id)
        scouts = [s for s in self._fleet.scouts()
                  if s.is_commandable and s.drone_id in members]
        if not scouts:
            raise DroneNotReadyError(
                "No connected scout aircraft assigned to this mission to give sectors to")

        result = await session.execute(
            select(SearchSector)
            .where(
                SearchSector.mission_id == mission.id,
                SearchSector.state == SectorState.UNASSIGNED,
            )
            .order_by(SearchSector.priority.desc(), SearchSector.sector_code)
        )
        sectors = list(result.scalars().all())
        has_duration = all(
            (s.attributes or {}).get("route_metrics", {}).get("estimated_duration_s") is not None
            for s in sectors
        )
        has_length = all(
            (s.attributes or {}).get("route_metrics", {}).get("route_length_m") is not None
            for s in sectors
        )
        workload_key = (
            "estimated_duration_s"
            if has_duration
            else "route_length_m"
            if has_length
            else None
        )
        workload_basis = (
            "ESTIMATED_DURATION"
            if has_duration
            else "ROUTE_LENGTH_ONLY"
            if has_length
            else "GEOMETRIC_AREA_ONLY"
        )

        def workload(sector: SearchSector) -> float:
            if workload_key:
                return float((sector.attributes or {}).get("route_metrics", {})[workload_key])
            return float(sector.area_m2 or 0.0)

        load = {s.drone_id: 0.0 for s in scouts}
        assignments: list[tuple[str, str]] = []

        sectors.sort(key=lambda sector: (-sector.priority, -workload(sector), sector.sector_code))

        for sector in sectors:
            drone_id = min(load, key=lambda d: load[d])
            await self.assign(session, sector, drone_id, principal)
            load[drone_id] += workload(sector)
            assignments.append((sector.sector_code, drone_id))

        logger.info("sectors_auto_assigned", mission_id=str(mission.id),
                    assignments=assignments, workload_basis=workload_basis)
        return assignments, workload_basis

    # ------------------------------------------------------------------
    # upload and start
    # ------------------------------------------------------------------
    async def mission_items(
        self, session: AsyncSession, sector: SearchSector
    ) -> tuple[str, list[MissionItemSpec]]:
        """The aircraft a sector is assigned to, and the plan to upload to it."""
        if sector.assigned_drone_uuid is None:
            raise ConflictError(
                f"Sector {sector.sector_code} is not assigned to an aircraft",
                details={"sector_code": sector.sector_code},
            )
        drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
        if drone_id is None:
            raise NotFoundError("Assigned aircraft is not in the current fleet")

        waypoints = await self._waypoints_of(session, sector)
        if not waypoints:
            raise ConflictError(
                f"Sector {sector.sector_code} has no waypoints to upload",
                details={"sector_code": sector.sector_code},
            )
        items = [
            MissionItemSpec(
                latitude=to_shape(w.position).y,
                longitude=to_shape(w.position).x,
                relative_altitude_m=w.relative_altitude_m,
                speed_mps=w.speed_mps,
                acceptance_radius_m=w.acceptance_radius_m,
            )
            for w in waypoints
        ]
        return drone_id, items

    async def startable_sectors(
        self, session: AsyncSession, mission_id: uuid.UUID, drone_ids: list[str]
    ) -> list[SearchSector]:
        """One ASSIGNED sector per mission scout, lowest sector code first.

        ArduPilot holds one mission at a time, so a scout with several sectors is
        started on the first; the rest stay ASSIGNED for the operator.
        """
        result = await session.execute(
            select(SearchSector)
            .where(
                SearchSector.mission_id == mission_id,
                SearchSector.state == SectorState.ASSIGNED,
                SearchSector.assigned_drone_uuid.isnot(None),
            )
            .order_by(SearchSector.sector_code)
        )
        chosen: dict[str, SearchSector] = {}
        for sector in result.scalars().all():
            drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            if drone_id is None or drone_id not in drone_ids or drone_id in chosen:
                continue
            if self._fleet.state(drone_id).role is not DroneRole.SCOUT:
                continue
            chosen[drone_id] = sector
        return list(chosen.values())

    async def record_upload(
        self, session: AsyncSession, sector: SearchSector, item_count: int
    ) -> None:
        """Remember how many items were uploaded, so progress can be matched to it."""
        result = await session.execute(
            select(SearchAssignment)
            .where(
                SearchAssignment.sector_id == sector.id,
                SearchAssignment.released_at.is_(None),
            )
            .order_by(SearchAssignment.assigned_at.desc())
        )
        open_assignment = result.scalars().first()
        if open_assignment is not None:
            open_assignment.uploaded_item_count = item_count

    async def mark_started(
        self, session: AsyncSession, sector: SearchSector, drone_id: str
    ) -> None:
        """ArduPilot confirmed the mission is running: the sector is IN_PROGRESS."""
        await self._transition(session, sector, SectorState.IN_PROGRESS)
        sector.start_time = datetime.now(UTC)
        await self._emit_update(
            session, sector, f"{drone_id} started searching {sector.sector_code}",
            drone_id=drone_id,
        )

    async def upload_and_start(
        self,
        session: AsyncSession,
        sector: SearchSector,
        principal: TokenPrincipal,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Push the sector plan to its aircraft and start it flying.

        The sector only becomes IN_PROGRESS once ArduPilot has confirmed the mission
        started; an upload that is not followed by a confirmed start leaves the
        sector ASSIGNED. Every call sends fresh commands: a retry after a
        failure must reach the aircraft, not replay the failure.
        """
        self._commands.require_execution_authorization(
            CommandType.UPLOAD_MISSION, sector.mission_id
        )
        drone_id, items = await self.mission_items(session, sector)
        run = uuid.uuid4().hex

        upload = await self._commands.execute(
            drone_id=drone_id,
            command_type=CommandType.UPLOAD_MISSION,
            principal=principal,
            mission_id=sector.mission_id,
            parameters={"items": items},
            request_id=request_id,
            idempotency_key=f"{sector.id}:upload:{run}",
        )
        if not upload.acknowledged or upload.state.value.startswith("REJECT"):
            raise ConflictError(
                f"{drone_id} did not accept the plan for sector {sector.sector_code}",
                details=upload.as_dict(),
            )
        await self.record_upload(session, sector, len(items))

        start = await self._commands.execute(
            drone_id=drone_id,
            command_type=CommandType.START_MISSION,
            principal=principal,
            mission_id=sector.mission_id,
            request_id=request_id,
            idempotency_key=f"{sector.id}:start:{run}",
        )

        if start.success:
            await self.mark_started(session, sector, drone_id)
        else:
            logger.error(
                "sector_start_unconfirmed",
                sector_code=sector.sector_code,
                drone_id=drone_id,
                state=str(start.state),
            )

        return {
            "sector_code": sector.sector_code,
            "drone_id": drone_id,
            "waypoints": len(items),
            "upload": upload.as_dict(),
            "start": start.as_dict(),
            "sector_state": str(sector.state),
        }

    # ------------------------------------------------------------------
    # progress
    # ------------------------------------------------------------------
    async def sync_progress(self, session: AsyncSession, mission_id: uuid.UUID) -> int:
        """Update sector coverage from live ArduPilot mission progress.

        Progress is only taken from an aircraft that is actually assigned to
        the sector and reporting fresh mission telemetry. A sector whose scout
        has dropped out keeps its last real value rather than advancing.
        """
        result = await session.execute(
            select(SearchSector).where(
                SearchSector.mission_id == mission_id,
                SearchSector.state == SectorState.IN_PROGRESS,
            )
        )
        updated = 0
        for sector in result.scalars().all():
            if sector.assigned_drone_uuid is None:
                continue
            drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            if drone_id is None or not self._fleet.connection_manager.has(drone_id):
                continue
            state = self._fleet.state(drone_id)
            progress = state.mission_progress.value
            if progress is None or progress.total <= 0:
                continue

            # A sector taken over by another scout is one segment of that
            # scout's combined plan (app/services/sector_reassignment.py).
            segment = (getattr(sector, "attributes", None) or {}).get("plan_segment")
            uploaded = await self._uploaded_item_count(session, sector)
            if (
                segment
                and segment.get("drone_id") == drone_id
                and progress.total == segment.get("plan_total")
            ):
                span = int(segment["end"]) - int(segment["start"])
                done = max(0, min(span, progress.current - int(segment["start"])))
                total = int(segment["total"]) or 1
                fraction = min(1.0, (int(segment["offset"]) + done) / total)
                complete = done >= span
            elif uploaded is not None and progress.total != uploaded:
                # The aircraft is reporting some other mission (a stale plan,
                # or one uploaded by another tool). It is not evidence for
                # this sector.
                logger.warning(
                    "sector_progress_plan_mismatch",
                    sector_code=sector.sector_code, drone_id=drone_id,
                    reported_total=progress.total, uploaded=uploaded,
                )
                continue
            else:
                fraction = progress.fraction
                complete = progress.current >= progress.total
            if not state.is_connected:
                continue

            if abs(fraction - sector.progress) < 0.005:
                continue
            sector.progress = fraction
            sector.progress_observed_at = datetime.now(UTC)
            updated += 1

            if complete:
                await self._transition(session, sector, SectorState.COMPLETED)
                sector.completion_time = datetime.now(UTC)
                self._fleet.assign_sector(drone_id, None, None)
                await self._emit_update(
                    session, sector,
                    f"{drone_id} completed sector {sector.sector_code}",
                    drone_id=drone_id,
                )
            else:
                await self._emit_update(
                    session, sector,
                    f"Sector {sector.sector_code} {fraction * 100:.0f}% searched",
                    drone_id=drone_id, persist=False,
                )
        return updated

    async def _uploaded_item_count(
        self, session: AsyncSession, sector: SearchSector
    ) -> int | None:
        result = await session.execute(
            select(SearchAssignment.uploaded_item_count)
            .where(
                SearchAssignment.sector_id == sector.id,
                SearchAssignment.released_at.is_(None),
            )
            .order_by(SearchAssignment.assigned_at.desc())
        )
        value = result.scalars().first()
        return int(value) if value else None

    async def block(
        self, session: AsyncSession, sector: SearchSector, reason: str
    ) -> SearchSector:
        await self._transition(session, sector, SectorState.BLOCKED)
        sector.blocked_reason = reason[:255]
        await self._emit_update(session, sector, f"Sector blocked: {reason}")
        return sector

    async def mark_aborted(
        self, session: AsyncSession, sector: SearchSector, reason: str
    ) -> SearchSector:
        """Coverage stopped because the mission ended. The owner is kept on the
        row (who was flying it) and the open history entry is closed."""
        await self._transition(session, sector, SectorState.ABORTED)
        result = await session.execute(
            select(SearchAssignment).where(
                SearchAssignment.sector_id == sector.id,
                SearchAssignment.released_at.is_(None),
            )
        )
        for open_assignment in result.scalars().all():
            open_assignment.released_at = datetime.now(UTC)
            open_assignment.release_reason = f"aborted: {reason}"[:255]
        await self._emit_update(session, sector, f"Sector aborted: {reason}")
        return sector

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    async def list_sectors(
        self, session: AsyncSession, mission_id: uuid.UUID
    ) -> list[SearchSector]:
        result = await session.execute(
            select(SearchSector)
            .where(SearchSector.mission_id == mission_id)
            .order_by(SearchSector.sector_code)
        )
        return list(result.scalars().all())

    async def clear_plan(self, session: AsyncSession, mission: Mission) -> int:
        """Delete every sector (and its waypoints) so the area can be re-planned.

        Only a plan nobody has flown can be discarded: once a sector is in
        progress or done, its record is part of what happened.
        """
        if await self.open_task_count(session, mission.id):
            raise ConflictError(
                "The plan still has open orchestrator tasks; they must be cancelled (with a "
                "record) before the plan is cleared", code="OPEN_TASKS")
        sectors = await self.list_sectors(session, mission.id)
        flown = [
            s.sector_code for s in sectors
            if s.state not in (SectorState.UNASSIGNED, SectorState.ASSIGNED)
        ]
        if flown:
            raise ConflictError(
                "Sectors that have been started cannot be deleted",
                details={"sectors": flown},
            )
        for sector in sectors:
            await session.delete(sector)
        await session.flush()
        logger.info("sector_plan_cleared", mission_id=str(mission.id), deleted=len(sectors))
        return len(sectors)

    async def waypoints_of(
        self, session: AsyncSession, sector: SearchSector
    ) -> list[Waypoint]:
        return await self._waypoints_of(session, sector)

    async def get_sector(self, session: AsyncSession, sector_id: uuid.UUID) -> SearchSector:
        sector = await session.get(SearchSector, sector_id)
        if sector is None:
            raise NotFoundError(
                f"Sector {sector_id} does not exist", details={"sector_id": str(sector_id)}
            )
        return sector

    async def coverage_summary(
        self, session: AsyncSession, mission_id: uuid.UUID
    ) -> dict[str, Any]:
        sectors = await self.list_sectors(session, mission_id)
        total_area = sum(s.area_m2 or 0.0 for s in sectors)

        by_state: dict[str, int] = {}
        by_progress: dict[str, int] = {}
        covered = 0.0
        unmeasured_area = 0.0
        for sector in sectors:
            by_state[str(sector.state)] = by_state.get(str(sector.state), 0) + 1
            status = progress_status(sector)
            by_progress[str(status)] = by_progress.get(str(status), 0) + 1
            area = sector.area_m2 or 0.0
            if status is ProgressStatus.MEASURED:
                covered += area * sector.progress
            else:
                # Never counted as searched. An unflown sector contributes
                # nothing to coverage, and its area is reported separately so
                # the operator can see how much of the area is unaccounted for.
                unmeasured_area += area

        return {
            "sector_count": len(sectors),
            "by_state": by_state,
            "by_progress_status": by_progress,
            "total_area_m2": round(total_area, 1),
            "covered_area_m2": round(covered, 1),
            "unmeasured_area_m2": round(unmeasured_area, 1),
            "coverage_fraction": round(covered / total_area, 4) if total_area else 0.0,
            "completed": by_state.get(str(SectorState.COMPLETED), 0),
            "unmeasured_sectors": by_progress.get(str(ProgressStatus.NOT_STARTED), 0)
            + by_progress.get(str(ProgressStatus.UNKNOWN), 0),
        }

    async def sectors_geojson(
        self, session: AsyncSession, mission_id: uuid.UUID
    ) -> dict[str, Any]:
        sectors = await self.list_sectors(session, mission_id)
        features = []
        for sector in sectors:
            shape = to_shape(sector.boundary)
            drone_id = (
                self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
                if sector.assigned_drone_uuid
                else None
            )
            centroid = polygon_centroid(self._polygon_of(sector))
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [list(map(list, shape.exterior.coords))],
                    },
                    "properties": {
                        "id": str(sector.id),
                        "sector_code": sector.sector_code,
                        "state": str(sector.state),
                        "assigned_drone": drone_id,
                        "progress": (
                            round(value, 4)
                            if (value := reported_progress(sector)) is not None
                            else None
                        ),
                        "progress_status": str(progress_status(sector)),
                        "priority": sector.priority,
                        "area_m2": sector.area_m2,
                        "start_time": (
                            sector.start_time.isoformat() if sector.start_time else None
                        ),
                        "completion_time": (
                            sector.completion_time.isoformat()
                            if sector.completion_time
                            else None
                        ),
                        "label_position": (
                            [centroid.longitude, centroid.latitude] if centroid else None
                        ),
                    },
                }
            )
        return {"type": "FeatureCollection", "features": features}

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _polygon_of(self, sector: SearchSector) -> Polygon:
        shape = to_shape(sector.boundary)
        return [(lat, lon) for lon, lat in shape.exterior.coords]

    async def _waypoints_of(
        self, session: AsyncSession, sector: SearchSector
    ) -> list[Waypoint]:
        result = await session.execute(
            select(Waypoint)
            .where(Waypoint.sector_id == sector.id)
            .order_by(Waypoint.sequence)
        )
        return list(result.scalars().all())

    async def _transition(
        self, session: AsyncSession, sector: SearchSector, to_state: SectorState
    ) -> None:
        if to_state is sector.state:
            return
        allowed = SECTOR_TRANSITIONS.get(sector.state, frozenset())
        if to_state not in allowed:
            raise InvalidStateTransitionError(
                f"Sector {sector.sector_code}", str(sector.state), str(to_state)
            )
        sector.state = to_state
        await session.flush()

    async def _emit_update(
        self,
        session: AsyncSession,
        sector: SearchSector,
        message: str,
        drone_id: str | None = None,
        persist: bool = True,
    ) -> None:
        payload = {
            "sector_id": str(sector.id),
            "sector_code": sector.sector_code,
            "state": str(sector.state),
            "progress": (
                round(value, 4)
                if (value := reported_progress(sector)) is not None
                else None
            ),
            "progress_status": str(progress_status(sector)),
            "assigned_drone": drone_id,
            "message": message,
            # Persisted below (or deliberately not, for high-rate progress).
            TIMELINE_HANDLED: True,
        }
        self._bus.emit(
            EventType.SEARCH_SECTOR_UPDATED,
            mission_id=str(sector.mission_id),
            drone_id=drone_id,
            payload=payload,
        )
        if persist:
            await self._events.record(
                event_type="SEARCH_SECTOR_UPDATED",
                message=message,
                mission_id=sector.mission_id,
                drone_uuid=sector.assigned_drone_uuid,
                data=payload,
                session=session,
            )


def estimate_line_spacing_m(
    altitude_m: float, horizontal_fov_deg: float, overlap_fraction: float = 0.2
) -> float:
    """Ground track spacing for a given altitude and camera field of view.

    Uses the real camera geometry rather than an arbitrary number, so the
    generated pattern actually covers the ground at the configured overlap.
    """
    if altitude_m <= 0 or not (0 < horizontal_fov_deg < 180):
        raise ValidationError("Invalid altitude or field of view for spacing calculation")
    footprint = 2 * altitude_m * math.tan(math.radians(horizontal_fov_deg / 2))
    return max(1.0, footprint * (1.0 - overlap_fraction))

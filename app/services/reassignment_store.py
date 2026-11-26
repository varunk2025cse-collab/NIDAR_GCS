"""PostgreSQL implementation of the reassignment store.

Uses the existing search model: ``search_sectors`` (state, progress,
progress_observed_at, attributes), ``search_assignments`` (history of who
owned a sector -- released rows are kept), ``waypoints`` and ``missions``. The
only new table is ``sector_reassignments`` for the proposals themselves.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select

from app.core.enums import MISSION_ACTIVE_STATES, SectorState
from app.core.logging import get_logger
from app.database.session import session_scope_optional
from app.models.mission import Mission
from app.models.reassignment import SectorReassignment
from app.models.search_sector import SearchAssignment, SearchSector, Waypoint
from app.services.sector_reassignment import OPEN_STATES, Proposal, SectorWork, WaypointWork

logger = get_logger(__name__)

#: Only sectors being searched: an ASSIGNED sector before launch is not lost work.
_UNFINISHED = (SectorState.IN_PROGRESS,)


class DbReassignmentStore:
    def __init__(self, fleet: Any) -> None:
        self._fleet = fleet

    async def unfinished_sectors(self, drone_id: str) -> list[SectorWork]:
        drone_uuid = self._fleet.drone_uuid(drone_id)
        if drone_uuid is None:
            return []
        async with session_scope_optional() as session:
            if session is None:
                return []
            rows = await session.execute(
                select(SearchSector)
                .join(Mission, Mission.id == SearchSector.mission_id)
                .where(SearchSector.assigned_drone_uuid == drone_uuid,
                       SearchSector.state.in_(list(_UNFINISHED)),
                       Mission.state.in_(list(MISSION_ACTIVE_STATES)))
            )
            out: list[SectorWork] = []
            for sector in rows.scalars().all():
                wps = await session.execute(
                    select(Waypoint).where(Waypoint.sector_id == sector.id)
                    .order_by(Waypoint.sequence))
                waypoints = []
                for i, w in enumerate(wps.scalars().all()):
                    p = to_shape(w.position)
                    waypoints.append(WaypointWork(i, p.y, p.x, w.relative_altitude_m,
                                                  w.speed_mps, w.acceptance_radius_m))
                ring = [(y, x) for x, y in to_shape(sector.boundary).exterior.coords]
                out.append(SectorWork(
                    sector_id=str(sector.id), sector_code=sector.sector_code,
                    mission_id=str(sector.mission_id), drone_id=drone_id,
                    waypoints=waypoints,
                    progress=sector.progress if sector.progress_observed_at else None,
                    progress_observed_at=sector.progress_observed_at, boundary=ring,
                    completed=sector.state is SectorState.COMPLETED))
            return out

    async def mission_timing(self, mission_id: str) -> tuple[datetime | None, float | None]:
        async with session_scope_optional() as session:
            if session is None:
                return None, None
            mission = await session.get(Mission, uuid.UUID(mission_id))
            if mission is None:
                return None, None
            return mission.started_at, (float(mission.max_duration_s)
                                        if mission.max_duration_s else None)

    async def mission_state(self, mission_id: str) -> str | None:
        async with session_scope_optional() as session:
            if session is None:
                return None
            mission = await session.get(Mission, uuid.UUID(mission_id))
            return str(mission.state) if mission is not None else None

    async def save(self, proposal: Proposal) -> None:
        try:
            await self._save(proposal)
        except Exception as exc:  # e.g. migration 0002 not applied yet
            logger.error("reassignment_not_persisted", proposal=proposal.id, error=str(exc),
                         hint="apply migration 0002_sector_reassignments")

    async def _save(self, proposal: Proposal) -> None:
        async with session_scope_optional() as session:
            if session is None:
                logger.error("reassignment_not_persisted", proposal=proposal.id)
                return
            row = (await session.execute(select(SectorReassignment).where(
                SectorReassignment.proposal_code == proposal.id))).scalar_one_or_none()
            if row is None:
                row = SectorReassignment(proposal_code=proposal.id,
                                         mission_id=uuid.UUID(proposal.mission_id),
                                         failed_drone_id=proposal.failed_drone_id,
                                         state=str(proposal.state), record={})
                session.add(row)
            row.replacement_drone_id = proposal.replacement_drone_id
            row.state = str(proposal.state)
            row.decided_by = proposal.decided_by
            row.decided_at = proposal.decided_at
            row.record = proposal.as_dict()

    async def load_open(self) -> list[Proposal]:
        try:
            async with session_scope_optional() as session:
                if session is None:
                    return []
                rows = await session.execute(select(SectorReassignment).where(
                    SectorReassignment.state.in_([str(s) for s in OPEN_STATES])))
                return [Proposal.from_dict(r.record) for r in rows.scalars().all()]
        except Exception as exc:  # the GCS must start even before migration 0002
            logger.error("reassignment_history_unavailable", error=str(exc),
                         hint="apply migration 0002_sector_reassignments")
            return []

    async def handover(self, proposal: Proposal) -> None:
        """Move ownership. Called only after telemetry shows the new plan flying."""
        replacement = proposal.replacement_drone_id
        new_uuid = self._fleet.drone_uuid(replacement) if replacement else None
        if new_uuid is None:
            raise RuntimeError("replacement aircraft has no registry id")
        now = datetime.now(UTC)
        async with session_scope_optional() as session:
            if session is None:
                raise RuntimeError("database unavailable: ownership not changed")
            for seg in proposal.segments:
                sector = await session.get(SearchSector, uuid.UUID(seg["sector_id"]))
                if sector is None:
                    continue
                attributes = dict(sector.attributes or {})
                attributes["plan_segment"] = {**seg, "plan_total": len(proposal.plan),
                                              "proposal": proposal.id}
                if sector.assigned_drone_uuid != new_uuid:
                    active = await session.execute(select(SearchAssignment).where(
                        SearchAssignment.sector_id == sector.id,
                        SearchAssignment.released_at.is_(None)))
                    for a in active.scalars().all():
                        a.released_at = now
                        a.release_reason = (f"reassigned to {replacement} "
                                            f"(proposal {proposal.id})")[:255]
                    session.add(SearchAssignment(
                        sector_id=sector.id, drone_uuid=new_uuid, assigned_at=now,
                        uploaded_item_count=len(proposal.plan)))
                    sector.assigned_drone_uuid = new_uuid
                    history = list(attributes.get("reassignments", []))
                    history.append({"at": now.isoformat(), "from": proposal.failed_drone_id,
                                    "to": replacement, "proposal": proposal.id,
                                    "resume_index": seg["offset"]})
                    attributes["reassignments"] = history
                sector.attributes = attributes

"""PostgreSQL implementation of the reassignment store.

Uses the existing search model: ``search_sectors`` (state, progress,
progress_observed_at, attributes), ``search_assignments`` (history of who
owned a sector -- released rows are kept), ``waypoints`` and ``missions``. The
only new table is ``sector_reassignments`` for the proposals themselves.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select

from app.core.enums import MISSION_ACTIVE_STATES, SectorState
from app.core.exceptions import HandoverRefusedError, PersistenceError
from app.core.logging import get_logger
from app.database.session import session_scope_optional
from app.models.drone import Drone
from app.models.mission import Mission, MissionDroneAssignment
from app.models.reassignment import SectorReassignment
from app.models.search_sector import SearchSector, Waypoint
from app.services.sector_reassignment import OPEN_STATES, Proposal, SectorWork, WaypointWork

logger = get_logger(__name__)

#: Only sectors being searched: an ASSIGNED sector before launch is not lost work.
_UNFINISHED = (SectorState.IN_PROGRESS,)


class DbReassignmentStore:
    def __init__(
        self, fleet: Any, *,
        session_factory: Callable[[], contextlib.AbstractAsyncContextManager[Any]]
        | None = None,
    ) -> None:
        self._fleet = fleet
        self._session_factory = session_factory or session_scope_optional
        #: Records the handover through the task service and D2 (bound by the
        #: container). Without it a handover is refused: never adopted raw.
        self._orchestrator: Any | None = None

    def bind_orchestrator(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator

    async def unfinished_sectors(self, drone_id: str) -> list[SectorWork]:
        drone_uuid = self._fleet.drone_uuid(drone_id)
        if drone_uuid is None:
            return []
        async with self._session_factory() as session:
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

    async def orchestrated(self, mission_id: str) -> bool:
        """True when the Stage D orchestrator owns this mission's work (it has
        tasks). Recovery of a lost scout's work is then done by the orchestrator
        (release on confirmation, D2, gated dispatch), never by a proposal.
        Unknown (no database) is treated as orchestrated: no rival path runs."""
        from sqlalchemy import func

        from app.models.mission_task import MissionTask

        async with self._session_factory() as session:
            if session is None:
                return True
            count = (await session.execute(
                select(func.count()).select_from(MissionTask)
                .where(MissionTask.mission_id == uuid.UUID(mission_id)))).scalar_one()
            return bool(count)

    async def mission_timing(self, mission_id: str) -> tuple[datetime | None, float | None]:
        async with self._session_factory() as session:
            if session is None:
                return None, None
            mission = await session.get(Mission, uuid.UUID(mission_id))
            if mission is None:
                return None, None
            return mission.started_at, (float(mission.max_duration_s)
                                        if mission.max_duration_s else None)

    async def mission_state(self, mission_id: str) -> str | None:
        async with self._session_factory() as session:
            if session is None:
                return None
            mission = await session.get(Mission, uuid.UUID(mission_id))
            return str(mission.state) if mission is not None else None

    async def save(self, proposal: Proposal) -> None:
        """Persist the proposal, committed when this returns.

        Raises :class:`PersistenceError` when it could not be written (no
        database, missing table, a failed transaction): a caller must not
        approve, upload or start anything on a decision that is not on record.
        """
        try:
            await self._save(proposal)
        except PersistenceError:
            raise
        except Exception as exc:  # e.g. migration 0002 not applied, commit failed
            logger.error("reassignment_not_persisted", proposal=proposal.id, error=str(exc),
                         error_type=type(exc).__name__)
            raise PersistenceError(
                f"reassignment {proposal.id} ({proposal.state}) was not persisted: "
                f"{type(exc).__name__}", details={"proposal": proposal.id}) from exc

    async def _save(self, proposal: Proposal) -> None:
        async with self._session_factory() as session:
            if session is None:
                logger.error("reassignment_not_persisted", proposal=proposal.id,
                             error="database unavailable")
                raise PersistenceError(
                    f"reassignment {proposal.id} ({proposal.state}) was not persisted: "
                    "database unavailable", details={"proposal": proposal.id})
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
            async with self._session_factory() as session:
                if session is None:
                    return []
                rows = await session.execute(select(SectorReassignment).where(
                    SectorReassignment.state.in_([str(s) for s in OPEN_STATES])))
                return [Proposal.from_dict(r.record) for r in rows.scalars().all()]
        except Exception as exc:  # the GCS must start even before migration 0002
            logger.error("reassignment_history_unavailable", error=str(exc),
                         hint="apply migration 0002_sector_reassignments")
            return []

    async def last_availability(self) -> dict[str, tuple[str, datetime]] | None:
        """M-1: each aircraft's last recorded availability transition (the
        timeline keeps every SCOUT_AVAILABILITY_CHANGED). None = unknown."""
        from app.models.event import MissionEvent

        try:
            async with self._session_factory() as session:
                if session is None:
                    return None
                rows = await session.execute(
                    select(Drone.drone_id, MissionEvent.data["to"].astext,
                           MissionEvent.occurred_at)
                    .join(Drone, Drone.id == MissionEvent.drone_uuid)
                    .where(MissionEvent.event_type == "SCOUT_AVAILABILITY_CHANGED")
                    .distinct(Drone.drone_id)
                    .order_by(Drone.drone_id, MissionEvent.occurred_at.desc()))
                return {d: (to, at) for d, to, at in rows.all() if to}
        except Exception as exc:  # unknown: trackers start as before
            logger.error("availability_history_unavailable", error=str(exc))
            return None

    async def mission_member_ids(self, mission_id: str) -> set[str]:
        """Active members of the mission (``mission_drones``); empty if unknown."""
        async with self._session_factory() as session:
            if session is None:
                return set()
            rows = await session.execute(
                select(Drone.drone_id)
                .join(MissionDroneAssignment, MissionDroneAssignment.drone_uuid == Drone.id)
                .where(MissionDroneAssignment.mission_id == uuid.UUID(mission_id),
                       MissionDroneAssignment.released_at.is_(None)))
            return set(rows.scalars().all())

    async def handover(self, proposal: Proposal) -> None:
        """Move ownership. Called only after telemetry shows the new plan flying.

        Every sector moves through ``MissionOrchestrator.record_handover`` --
        task service + D2, with the history rows closed and opened atomically
        -- inside one outer savepoint: all sectors move, or none does. A D2
        refusal is persisted (with a recovery requirement, because the
        replacement is already flying) and raised as HandoverRefusedError; a
        database failure raises PersistenceError. Neither moves ownership.
        """
        replacement = proposal.replacement_drone_id
        if not replacement:
            raise HandoverRefusedError("the proposal has no replacement aircraft")
        if self._orchestrator is None:
            raise HandoverRefusedError(
                "no task service is bound to record the handover; ownership not moved")
        mission_id = uuid.UUID(proposal.mission_id)
        reason = f"reassigned from {proposal.failed_drone_id} (proposal {proposal.id})"
        refusal: Any | None = None
        try:
            async with self._session_factory() as session:
                if session is None:
                    raise PersistenceError("database unavailable: ownership not changed")
                async with session.begin_nested() as outer:
                    for seg in proposal.segments:
                        outcome = await self._orchestrator.record_handover(
                            session, mission_id, uuid.UUID(seg["sector_id"]), replacement,
                            reason, uploaded_item_count=len(proposal.plan))
                        if not outcome.accepted:
                            refusal = outcome
                            break
                        sector = await session.get(SearchSector, uuid.UUID(seg["sector_id"]))
                        attributes = dict(sector.attributes or {})
                        attributes["plan_segment"] = {**seg, "plan_total": len(proposal.plan),
                                                      "proposal": proposal.id}
                        history = list(attributes.get("reassignments", []))
                        history.append({"at": datetime.now(UTC).isoformat(),
                                        "from": proposal.failed_drone_id, "to": replacement,
                                        "proposal": proposal.id,
                                        "resume_index": seg["offset"]})
                        attributes["reassignments"] = history
                        sector.attributes = attributes
                    if refusal is not None:
                        await outer.rollback()  # earlier sectors of this proposal too
                if refusal is not None:
                    await self._orchestrator.record_ownership_refusal(
                        session, mission_id, refusal, source=f"handover {proposal.id}",
                        recovery=True)
                # leaving the scope commits: the move, or the refusal record
        except (PersistenceError, HandoverRefusedError):
            raise
        except Exception as exc:
            raise PersistenceError(f"handover of {proposal.id} not recorded: "
                                   f"{type(exc).__name__}") from exc
        if refusal is not None:
            raise HandoverRefusedError(
                f"{refusal.message}; replacement {replacement} may be flying the takeover "
                "plan but ownership was NOT moved", details=refusal.as_dict())

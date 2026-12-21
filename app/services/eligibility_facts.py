"""Read decision-time facts for eligibility from the authoritative sources.

Nothing here decides anything; it gathers evidence once, freezes it, and the
pure evaluation in app/services/eligibility.py judges it. No new store: every
value comes from where the rest of the GCS already reads it.

| Fact | Source |
|---|---|
| registry id, enabled, role, payload capacity | fleet config via ``FleetManager`` |
| stored aircraft record | ``drones`` row with the same ``drone_id`` |
| mission membership | ``mission_drones`` rows with ``released_at IS NULL`` |
| link, identity, telemetry + freshness | ``DroneState`` judged by ``FreshnessPolicy`` |
| cameras | ``VideoService.cameras(drone_id)`` (camera configuration) |
| safety restrictions | ``SafetyEngine.active_alerts()`` |
| open commitments | ``mission_tasks`` ASSIGNED / IN_PROGRESS / QUEUED for the aircraft |
| task target, route length | sector waypoints (from a recovered sector's resume point) |
| re-look target, length (E4) | the verification pattern over the survivor |
| committed route (D4) | position, rest of the active sector (observed progress), queue |
| availability (D4) | the reassignment tracker (``scout_availability``) |
| released owners (D4) | ``search_sectors.attributes["released_by"]`` |
| mission time left (D4) | ``missions.started_at`` and ``max_duration_s`` |

Telemetry values are copied only with a FRESH or STALE status; NO_DATA leaves
them ``None``. Nothing is defaulted.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DroneRole
from app.core.enums import (
    TASK_COMMITTED_STATES,
    TASK_HOLDING_STATES,
    AlertSeverity,
    ConnectionState,
    GeofenceStatus,
    SectorState,
    TaskState,
    TaskType,
    TelemetryStatus,
)
from app.models.drone import Drone
from app.models.mission import Mission, MissionDroneAssignment
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector, Waypoint
from app.models.survivor import Survivor
from app.services.delivery_kits import kit_evidence, tried_by
from app.services.eligibility import (
    AircraftFacts,
    CameraFact,
    CommitmentFact,
    TaskFacts,
    distance_m,
)
from app.services.relook import verification_pattern


def _latlon(geometry: Any) -> tuple[float, float]:
    point = to_shape(geometry)
    return (float(point.y), float(point.x))


def _path_m(points: list[tuple[float, float]]) -> float:
    return sum(distance_m(a, b) for a, b in zip(points, points[1:], strict=False))


def recovery_resume_index(sector: SearchSector | None, total: int) -> int:
    """Where a recovered sector's remaining work starts (0 = all of it)."""
    if sector is None or sector.state is SectorState.COMPLETED:
        return 0
    recovery = (sector.attributes or {}).get("recovery") or {}
    try:
        resume = int(recovery.get("resume_index", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(total, resume))


def released_owners(sector: SearchSector | None) -> tuple[uuid.UUID, ...]:
    out: list[uuid.UUID] = []
    for raw in (sector.attributes or {}).get("released_by", []) if sector is not None else []:
        try:
            out.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    return tuple(dict.fromkeys(out))


async def _route(session: AsyncSession, sector_id: uuid.UUID,
                 ) -> tuple[SearchSector | None, list[tuple[float, float]], list[float]]:
    sector = await session.get(SearchSector, sector_id)
    rows = (await session.execute(
        select(Waypoint).where(Waypoint.sector_id == sector_id)
        .order_by(Waypoint.sequence))).scalars().all()
    return (sector, [_latlon(w.position) for w in rows],
            [float(w.speed_mps) for w in rows if w.speed_mps])


async def mission_time_left_s(session: AsyncSession, mission_id: uuid.UUID) -> float | None:
    mission = await session.get(Mission, mission_id)
    if mission is None or mission.started_at is None or not mission.max_duration_s:
        return None
    elapsed = (datetime.now(UTC) - mission.started_at).total_seconds()
    return float(mission.max_duration_s) - elapsed


async def task_facts(
    session: AsyncSession, task: MissionTask, *, relook_accuracy_limit_m: float = 30.0,
) -> TaskFacts:
    target = work_end = None
    work = None
    speed: float | None = None
    released: tuple[uuid.UUID, ...] = ()
    if task.task_type is TaskType.SEARCH_SECTOR and task.sector_id is not None:
        sector, points, speeds = await _route(session, task.sector_id)
        released = released_owners(sector)
        # A recovered sector is costed from its resume point, not from scratch.
        points = points[recovery_resume_index(sector, len(points)):]
        if points:
            target, work_end = points[0], points[-1]
            work = _path_m(points)
        speed = min(speeds) if speeds else None
    elif task.task_type is TaskType.VERIFY_DETECTION and task.survivor_id is not None:
        # Stage E4: costed as the verification pattern that would be flown
        # (the same geometry the dispatched plan uses).
        survivor = await session.get(Survivor, task.survivor_id)
        if survivor is not None and survivor.location is not None:
            lat, lon = _latlon(survivor.location)
            pattern = verification_pattern(lat, lon, survivor.location_accuracy_m,
                                           relook_accuracy_limit_m)
            target, work_end = pattern.start, pattern.end
            work, speed = pattern.path_m, pattern.speed_mps
    elif task.survivor_id is not None:
        survivor = await session.get(Survivor, task.survivor_id)
        if survivor is not None and survivor.location is not None:
            target = work_end = _latlon(survivor.location)
    kit_mass: int | None = None
    kits_aboard: tuple[uuid.UUID, ...] = ()
    if task.task_type is TaskType.DELIVER_SURVIVOR_KIT:
        # Stage F: the pre-Start checklist is the only kit evidence; a kit
        # already used in this run does not count.
        kits = await kit_evidence(session, task.mission_id)
        kit_mass, kits_aboard = kits.mass_g, kits.available
        # F5: an aircraft that already tried this survivor does not try again.
        released = tried_by((task.evidence or {}).get("delivery") or {})
    return TaskFacts(
        task_id=task.id,
        mission_id=task.mission_id,
        task_type=task.task_type,
        state=task.state,
        assigned_drone_uuid=task.assigned_drone_uuid,
        subject_drone_uuid=task.subject_drone_uuid,
        target=target,
        work_end=work_end,
        work_distance_m=work,
        released_by=released,
        work_speed_mps=speed,
        mission_time_left_s=await mission_time_left_s(session, task.mission_id),
        payload_mass_g=kit_mass,
        payload_loaded_by_drone=kits_aboard,
    )


class EligibilityFactsReader:
    def __init__(self, fleet: Any, video: Any | None, safety: Any | None, *,
                 availability: Callable[[str], Any] | None = None) -> None:
        self._fleet = fleet
        self._video = video
        self._safety = safety
        #: drone_id -> reassignment-tracker availability (Stage D4).
        self.availability = availability

    async def candidate_ids(self, session: AsyncSession, mission_id: uuid.UUID) -> list[str]:
        """Active members of the mission, by configured drone_id, sorted."""
        rows = (await session.execute(
            select(Drone.drone_id)
            .join(MissionDroneAssignment, MissionDroneAssignment.drone_uuid == Drone.id)
            .where(MissionDroneAssignment.mission_id == mission_id,
                   MissionDroneAssignment.released_at.is_(None)))).scalars().all()
        return sorted(set(rows))

    async def aircraft_facts(
        self,
        session: AsyncSession,
        drone_id: str,
        mission_id: uuid.UUID,
        *,
        now_monotonic: float | None = None,
    ) -> AircraftFacts:
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        config = self._fleet.drone_config(drone_id)
        drone_uuid = self._fleet.drone_uuid(drone_id)
        record = (await session.execute(
            select(Drone).where(Drone.drone_id == drone_id))).scalars().first()

        memberships: list[uuid.UUID] = []
        commitments: tuple[CommitmentFact, ...] = ()
        committed_tasks: list[MissionTask] = []
        if drone_uuid is not None:
            memberships = list((await session.execute(
                select(MissionDroneAssignment.mission_id).where(
                    MissionDroneAssignment.drone_uuid == drone_uuid,
                    MissionDroneAssignment.released_at.is_(None)))).scalars().all())
            committed_tasks = list((await session.execute(
                select(MissionTask).where(
                    MissionTask.assigned_drone_uuid == drone_uuid,
                    MissionTask.state.in_(TASK_COMMITTED_STATES))
                .order_by(MissionTask.id))).scalars().all())
            commitments = tuple(CommitmentFact(t.id, t.mission_id, t.task_type, t.state)
                                for t in committed_tasks)

        state = self._state(drone_id)
        policy = self._fleet.policy

        def stream(name: str, timed: Any) -> tuple[Any, TelemetryStatus, float | None]:
            if state is None:
                return None, TelemetryStatus.NO_DATA, None
            status = policy.status(name, timed, now)
            value = timed.value if status is not TelemetryStatus.NO_DATA else None
            return value, status, timed.age_s(now)

        battery, battery_status, battery_age = stream("battery", state.battery if state else None)
        position, position_status, position_age = stream(
            "position", state.position if state else None)
        in_air, in_air_status, _ = stream("in_air", state.in_air if state else None)
        health, health_status, _ = stream("health", state.health if state else None)
        home = state.home.value if state is not None else None

        cameras: tuple[CameraFact, ...] = ()
        if self._video is not None:
            cameras = tuple(sorted(
                (CameraFact(kind=str(c.kind), enabled=bool(c.enabled), detector=bool(c.ai_overlay))
                 for c in self._video.cameras(drone_id)),
                key=lambda c: (c.kind, c.enabled, c.detector)))

        alerts: tuple[tuple[str, AlertSeverity], ...] = ()
        if self._safety is not None:
            alerts = tuple(sorted(
                (a["code"], AlertSeverity(a["severity"]))
                for a in self._safety.active_alerts() if a.get("drone_id") == drone_id))

        position_ll = ((position.latitude, position.longitude)
                       if position is not None else None)
        route_m, route_end = await self._committed_route(session, committed_tasks,
                                                         position_ll)
        availability: str | None = None
        if self.availability is not None:
            try:
                availability = str(self.availability(drone_id))
            except Exception:  # unknown to the tracker: no claim
                availability = None

        return AircraftFacts(
            drone_id=drone_id,
            drone_uuid=drone_uuid,
            record_uuid=record.id if record is not None else None,
            configured=config is not None,
            enabled=bool(config.enabled) if config is not None else None,
            declared_role=config.role if config is not None else DroneRole.UNKNOWN,
            payload_capacity_g=config.payload_capacity_g if config is not None else None,
            cameras=cameras,
            member_of_mission=mission_id in memberships,
            other_missions=tuple(sorted(m for m in memberships if m != mission_id)),
            connection_state=state.connection_state if state else ConnectionState.DISCONNECTED,
            identity_status=state.identity_status if state else "UNVERIFIED",
            identity_verified=bool(state.identity_verified) if state else False,
            battery_pct=battery.remaining_percent if battery is not None else None,
            battery_status=battery_status,
            battery_age_s=battery_age,
            position=(position.latitude, position.longitude) if position is not None else None,
            position_status=position_status,
            position_age_s=position_age,
            home=(home.latitude, home.longitude) if home is not None else None,
            in_air=in_air,
            in_air_status=in_air_status,
            health_ok=health.all_ok if health is not None else None,
            health_status=health_status,
            health_failing=tuple(sorted(
                k for k, v in health.as_dict().items() if v is False and k != "all_ok"))
            if health is not None else (),
            geofence_status=state.geofence_status if state else GeofenceStatus.UNKNOWN,
            safety_alerts=alerts,
            busy_with_command=state.busy_with_command if state else None,
            commitments=commitments,
            availability=availability,
            committed_route_m=route_m,
            committed_end=route_end,
        )

    async def _committed_route(
        self, session: AsyncSession, tasks: list[MissionTask],
        position: tuple[float, float] | None,
    ) -> tuple[float | None, tuple[float, float] | None]:
        """Route still committed: position -> rest of the held search sector
        (from telemetry-observed progress; the plan resumes at its current
        target) -> each queued sector's remaining work. Any unknown part makes
        the whole None."""
        held = [t for t in tasks if t.state in TASK_HOLDING_STATES]
        queued = [t for t in tasks if t.state is TaskState.QUEUED]
        if position is None or len(held) != 1 or held[0].task_type is not \
                TaskType.SEARCH_SECTOR or held[0].sector_id is None:
            return None, None
        if any(t.task_type is not TaskType.SEARCH_SECTOR or t.sector_id is None
               for t in queued):
            return None, None
        sector, points, _ = await _route(session, held[0].sector_id)
        if sector is None or not points:
            return None, None
        passed = 0
        if sector.progress_observed_at is not None:
            passed = max(0, min(len(points), math.floor((sector.progress or 0.0)
                                                        * len(points) + 1e-6)))
        route: list[tuple[float, float]] = [position, *points[passed:]]
        for task in sorted(queued, key=lambda t: (t.state_changed_at or datetime.min.replace(
                tzinfo=UTC), str(t.id))):
            qsector, qpoints, _ = await _route(session, task.sector_id)  # type: ignore[arg-type]
            if qsector is None or not qpoints:
                return None, None
            route += qpoints[recovery_resume_index(qsector, len(qpoints)):]
        return _path_m(route), route[-1]

    def _state(self, drone_id: str) -> Any | None:
        try:
            return self._fleet.state(drone_id)
        except Exception:  # unknown aircraft: no runtime state, every stream NO_DATA
            return None

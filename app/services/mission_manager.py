"""MissionManager -- the mission lifecycle over real aircraft.

Owns the validated mission state machine and the multi-aircraft workflows that
sit on top of it: start, pause, resume, abort and RTL-all.

Two principles run through everything here:

* A transition happens only when it is legal *and* the real aircraft did what
  was asked. A start that fails to arm D2 does not silently become a mission
  with two aircraft.
* Abort and RTL report what actually happened per aircraft. If two of three
  aircraft acknowledge and one does not, the mission ends in
  PARTIAL_ABORT_FAILURE with the detail attached -- never in a clean ABORTED.
* Every workflow run sends its own commands. Idempotency keys carry a per-run
  id, so pressing RTL-ALL a second time sends RTL again instead of replaying
  the first attempt's result.

One-click start, in order (anything refused on the ground stops the start
before a single motor turns):

    preflight -> geofence upload -> search-plan upload (scouts)
      -> ARM all -> TAKEOFF all -> START_MISSION (scouts) -> SEARCHING

SEARCHING is entered only when ArduPilot reports a scout flying its plan (AUTO).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from geoalchemy2.shape import from_shape, to_shape
from shapely.geometry import Point
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DeliveryFlightConfig, DroneRole, LaunchAreaConfig, Settings
from app.core.enums import (
    MISSION_ACTIVE_STATES,
    MISSION_TRANSITIONS,
    AlertSeverity,
    CommandType,
    ExecutionState,
    ExecutionStepState,
    MissionState,
)
from app.core.exceptions import (
    ConflictError,
    ExecutionStateUncertainError,
    InvalidStateTransitionError,
    LaunchAreaWait,
    MissionNotFoundError,
    PreflightFailedError,
    ValidationError,
)
from app.core.geo import haversine_m
from app.core.logging import get_logger
from app.core.security import TokenPrincipal
from app.drone.flight_modes import ModeMeaning, meaning
from app.models.mission import Mission, MissionDroneAssignment
from app.realtime.event_bus import EventBus, EventType
from app.services.command_service import CommandOutcome, CommandService, OperatorStop
from app.services.event_service import EventService
from app.services.execution_journal import StepSpec, classify, plan_fingerprint
from app.services.fleet_manager import FleetManager
from app.services.geofence_service import GeofenceService
from app.services.launch_area import Geometry, Grant, LaunchArea, Purpose
from app.services.mission_mode import operating_mode
from app.services.preflight import PreflightReport, PreflightService
from app.services.safety_engine import SafetyEngine

logger = get_logger(__name__)


_NOT_ACCEPTED = frozenset({"REJECTED", "FAILED", "TIMEOUT", "UNKNOWN"})
_ACCEPTANCE_ONLY = frozenset({str(CommandType.UPLOAD_GEOFENCE), str(CommandType.UPLOAD_MISSION)})


@dataclass(slots=True)
class DroneActionResult:
    """What one aircraft actually did in a fleet-wide workflow."""

    drone_id: str
    requested: str
    state: str
    acknowledged: bool
    verified: bool
    detail: str | None = None
    #: Exception class when the command raised (journal: sent or not sent).
    error_type: str | None = None

    @property
    def ok(self) -> bool:
        # Uploads change nothing ArduPilot reports back, so acceptance is the
        # strongest evidence there is; everything else needs observed state.
        if self.requested in _ACCEPTANCE_ONLY:
            return self.accepted
        return self.verified

    @property
    def accepted(self) -> bool:
        """For commands with no observable state change (uploads): ArduPilot accepted it."""
        return self.acknowledged and self.state not in _NOT_ACCEPTED

    def as_dict(self) -> dict[str, Any]:
        return {
            "drone_id": self.drone_id,
            "requested": self.requested,
            "state": self.state,
            "acknowledged": self.acknowledged,
            "verified": self.verified,
            "detail": self.detail,
        }


@dataclass(slots=True)
class WorkflowResult:
    workflow: str
    mission_id: uuid.UUID
    mission_state: MissionState
    results: list[DroneActionResult] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    detail: str | None = None
    #: Final journal state of the execution, when one was recorded.
    execution_state: str | None = None

    @property
    def all_ok(self) -> bool:
        return bool(self.results) and all(r.ok for r in self.results)

    @property
    def any_ok(self) -> bool:
        return any(r.ok for r in self.results)

    def as_dict(self) -> dict[str, Any]:
        return {
            "workflow": self.workflow,
            "mission_id": str(self.mission_id),
            "mission_state": str(self.mission_state),
            "all_succeeded": self.all_ok,
            "results": [r.as_dict() for r in self.results],
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "detail": self.detail,
        }


@dataclass(slots=True)
class _StartContext:
    session: AsyncSession
    mission: Mission
    principal: TokenPrincipal
    request_id: str | None
    execution: Any | None
    run: str
    uncertain: bool = False


@dataclass(slots=True)
class _Order:
    #: The result for each of these aircraft, each ordered once.
    everyone: Callable[[list[str]], Awaitable[list[DroneActionResult]]]
    #: The order met a mission start that had armed nothing yet, and it ended there.
    stopped_on_ground: bool


_STOPPED_ON_GROUND = "The start was stopped on the ground; nothing was armed"


class MissionManager:
    def __init__(
        self,
        fleet: FleetManager,
        commands: CommandService,
        preflight: PreflightService,
        geofence: GeofenceService,
        safety: SafetyEngine,
        events: EventService,
        bus: EventBus,
        settings: Settings,
    ) -> None:
        self._fleet = fleet
        self._commands = commands
        self._preflight = preflight
        self._geofence = geofence
        self._safety = safety
        self._events = events
        self._bus = bus
        self._settings = settings
        #: One workflow at a time per mission -- a second ABORT while the first
        #: is running joins the first rather than starting a rival one.
        self._locks: dict[str, asyncio.Lock] = {}
        #: Per mission: the aircraft that were flying their plan (AUTO) when
        #: the mission was paused. Resume sends AUTO only to them -- ArduPilot
        #: refuses AUTO on an aircraft with no mission (e.g. the delivery
        #: aircraft holding on station), and that refusal is not a failure.
        self._paused_from_plan: dict[str, list[str]] = {}
        self._active_workflows: dict[str, str] = {}
        #: Per mission: set while an Abort or Recall waits for, or holds, the
        #: lock. The workflow it waits for stops waiting and sends nothing more.
        self._stops: dict[str, OperatorStop] = {}
        #: Per mission: the one aircraft the running workflow commands (a
        #: launch, a new plan, a kit release). The others need not wait for it.
        self._working_on: dict[str, str] = {}
        #: Stage 1A: the one owner of the shared launch area. Separation
        #: distances come from the delivery settings and are UNVALIDATED.
        separation = getattr(settings, "delivery_flight", None) or DeliveryFlightConfig()
        self._launch_cfg = getattr(settings, "launch_area", None) or LaunchAreaConfig()
        self.launch_area: LaunchArea | None = LaunchArea(
            fleet, Geometry(separation.horizontal_separation_m,
                            separation.vertical_separation_m),
            events=events, bus=bus, request_ttl_s=self._launch_cfg.request_ttl_s)
        #: Bound after construction (the search manager is built later).
        #: Without it, start stops at takeoff as it did before.
        self._search: Any | None = None
        #: Stage D3 orchestrator, set by the container. When present, start
        #: creates and assigns the mission's search tasks (through D2) after
        #: the execution gate and preflight passed, before any plan upload.
        self.orchestrator: Any | None = None
        #: Durable execution journal (D3 remediation), set by the container.
        self.journal: Any | None = None

    def bind_search(self, search: Any) -> None:
        self._search = search

    def _lock(self, mission_id: uuid.UUID) -> asyncio.Lock:
        return self._locks.setdefault(str(mission_id), asyncio.Lock())

    def _stop(self, mission_id: uuid.UUID) -> OperatorStop:
        return self._stops.setdefault(str(mission_id), OperatorStop())

    def _refuse_if_ordered(self, mission_id: uuid.UUID) -> None:
        """Queued ahead of an Abort or Recall is not a right to go first."""
        if self._stop(mission_id).ordered:
            raise ConflictError("The operator ordered Abort/Recall; nothing else is sent",
                                code="OPERATOR_ORDER_PENDING")

    @contextlib.asynccontextmanager
    async def _only(self, mission_id: uuid.UUID, drone_id: str) -> AsyncIterator[None]:
        self._working_on[str(mission_id)] = drone_id
        try:
            yield
        finally:
            self._working_on.pop(str(mission_id), None)

    @contextlib.asynccontextmanager
    async def _operator_order(
        self, session: AsyncSession, mission: Mission,
        act: Callable[[Any, str], Awaitable[DroneActionResult]], *, only_active: bool,
    ) -> AsyncIterator[_Order]:
        """An Abort or Recall takes over the mission.

        The workflow in the way is told to stop. If it is busy with a single
        aircraft, every other one gets the order now, without waiting for it.
        Yields holding the mission's lock.
        """
        # Not the row itself: it is read again below while these run.
        ref = SimpleNamespace(id=mission.id)
        lock, stop = self._lock(mission.id), self._stop(mission.id)
        stop.begin()
        ahead: dict[str, asyncio.Task[DroneActionResult]] = {}
        try:
            waited = lock.locked()
            busy = self._working_on.get(str(mission.id))
            if busy is not None and (
                    not only_active or mission.state in MISSION_ACTIVE_STATES):
                ahead = {d: asyncio.create_task(act(ref, d))
                         for d in await self.mission_drone_ids(session, mission.id)
                         if d != busy}
            async with lock:
                if waited:  # what was read before may have changed meanwhile
                    await session.refresh(mission)

                async def everyone(drone_ids: list[str]) -> list[DroneActionResult]:
                    return list(await asyncio.gather(*(
                        ahead[d] if d in ahead else act(ref, d) for d in drone_ids)))

                yield _Order(everyone, stopped_on_ground=(
                    waited and mission.state is MissionState.READY))
        finally:
            if ahead:  # an order given is seen through, whatever failed above
                await asyncio.gather(*ahead.values(), return_exceptions=True)
            stop.end()

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    async def create(
        self,
        session: AsyncSession,
        *,
        name: str,
        principal: TokenPrincipal,
        description: str | None = None,
        launch_point: tuple[float, float] | None = None,
        launch_altitude_amsl_m: float | None = None,
        search_area: list[tuple[float, float]] | None = None,
        search_altitude_m: float | None = None,
        delivery_altitude_m: float | None = None,
        max_duration_s: int | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> Mission:
        mission = Mission(
            name=name,
            description=description,
            state=MissionState.DRAFT,
            created_by=principal.operator_id,
            launch_point=(
                from_shape(Point(launch_point[1], launch_point[0]), srid=4326)
                if launch_point
                else None
            ),
            launch_altitude_amsl_m=launch_altitude_amsl_m,
            search_area=(
                from_shape(
                    ShapelyPolygon([(lon, lat) for lat, lon in search_area]), srid=4326
                )
                if search_area and len(search_area) >= 3
                else None
            ),
            search_altitude_m=search_altitude_m,
            delivery_altitude_m=delivery_altitude_m,
            max_duration_s=max_duration_s or self._settings.safety.mission_max_duration_s,
            state_changed_at=datetime.now(UTC),
            parameters=parameters or {},
        )
        session.add(mission)
        await session.flush()
        await self._events.record(
            event_type="MISSION_CREATED",
            message=f"Mission {name} created",
            mission_id=mission.id,
            operator_id=principal.operator_id,
            session=session,
            data={"name": name},
        )
        logger.info("mission_created", mission_id=str(mission.id), name=name)
        return mission

    async def get(self, session: AsyncSession, mission_id: uuid.UUID) -> Mission:
        mission = await session.get(Mission, mission_id)
        if mission is None:
            raise MissionNotFoundError(
                f"Mission {mission_id} does not exist", details={"mission_id": str(mission_id)}
            )
        return mission

    async def list_missions(
        self, session: AsyncSession, limit: int = 50, offset: int = 0
    ) -> list[Mission]:
        result = await session.execute(
            select(Mission)
            .order_by(Mission.created_at.desc())
            .limit(min(limit, 200))
            .offset(max(offset, 0))
        )
        return list(result.scalars().all())

    async def active_mission(self, session: AsyncSession) -> Mission | None:
        result = await session.execute(
            select(Mission)
            .where(Mission.state.in_(list(MISSION_ACTIVE_STATES)))
            .order_by(Mission.started_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def assign_drones(
        self, session: AsyncSession, mission: Mission, drone_ids: list[str]
    ) -> list[MissionDroneAssignment]:
        assignments: list[MissionDroneAssignment] = []
        existing = await session.execute(
            select(MissionDroneAssignment).where(
                MissionDroneAssignment.mission_id == mission.id
            )
        )
        known = {a.drone_uuid for a in existing.scalars().all()}

        for drone_id in drone_ids:
            drone_uuid = self._fleet.require_drone_uuid(drone_id)
            if drone_uuid in known:
                continue
            state = self._fleet.state(drone_id)
            assignment = MissionDroneAssignment(
                mission_id=mission.id,
                drone_uuid=drone_uuid,
                assigned_role=str(state.role),
            )
            session.add(assignment)
            assignments.append(assignment)
            self._fleet.assign_mission(drone_id, str(mission.id))
        await session.flush()
        logger.info("mission_drones_assigned", mission_id=str(mission.id), drones=drone_ids)
        return assignments

    async def mission_drone_ids(
        self, session: AsyncSession, mission_id: uuid.UUID
    ) -> list[str]:
        result = await session.execute(
            select(MissionDroneAssignment.drone_uuid).where(
                MissionDroneAssignment.mission_id == mission_id,
                MissionDroneAssignment.released_at.is_(None),
            )
        )
        ids: list[str] = []
        for (drone_uuid,) in result.all():
            drone_id = self._fleet.drone_id_for_uuid(drone_uuid)
            if drone_id:
                ids.append(drone_id)
        return ids

    # ------------------------------------------------------------------
    # state machine
    # ------------------------------------------------------------------
    async def transition(
        self,
        session: AsyncSession,
        mission: Mission,
        to_state: MissionState,
        *,
        reason: str | None = None,
        operator_id: uuid.UUID | None = None,
        data: dict[str, Any] | None = None,
    ) -> Mission:
        """Apply a validated state transition.

        Illegal transitions raise. There is no force parameter: a mission that
        has COMPLETED cannot be pushed back into TAKEOFF.
        """
        current = mission.state
        allowed = MISSION_TRANSITIONS.get(current, frozenset())
        if to_state not in allowed:
            raise InvalidStateTransitionError("Mission", str(current), str(to_state))

        mission.state = to_state
        mission.state_changed_at = datetime.now(UTC)

        if to_state is MissionState.ARMING and mission.started_at is None:
            mission.started_at = datetime.now(UTC)
            self._safety.track_mission(
                str(mission.id),
                mission.started_at,
                mission.max_duration_s or self._settings.safety.mission_max_duration_s,
            )
        if to_state in (
            MissionState.COMPLETED,
            MissionState.ABORTED,
            MissionState.PARTIAL_ABORT_FAILURE,
            MissionState.FAILED,
        ):
            mission.ended_at = datetime.now(UTC)
            self._safety.untrack_mission(str(mission.id))
            self._fleet.release_mission(str(mission.id))
            self._geofence.clear_mission(mission.id)
        if to_state is MissionState.ABORTED and reason:
            mission.abort_reason = reason[:255]
        if to_state is MissionState.FAILED and reason:
            mission.failure_reason = reason[:255]

        await session.flush()
        await self._events.record(
            event_type="MISSION_STATE_CHANGED",
            message=f"Mission {current} -> {to_state}" + (f": {reason}" if reason else ""),
            severity=(
                AlertSeverity.CRITICAL
                if to_state
                in (MissionState.EMERGENCY, MissionState.FAILED,
                    MissionState.PARTIAL_ABORT_FAILURE)
                else AlertSeverity.INFO
            ),
            mission_id=mission.id,
            operator_id=operator_id,
            session=session,
            data={"from_state": str(current), "to_state": str(to_state),
                  "reason": reason, **(data or {})},
        )
        self._bus.emit(
            EventType.MISSION_STATE_CHANGED,
            mission_id=str(mission.id),
            payload={
                "from_state": str(current),
                "to_state": str(to_state),
                "reason": reason,
                "mission_name": mission.name,
                **(data or {}),
            },
        )
        logger.info(
            "mission_state_changed",
            mission_id=str(mission.id),
            from_state=str(current),
            to_state=str(to_state),
            reason=reason,
        )
        return mission

    # ------------------------------------------------------------------
    # preflight
    # ------------------------------------------------------------------
    async def run_preflight(
        self, session: AsyncSession, mission: Mission
    ) -> PreflightReport:
        await self._geofence.load_for_mission(session, mission.id)
        drone_ids = await self.mission_drone_ids(session, mission.id)
        report = await self._preflight.run(session, mission, drone_ids)
        await self._events.record(
            event_type="PREFLIGHT_RUN",
            message=(
                "Preflight passed"
                if report.ready
                else f"Preflight blocked: {len(report.blockers)} FAIL or UNKNOWN check(s)"
            ),
            severity=AlertSeverity.INFO if report.ready else AlertSeverity.WARNING,
            mission_id=mission.id,
            session=session,
            data=report.as_dict(),
        )
        return report

    # ------------------------------------------------------------------
    # start
    # ------------------------------------------------------------------
    async def start(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None = None,
    ) -> tuple[WorkflowResult, PreflightReport]:
        """Preflight, then upload, arm and take off the assigned aircraft.

        Durable execution protocol (D3 remediation): no aircraft command is
        ever sent inside an uncommitted transaction.

        1. Gate, preflight, PRECHECK, orchestration (tasks assigned through
           D2) and the execution record are committed *before* anything is
           sent.
        2. Every command phase persists its intent (journal rows DISPATCHING),
           commits, sends, then persists the outcomes and commits. A failure
           to persist an outcome raises ``ExecutionStateUncertainError`` and
           leaves the rows DISPATCHING: never reported as rolled back.
        3. The mission advances only after the acknowledgements it depends on
           are persisted.

        If any aircraft fails to arm or take off, the mission does not proceed
        to SEARCHING -- it is left in a state the operator must resolve, with
        the per-aircraft detail attached.
        """
        self._commands.require_execution_authorization(CommandType.START_MISSION, mission.id)
        stop = self._stop(mission.id)
        async with self._lock(mission.id):
            self._refuse_if_ordered(mission.id)
            if self.journal is not None:
                # Another process may be starting the same mission: lock the
                # row and re-read it, so its state is never decided from a
                # stale copy (no lost update), then refuse while a start is
                # active or an earlier one is still UNCERTAIN.
                await session.execute(
                    select(Mission).where(Mission.id == mission.id).with_for_update()
                    .execution_options(populate_existing=True))
                if await self.journal.active(session, mission.id):
                    raise ConflictError("A start of this mission is already being executed",
                                        code="EXECUTION_IN_PROGRESS")
                if await self.journal.uncertain(session, mission.id):
                    raise ConflictError(
                        "An earlier start of this mission has commands with unknown outcome; "
                        "it must be reconciled (Abort/Recall) before another start",
                        code="EXECUTION_UNCERTAIN")
            report = await self.run_preflight(session, mission)
            if mission.state is MissionState.DRAFT:
                await self.transition(session, mission, MissionState.READY,
                                      operator_id=principal.operator_id)
            if mission.state is MissionState.READY:
                await self.transition(session, mission, MissionState.PRECHECK,
                                      operator_id=principal.operator_id)

            if not report.ready:
                await self.transition(
                    session, mission, MissionState.READY,
                    reason="preflight failed", operator_id=principal.operator_id,
                )
                raise PreflightFailedError(
                    "Mission start blocked by preflight",
                    details=report.as_dict(),
                )

            # Execution gate and preflight passed; the mission is in PRECHECK.
            if self.orchestrator is not None:
                await self.orchestrator.prepare_execution(session, mission)

            drone_ids = await self.mission_drone_ids(session, mission.id)
            execution = (await self.journal.begin(session, mission.id, principal.operator_id)
                         if self.journal is not None else None)
            run = execution.run_token if execution is not None else uuid.uuid4().hex
            result = WorkflowResult(
                workflow="MISSION_START",
                mission_id=mission.id,
                mission_state=mission.state,
            )
            ctx = _StartContext(session, mission, principal, request_id, execution, run)

            # Everything to send on the ground is computed from committed-to-be
            # state before the first checkpoint.
            fence_specs = self._geofence.upload_specs(mission.id)
            prepared = await self._prepare_search_plans(session, mission, drone_ids)
            # Every aircraft gets the fence; only those with search work (and
            # any that are not delivery aircraft) take off. A delivery aircraft
            # waits on its pad, disarmed, until it is given a delivery: no
            # battery spent hovering, the launch area clear for the scouts.
            launching = self._launched_at_start(drone_ids, prepared)
            on_ground = [d for d in drone_ids if d not in launching]

            # --- on the ground: fence and plans must be accepted first -------
            fence_ok = True
            if fence_specs:
                outcomes = await self._dispatch(ctx, "GEOFENCE_UPLOAD", [
                    (d, CommandType.UPLOAD_GEOFENCE, {"polygons": fence_specs},
                     f"{mission.id}:{run}:{CommandType.UPLOAD_GEOFENCE}:{d}")
                    for d in drone_ids])
                result.results.extend(outcomes)
                fence_ok = all(o.accepted for o in outcomes)
            plans: list[tuple[Any, str]] | None = []
            if fence_ok and prepared and not stop.ordered:
                outcomes = await self._dispatch(ctx, "PLAN_UPLOAD", [
                    # M-4: every orchestrated plan ends with a return home.
                    (d, CommandType.UPLOAD_MISSION, {"items": items, "return_to_launch": True},
                     f"{mission.id}:{run}:upload-plan:{d}")
                    for _, d, items in prepared])
                result.results.extend(outcomes)
                if all(o.accepted for o in outcomes):
                    for (sector, _, items), _o in zip(prepared, outcomes, strict=True):
                        await self._search.record_upload(session, sector, len(items))
                    plans = [(sector, d) for sector, d, _ in prepared]
                else:
                    plans = None
            if not fence_ok or plans is None or stop.ordered:
                refused = [
                    f"{r.drone_id} {r.requested}" for r in result.results if not r.accepted
                ]
                reason = (
                    "operator ordered Abort/Recall" if stop.ordered
                    else "geofence not accepted" if not fence_ok
                    else "search plan not accepted"
                )
                await self.transition(
                    session, mission, MissionState.READY,
                    reason=f"start stopped on the ground: {reason}",
                    operator_id=principal.operator_id,
                )
                if self.orchestrator is not None:
                    await self.orchestrator.release_after_ground_stop(session, mission, reason)
                result.mission_state = mission.state
                result.detail = (
                    f"Start stopped before arming: {reason}. Nothing was armed."
                    if stop.ordered else
                    f"Start stopped before arming: {reason} by "
                    f"{', '.join(refused) or 'an aircraft'}. Nothing was armed."
                )
                return await self._finish(ctx, result, report, ExecutionState.STOPPED)

            # --- Stage 1A: one aircraft at a time through the launch area -----
            # Each takes its turn (the area shown clear), arms, takes off, and
            # only once its TAKEOFF is verified at height is the area released;
            # a scout then starts its plan at once and flies out, so the next
            # one does not climb beside it. ARM goes immediately before each
            # TAKEOFF: ArduPilot disarms an aircraft left armed on the ground
            # (DISARM_DELAY), so arming all of them first and taking turns
            # would not work. Order: longest plan first (``_launch_order``).
            order = self._launch_order(launching, prepared)
            plan_of = {d: sector for sector, d in (plans or [])}
            launched: list[str] = []
            not_launched: dict[str, str] = {}
            started: list[str] = []
            not_started: list[str] = []
            unverified: list[str] = []
            takeoff_failed: list[str] = []
            climb_to = (float(mission.search_altitude_m)
                        if mission.search_altitude_m is not None else None)
            holding: str | None = None
            try:
                for drone_id in order:
                    first = not launched and mission.state is MissionState.PRECHECK
                    grant = await self._await_launch_turn(mission, drone_id, drone_ids,
                                                          climb_to, stop)
                    if not grant.granted:
                        if first:
                            reason = ("operator ordered Abort/Recall" if stop.ordered
                                      else f"launch area not clear for {drone_id}: "
                                           f"{grant.reason}")
                            await self.transition(
                                session, mission, MissionState.READY,
                                reason=f"start stopped on the ground: {reason}"[:250],
                                operator_id=principal.operator_id)
                            if self.orchestrator is not None:
                                await self.orchestrator.release_after_ground_stop(
                                    session, mission, reason)
                            result.mission_state = mission.state
                            result.detail = (f"Start stopped before arming: {reason}. "
                                             "Nothing was armed.")
                            return await self._finish(ctx, result, report,
                                                      ExecutionState.STOPPED)
                        for rest in order[order.index(drone_id):]:
                            not_launched[rest] = grant.reason
                        break
                    holding = drone_id
                    if first:
                        await self.transition(session, mission, MissionState.ARMING,
                                              operator_id=principal.operator_id)
                    arm = await self._dispatch(ctx, "ARM", [
                        (drone_id, CommandType.ARM, None,
                         f"{mission.id}:{run}:{CommandType.ARM}:{drone_id}")])
                    result.results.extend(arm)
                    if not all(r.ok for r in arm) or stop.ordered:
                        armed = all(r.ok for r in arm)
                        await self._disarm_after_failed_start(ctx, [drone_id])
                        await self._settle_launch_hold(
                            drone_id, "Abort/Recall before its takeoff" if armed
                            else "arming failed")
                        holding = None
                        if first and not armed:
                            await self.transition(
                                session, mission, MissionState.FAILED,
                                reason=f"arming failed for {drone_id}",
                                operator_id=principal.operator_id)
                            result.mission_state = mission.state
                            result.detail = f"Arming failed for {drone_id}"
                            return await self._finish(ctx, result, report,
                                                      ExecutionState.FAILED)
                        if first:  # nobody leaves the ground after the order
                            result.mission_state = mission.state
                            result.detail = ("Operator ordered Abort/Recall before takeoff; "
                                             "nothing took off")
                            return await self._finish(ctx, result, report,
                                                      ExecutionState.STOPPED)
                        not_launched[drone_id] = ("operator ordered Abort/Recall" if armed
                                                  else "arming failed")
                        for rest in order[order.index(drone_id) + 1:]:
                            not_launched[rest] = "not tried after the previous aircraft"
                        break
                    if mission.state is MissionState.ARMING:
                        await self.transition(session, mission, MissionState.TAKEOFF,
                                              operator_id=principal.operator_id)
                    if self.launch_area is not None:
                        await self.launch_area.taking_off(drone_id)
                    takeoff = await self._dispatch(ctx, "TAKEOFF", [
                        (drone_id, CommandType.TAKEOFF, {"altitude_m": climb_to},
                         f"{mission.id}:{run}:{CommandType.TAKEOFF}:{drone_id}")])
                    result.results.extend(takeoff)
                    launched.append(drone_id)
                    if not all(r.ok for r in takeoff):
                        await self._settle_launch_hold(
                            drone_id, "Abort/Recall during its takeoff" if stop.ordered
                            else "takeoff not confirmed at the commanded height")
                        holding = None
                        takeoff_failed.append(drone_id)
                        for rest in order[order.index(drone_id) + 1:]:
                            not_launched[rest] = f"{drone_id}'s takeoff was not confirmed"
                        break
                    if self.launch_area is not None:
                        await self.launch_area.climbed(
                            drone_id, {"detail": takeoff[0].detail})
                    holding = None
                    if stop.ordered:
                        break
                    # In the air: start its sector now, so it leaves the area.
                    if drone_id in plan_of:
                        s, n, u = await self._start_search(
                            ctx, [(plan_of[drone_id], drone_id)], result)
                        started += s
                        not_started += n
                        unverified += u
            finally:
                if holding is not None:  # left by an exception: never freed on that
                    await self._settle_launch_hold(holding, "the start ended unexpectedly")

            if takeoff_failed:
                result.detail = (
                    "Operator ordered Abort/Recall during the takeoff" if stop.ordered else
                    f"Takeoff not confirmed for {', '.join(takeoff_failed)}; "
                    f"mission held in TAKEOFF for operator decision"
                )
                logger.error("mission_takeoff_incomplete", mission_id=str(mission.id),
                             failed=takeoff_failed)
                result.mission_state = mission.state
                return await self._finish(ctx, result, report, ExecutionState.STOPPED)

            if stop.ordered:
                result.detail = ("Operator ordered Abort/Recall during the launch; "
                                 f"launched: {', '.join(launched) or 'none'}")
                result.mission_state = mission.state
                return await self._finish(ctx, result, report, ExecutionState.STOPPED)
            unknown = (
                f"; the plan on {', '.join(unverified)} could not be read back as the one "
                "sent -- treat it as unknown and Abort/Recall if the aircraft is not where "
                "it should be"
            ) if unverified else ""
            if plans and not started and unverified and not not_started:
                result.detail = (
                    "Airborne and flying, but no scout's plan was confirmed as the one sent"
                    f"{unknown}. Mission held in TAKEOFF for operator decision"
                )
                logger.error("mission_search_unverified", mission_id=str(mission.id),
                             unverified=unverified)
                result.mission_state = mission.state
                return await self._finish(ctx, result, report, ExecutionState.STOPPED)
            if plans and not started:
                result.detail = (
                    "Airborne, but ArduPilot did not confirm a search mission on any scout "
                    f"({', '.join(not_started)}){unknown}; mission held in TAKEOFF for "
                    "operator decision"
                )
                logger.error("mission_search_not_started", mission_id=str(mission.id),
                             failed=not_started)
                result.mission_state = mission.state
                return await self._finish(ctx, result, report, ExecutionState.STOPPED)

            await self.transition(session, mission, MissionState.SEARCHING,
                                  operator_id=principal.operator_id,
                                  data={"searching": started, "not_started": not_started,
                                        "plan_unverified": unverified,
                                        "on_ground_until_tasked": on_ground,
                                        "launch_order": order,
                                        "not_launched": not_launched})
            if not_started or unverified:
                parts = [f"Searching with {', '.join(started)}"]
                if not_started:
                    parts.append(f"search NOT confirmed for {', '.join(not_started)} "
                                 "(airborne, holding)")
                result.detail = "; ".join(parts) + unknown + ". Operator decision needed."
            elif plans:
                result.detail = (
                    f"Searching with {', '.join(started)}; each plan on the aircraft read "
                    "back and matched"
                )
            else:
                result.detail = (
                    "Airborne. No sector plan was started automatically; start sectors "
                    "from Live Ops."
                )
            if on_ground:
                result.detail += (f"; {', '.join(on_ground)} on the ground until given "
                                  "work")
            if not_launched:
                result.detail += "; NOT launched: " + "; ".join(
                    f"{d} ({why})" for d, why in not_launched.items())
            result.mission_state = mission.state
            return await self._finish(ctx, result, report, ExecutionState.COMPLETED)

    # ------------------------------------------------------------------
    # Stage D4: in-flight dispatch of re-allocated work
    # ------------------------------------------------------------------
    async def dispatch_task_plan(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        drone_id: str,
        items: list[Any],
        *,
        launch: bool,
        evidence: dict[str, Any],
        takeoff_altitude_m: float | None = None,
        before_send: Any | None = None,
        on_started: Any | None = None,
        launch_purpose: str = "SEARCH",
    ) -> WorkflowResult:
        """Send one aircraft its (combined) search plan while the mission flies.

        Called only by the orchestrator for work D2 committed. Same durable
        protocol as ``start``: the execution gate first (raises; nothing is
        recorded or sent), then a journal execution whose intent is committed
        before each command phase and whose outcomes are committed after it.
        ``launch``: the aircraft is on the ground -- UPLOAD, ARM, TAKEOFF,
        START; otherwise UPLOAD, START. The mission state is not changed.
        ``takeoff_altitude_m``: where the takeoff ends; the search altitude
        if not given.
        ``before_send(execution)`` runs inside the first durable checkpoint
        (the orchestrator marks its tasks SENDING there).
        ``on_started(execution)`` runs after START was acknowledged and before
        the journal's COMPLETED is committed, in the *same* commit (the
        orchestrator records ACKNOWLEDGED there): the two never disagree.
        The plan's fingerprint and length are stored with the execution
        before anything is sent.
        Stage 1A: a launch first needs the launch area (``launch_purpose`` is
        its place in the queue). Not clear: ``LaunchAreaWait`` before anything
        is recorded or sent -- the caller waits and asks again. Granted: the
        reservation ends only on a verified climb, or once the aircraft is
        seen disarmed on the ground again.
        """
        self._commands.require_execution_authorization(CommandType.UPLOAD_MISSION, mission.id)
        if self.journal is None:
            raise ConflictError("In-flight dispatch needs the execution journal",
                                code="EXECUTION_JOURNAL_REQUIRED")
        async with self._lock(mission.id), self._only(mission.id, drone_id):
            self._refuse_if_ordered(mission.id)
            await self._lock_searching(session, mission.id)
            if await self.journal.active(session, mission.id):
                raise ConflictError("Another execution of this mission is in progress",
                                    code="EXECUTION_IN_PROGRESS")
            if await self.journal.uncertain(session, mission.id, drone_id=drone_id):
                raise ConflictError(
                    f"An earlier execution for {drone_id} (or the mission start) has "
                    "commands with unknown outcome", code="EXECUTION_UNCERTAIN")
            height = takeoff_altitude_m or mission.search_altitude_m
            climb_to = float(height) if height is not None else None
            granted = False
            if launch:
                if self.launch_area is None:
                    raise LaunchAreaWait("no launch-area owner is configured")
                grant = await self.launch_area.request(
                    drone_id, await self.mission_drone_ids(session, mission.id),
                    purpose=Purpose(launch_purpose), climb_to_m=climb_to,
                    mission_id=str(mission.id))
                if not grant.granted:
                    raise LaunchAreaWait(grant.reason)
                granted = True
            try:
                return await self._dispatch_plan(
                    session, mission, principal, drone_id, items, launch=launch,
                    evidence=evidence, climb_to=climb_to, before_send=before_send,
                    on_started=on_started)
            finally:
                # Any way out but a verified climb: held until shown clear.
                if granted:
                    await self._settle_launch_hold(
                        drone_id, "the launch ended before its climb was verified")

    async def _dispatch_plan(
        self, session: AsyncSession, mission: Mission, principal: TokenPrincipal,
        drone_id: str, items: list[Any], *, launch: bool, evidence: dict[str, Any],
        climb_to: float | None, before_send: Any | None, on_started: Any | None,
    ) -> WorkflowResult:
        """``dispatch_task_plan`` once the locks and the launch area are held."""
        execution = await self.journal.begin(
            session, mission.id, principal.operator_id,
            evidence={**evidence, "kind": "DISPATCH", "drone_id": drone_id,
                      "plan_total": len(items),
                      "plan_fingerprint": plan_fingerprint(items),
                      "return_to_launch": True})
        if before_send is not None:
            await before_send(execution)
        run = execution.run_token
        ctx = _StartContext(session, mission, principal, None, execution, run)
        result = WorkflowResult(workflow="TASK_DISPATCH", mission_id=mission.id,
                                mission_state=mission.state)
        key = f"{mission.id}:{run}:dispatch"
        stop = self._stop(mission.id)

        upload = await self._dispatch(ctx, "DISPATCH_UPLOAD", [
            (drone_id, CommandType.UPLOAD_MISSION,
             # M-4: the plan ends with a return home, so an aircraft whose
             # work runs out is never left holding in the air; work that
             # arrives later replaces the plan through this same path.
             {"items": items, "return_to_launch": True},
             f"{key}:upload:{drone_id}")])
        result.results.extend(upload)
        if not all(o.accepted for o in upload):
            result.detail = f"plan not accepted by {drone_id}; nothing else was sent"
            return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                       ExecutionState.STOPPED))[0]
        if stop.ordered:
            result.detail = f"operator ordered Abort/Recall; {drone_id} was not sent on"
            return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                       ExecutionState.STOPPED))[0]
        if launch:
            arm = await self._dispatch(ctx, "DISPATCH_ARM", [
                (drone_id, CommandType.ARM, None, f"{key}:arm:{drone_id}")])
            result.results.extend(arm)
            if not all(o.ok for o in arm) or stop.ordered:
                await self._disarm_after_failed_start(ctx, [drone_id])
                result.detail = (
                    f"operator ordered Abort/Recall before {drone_id} took off"
                    if all(o.ok for o in arm)
                    else f"{drone_id} did not arm; it stays on the ground")
                return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                           ExecutionState.FAILED))[0]
            if self.launch_area is not None:
                await self.launch_area.taking_off(drone_id)
            takeoff = await self._dispatch(ctx, "DISPATCH_TAKEOFF", [
                (drone_id, CommandType.TAKEOFF, {"altitude_m": climb_to},
                 f"{key}:takeoff:{drone_id}")])
            result.results.extend(takeoff)
            if all(o.ok for o in takeoff) and self.launch_area is not None:
                await self.launch_area.climbed(
                    drone_id, {"detail": takeoff[0].detail})
            if not all(o.ok for o in takeoff) or stop.ordered:
                result.detail = (
                    f"operator ordered Abort/Recall during the launch of {drone_id}"
                    if stop.ordered
                    else f"takeoff of {drone_id} not confirmed; operator decision")
                return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                           ExecutionState.STOPPED))[0]
        start = await self._dispatch(ctx, "DISPATCH_START", [
            (drone_id, CommandType.START_MISSION, None, f"{key}:start:{drone_id}")])
        result.results.extend(start)
        if not all(o.ok for o in start):
            result.detail = f"{drone_id} did not confirm the plan started"
            return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                       ExecutionState.STOPPED))[0]
        result.detail = f"{drone_id} accepted and started the plan ({len(items)} items)"
        # M-3: the plan identity, read back after the start. Anything but a
        # match leaves the dispatch UNCERTAIN (never ACKNOWLEDGED): the
        # aircraft may be flying a plan this GCS did not send.
        check = await self._read_plan_back(mission.id, drone_id)
        if not getattr(check, "success", False):
            ctx.uncertain = True
            result.detail = (
                f"{drone_id} started a plan, but it could not be confirmed as the one "
                f"sent ({getattr(check, 'detail', None) or 'no read-back'}); treat it as "
                "unknown -- Abort/Recall if the aircraft is not where it should be")
        else:
            result.detail += "; plan on the aircraft read back and matched"
        if on_started is not None and not ctx.uncertain:
            await on_started(execution)  # committed together with COMPLETED
        return (await self._finish(ctx, result, None,  # type: ignore[arg-type]
                                   ExecutionState.COMPLETED))[0]

    async def release_payload(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        drone_id: str,
        window: dict[str, float],
        *,
        evidence: dict[str, Any],
        before_send: Any,
        on_outcome: Any,
    ) -> ExecutionStepState:
        """Open one aircraft's gripper, once (Stage F3).

        Called only by the orchestrator for a delivery holding at its drop
        point. Same durable protocol as a dispatch: the execution gate first
        (raises; nothing is recorded or sent), the intent committed before the
        command, the outcome after it. ``before_send(execution)`` runs in the
        first checkpoint and may raise to call the release off.
        ``on_outcome(step_state, detail)`` runs in the same commit as the
        journal's final state. The command is never repeated here.
        """
        self._commands.require_execution_authorization(CommandType.RELEASE_PAYLOAD, mission.id)
        if self.journal is None:
            raise ConflictError("A release needs the execution journal",
                                code="EXECUTION_JOURNAL_REQUIRED")
        async with self._lock(mission.id), self._only(mission.id, drone_id):
            self._refuse_if_ordered(mission.id)
            await self._lock_searching(session, mission.id)
            if await self.journal.active(session, mission.id):
                raise ConflictError("Another execution of this mission is in progress",
                                    code="EXECUTION_IN_PROGRESS")
            if await self.journal.uncertain(session, mission.id, drone_id=drone_id):
                raise ConflictError(
                    f"An earlier execution for {drone_id} (or the mission start) has "
                    "commands with unknown outcome", code="EXECUTION_UNCERTAIN")
            execution = await self.journal.begin(
                session, mission.id, principal.operator_id,
                evidence={**evidence, "kind": "RELEASE", "drone_id": drone_id})
            await before_send(execution)
            ctx = _StartContext(session, mission, principal, None, execution,
                                execution.run_token)
            [sent] = await self._dispatch(ctx, "RELEASE", [
                (drone_id, CommandType.RELEASE_PAYLOAD, {"release_window": window},
                 f"{mission.id}:{execution.run_token}:release:{drone_id}")])
            outcome = classify(sent)
            result = WorkflowResult(workflow="KIT_RELEASE", mission_id=mission.id,
                                    mission_state=mission.state, results=[sent])
            result.detail = f"kit release on {drone_id}: {outcome}" + (
                f" ({sent.detail})" if sent.detail else "")
            await on_outcome(outcome, sent.detail)
            await self._finish(ctx, result, None,  # type: ignore[arg-type]
                               ExecutionState.COMPLETED
                               if outcome is ExecutionStepState.ACKNOWLEDGED
                               else ExecutionState.STOPPED)
            return outcome

    async def _lock_searching(self, session: AsyncSession, mission_id: uuid.UUID) -> None:
        """Lock the mission's row, as it is now. The caller decided on an
        earlier reading: an Abort, Recall or pause since then stops it here,
        before anything is recorded or sent."""
        current = (await session.execute(
            select(Mission).where(Mission.id == mission_id).with_for_update()
            .execution_options(populate_existing=True))).scalars().one()
        if current.state is not MissionState.SEARCHING:
            raise ConflictError(f"The mission is {current.state}, no longer searching",
                                code="MISSION_NOT_SEARCHING")

    # ------------------------------------------------------------------
    # durable dispatch
    # ------------------------------------------------------------------
    async def _checkpoint(self, session: AsyncSession) -> None:
        """Commit: makes intent durable and releases every row lock."""
        await session.commit()

    async def _dispatch(
        self,
        ctx: _StartContext,
        phase: str,
        calls: list[tuple[str, CommandType, dict[str, Any] | None, str]],
    ) -> list[DroneActionResult]:
        """Persist intent, commit, send, persist outcomes, commit."""
        if not calls:
            return []
        # Plain values: after a rollback the ORM objects are expired and must
        # not be touched (that would raise and hide the uncertain outcome).
        mission_id = str(ctx.mission.id)
        execution_id = str(ctx.execution.id) if ctx.execution is not None else None
        rows = None
        if self.journal is not None and ctx.execution is not None:
            rows = await self.journal.dispatching(ctx.session, ctx.execution, [
                StepSpec(phase, d, str(c), k) for d, c, _, k in calls])
        await self._checkpoint(ctx.session)  # nothing has been sent yet
        results = list(await asyncio.gather(*(
            self._execute_one(d, c, ctx.mission, ctx.principal, ctx.request_id,
                              parameters=p, idempotency_key=k,
                              stop=self._stop(ctx.mission.id))
            for d, c, p, k in calls)))
        try:
            if rows is not None:
                states = await self.journal.record(ctx.session, rows, results)
                ctx.uncertain |= ExecutionStepState.UNCERTAIN in states
            await self._checkpoint(ctx.session)
        except Exception as exc:
            logger.critical("execution_outcome_not_persisted", mission_id=mission_id,
                            phase=phase, error=str(exc), error_type=type(exc).__name__)
            with contextlib.suppress(Exception):
                await ctx.session.rollback()
            raise ExecutionStateUncertainError(details={
                "mission_id": mission_id, "phase": phase, "execution_id": execution_id,
                "results": [r.as_dict() for r in results],
            }) from exc
        return results

    async def _finish(
        self, ctx: _StartContext, result: WorkflowResult, report: PreflightReport,
        state: ExecutionState,
    ) -> tuple[WorkflowResult, PreflightReport]:
        """Persist the final state; only then report it."""
        mission_id = str(ctx.mission.id)
        execution_id = str(ctx.execution.id) if ctx.execution is not None else None
        if self.journal is not None and ctx.execution is not None:
            final = ExecutionState.UNCERTAIN if ctx.uncertain else state
            await self.journal.finish(ctx.session, ctx.execution, final, result.detail)
            result.execution_state = str(final)
        try:
            await self._checkpoint(ctx.session)
        except Exception as exc:
            logger.critical("execution_outcome_not_persisted", mission_id=mission_id,
                            phase="FINISH", error=str(exc), error_type=type(exc).__name__)
            with contextlib.suppress(Exception):
                await ctx.session.rollback()
            raise ExecutionStateUncertainError(details={
                "mission_id": mission_id, "phase": "FINISH", "execution_id": execution_id,
                "results": [r.as_dict() for r in result.results],
            }) from exc
        result.completed_at = datetime.now(UTC)
        return result, report

    def _launched_at_start(
        self, drone_ids: list[str], prepared: list[tuple[Any, str, list[Any]]],
    ) -> list[str]:
        """The aircraft Start takes off: those with a search plan. The rest
        wait on their pads, disarmed, until given work (Stage 1A: an aircraft
        with nothing to do would only hover over the shared launch area and
        keep the next one from climbing). If no aircraft has a plan, all of
        them, as before -- and each after the first waits for the area."""
        searching = {d for _, d, _ in prepared}
        launching = [d for d in drone_ids if d in searching]
        return launching or list(drone_ids)

    def _launch_order(
        self, launching: list[str], prepared: list[tuple[Any, str, list[Any]]],
    ) -> list[str]:
        """Who goes first through the launch area: the longest flight (its
        pad to the end of its plan), so the work that takes longest starts
        soonest. Aircraft id only breaks an exact tie; an unknown position
        counts as no head start (the plan's own length still counts)."""
        items_of = {d: items for _, d, items in prepared}

        def length(drone_id: str) -> float:
            items = items_of.get(drone_id) or []
            points = [(i.latitude, i.longitude) for i in items
                      if getattr(i, "latitude", None) is not None]
            try:
                pos = self._fleet.state(drone_id).position.value
            except Exception:
                pos = None
            if pos is not None and points:
                points.insert(0, (pos.latitude, pos.longitude))
            return sum(haversine_m(a[0], a[1], b[0], b[1])
                       for a, b in zip(points, points[1:], strict=False))

        return sorted(launching, key=lambda d: (-round(length(d), 1), d))

    async def _await_launch_turn(
        self, mission: Mission, drone_id: str, members: list[str], climb_to_m: float | None,
        stop: OperatorStop,
    ) -> Grant:
        """Wait for the launch area during Start. Abort/Recall ends the wait at
        once; giving up after ``start_wait_s`` only stops waiting -- the area
        is never freed by it."""
        area = self.launch_area
        if area is None:
            return Grant(False, "no launch-area owner is configured")
        cfg = self._launch_cfg
        loop = asyncio.get_running_loop()
        deadline = loop.time() + cfg.start_wait_s
        while True:
            if stop.ordered:
                area.withdraw(drone_id)
                return Grant(False, "operator ordered Abort/Recall")
            grant = await area.request(drone_id, members, purpose=Purpose.START,
                                       climb_to_m=climb_to_m, mission_id=str(mission.id))
            if grant.granted or grant.duplicate:
                return grant
            if loop.time() >= deadline:
                area.withdraw(drone_id)
                return Grant(False, f"{grant.reason} (not clear after "
                                    f"{cfg.start_wait_s:g} s; nothing was freed)")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=cfg.poll_s)

    async def _settle_launch_hold(self, drone_id: str, why: str) -> None:
        """A launch that ended without a verified climb: the reservation stays
        until telemetry shows the aircraft at height or disarmed on the
        ground (released at once if it already does)."""
        if self.launch_area is not None:
            await self.launch_area.unconfirmed(drone_id, why)

    async def _prepare_search_plans(
        self, session: AsyncSession, mission: Mission, drone_ids: list[str],
    ) -> list[tuple[Any, str, list[Any]]]:
        """Each scout's sector plan, computed before anything is sent."""
        if self._search is None:
            return []
        sectors = await self._search.startable_sectors(session, mission.id, drone_ids)
        prepared: list[tuple[Any, str, list[Any]]] = []
        for sector in sectors:
            drone_id, items = await self._search.mission_items(session, sector)
            prepared.append((sector, drone_id, items))
        return prepared

    async def _start_search(
        self, ctx: _StartContext, plans: list[tuple[Any, str]] | None, result: WorkflowResult,
    ) -> tuple[list[str], list[str], list[str]]:
        """Start the uploaded plans: (started, not_started, unverified).

        A sector is IN_PROGRESS only on MISSION mode *and* after the plan on
        the aircraft was read back and matched what was sent (M-3). A scout
        that started a plan that cannot be confirmed is ``unverified``: the
        start is recorded UNCERTAIN, its sector is not marked as searched, and
        further dispatch for the mission waits until the operator resolves it.
        """
        if not plans or self._search is None:
            return [], [], []
        outcomes = await self._dispatch(ctx, "START_SEARCH", [
            (d, CommandType.START_MISSION, None, f"{ctx.mission.id}:{ctx.run}:start-search:{d}")
            for _, d in plans])
        result.results.extend(outcomes)
        started: list[str] = []
        not_started: list[str] = []
        unverified: list[str] = []
        for (sector, drone_id), outcome in zip(plans, outcomes, strict=True):
            if not outcome.ok:
                not_started.append(drone_id)
                continue
            check = await self._read_plan_back(ctx.mission.id, drone_id)
            if not getattr(check, "success", False):
                ctx.uncertain = True
                unverified.append(drone_id)
                logger.error("start_plan_not_verified", mission_id=str(ctx.mission.id),
                             drone_id=drone_id, result_code=getattr(check, "result_code", None),
                             detail=getattr(check, "detail", None))
                continue
            await self._search.mark_started(ctx.session, sector, drone_id)
            started.append(drone_id)
        return started, not_started, unverified

    async def _read_plan_back(self, mission_id: uuid.UUID, drone_id: str) -> Any:
        """The plan on the aircraft compared with the one sent; ``None`` (not
        verified) when an Abort or Recall comes first."""
        reading = asyncio.ensure_future(self._commands.verify_plan_on_aircraft(drone_id))
        ordered = asyncio.ensure_future(self._stop(mission_id).wait())
        try:
            await asyncio.wait({reading, ordered}, return_when=asyncio.FIRST_COMPLETED)
            return reading.result() if reading.done() else None
        finally:
            for task in (reading, ordered):
                task.cancel()
            await asyncio.gather(reading, ordered, return_exceptions=True)

    async def _disarm_after_failed_start(self, ctx: _StartContext, drone_ids: list[str]) -> None:
        """Put armed-but-not-flying aircraft back to safe after a failed start."""
        targets = [d for d in drone_ids
                   if self._fleet.state(d).armed.value is True
                   and self._fleet.state(d).in_air.value is not True]
        results = await self._dispatch(ctx, "DISARM", [
            (d, CommandType.DISARM, None, f"{ctx.mission.id}:{ctx.run}:startfail-disarm:{d}")
            for d in targets])
        for r in results:
            if not r.ok:
                logger.error("post_failure_disarm_failed", drone_id=r.drone_id, error=r.detail)

    # ------------------------------------------------------------------
    # pause / resume
    # ------------------------------------------------------------------
    async def pause(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None = None,
    ) -> WorkflowResult:
        async with self._lock(mission.id):
            self._refuse_if_ordered(mission.id)
            drone_ids = await self.mission_drone_ids(session, mission.id)
            self._paused_from_plan[str(mission.id)] = [
                d for d in drone_ids
                if meaning(self._fleet.state(d).flight_mode.value) is ModeMeaning.PLAN
            ]
            outcomes = await self._fan_out(
                drone_ids, CommandType.PAUSE_MISSION, mission, principal, request_id,
                run=uuid.uuid4().hex,
            )
            result = WorkflowResult(
                workflow="MISSION_PAUSE",
                mission_id=mission.id,
                mission_state=mission.state,
                results=outcomes,
            )
            if result.any_ok:
                await self.transition(session, mission, MissionState.PAUSED,
                                      operator_id=principal.operator_id)
                if not result.all_ok:
                    result.detail = "Pause NOT confirmed for " + _not_ok(result)
            else:
                result.detail = "No aircraft confirmed the pause; mission state unchanged"
            result.mission_state = mission.state
            result.completed_at = datetime.now(UTC)
            return result

    async def resume(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None = None,
    ) -> WorkflowResult:
        self._commands.require_execution_authorization(CommandType.RESUME_MISSION, mission.id)
        async with self._lock(mission.id):
            self._refuse_if_ordered(mission.id)
            if mission.state is not MissionState.PAUSED:
                raise InvalidStateTransitionError(
                    "Mission", str(mission.state), str(MissionState.SEARCHING)
                )
            drone_ids = await self.mission_drone_ids(session, mission.id)
            # Known from the pause: resume only the aircraft that were flying a
            # plan. Unknown (e.g. the GCS restarted while paused): all of them,
            # and an aircraft without a plan reports its refusal.
            recorded = self._paused_from_plan.get(str(mission.id))
            targets = [d for d in drone_ids if d in recorded] if recorded else drone_ids
            outcomes = await self._fan_out(
                targets, CommandType.RESUME_MISSION, mission, principal, request_id,
                run=uuid.uuid4().hex,
            )
            outcomes.extend(
                DroneActionResult(
                    drone_id=d, requested="NONE", state="NOT_RESUMED", acknowledged=False,
                    verified=False,
                    detail="Was not flying a plan when paused; left holding",
                )
                for d in drone_ids if d not in targets
            )
            result = WorkflowResult(
                workflow="MISSION_RESUME",
                mission_id=mission.id,
                mission_state=mission.state,
                results=outcomes,
            )
            resumed = [r for r in outcomes if r.drone_id in targets]
            if any(r.ok for r in resumed):
                self._paused_from_plan.pop(str(mission.id), None)
                await self.transition(session, mission, MissionState.SEARCHING,
                                      operator_id=principal.operator_id)
                if not all(r.ok for r in resumed):
                    result.detail = "Resume NOT confirmed for " + "; ".join(
                        f"{r.drone_id}: {r.detail or r.state}" for r in resumed if not r.ok)
            else:
                result.detail = "No aircraft confirmed the resume; mission stays PAUSED"
            result.mission_state = mission.state
            result.completed_at = datetime.now(UTC)
            return result

    # ------------------------------------------------------------------
    # abort
    # ------------------------------------------------------------------
    async def abort(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        reason: str,
        request_id: str | None = None,
    ) -> WorkflowResult:
        """Emergency abort of a live mission.

        The safe action for an airframe that is flying is RTL, not a
        disarm-in-place. Aircraft still on the ground are disarmed. Every
        aircraft result is recorded individually, and the mission only reaches
        ABORTED if every one of them complied.

        A launch or upload in progress does not hold it up (_operator_order).
        """
        mission_key = str(mission.id)
        if self._active_workflows.get(mission_key) == "ABORT":
            logger.info("abort_already_running", mission_id=mission_key)

        run = uuid.uuid4().hex

        async def act(ref: Any, drone_id: str) -> DroneActionResult:
            return await self._abort_one(drone_id, ref, principal, request_id, run)

        async with self._operator_order(session, mission, act, only_active=True) as order:
            self._active_workflows[mission_key] = "ABORT"
            try:
                if order.stopped_on_ground:
                    result = WorkflowResult(
                        workflow="MISSION_ABORT", mission_id=mission.id,
                        mission_state=mission.state, detail=_STOPPED_ON_GROUND,
                        results=await order.everyone(
                            await self.mission_drone_ids(session, mission.id)))
                    result.completed_at = datetime.now(UTC)
                    await self._events.audit(
                        action="ABORT_COMMAND", result="START_STOPPED",
                        operator_id=principal.operator_id,
                        operator_username=principal.username,
                        operator_role=str(principal.role), mission_id=mission.id,
                        request_id=request_id,
                        detail={**result.as_dict(), "reason": reason}, session=session)
                    return result
                if mission.state not in MISSION_ACTIVE_STATES:
                    raise InvalidStateTransitionError(
                        "Mission", str(mission.state), str(MissionState.ABORTING)
                    )

                await self._events.audit(
                    action="ABORT_COMMAND",
                    result="REQUESTED",
                    operator_id=principal.operator_id,
                    operator_username=principal.username,
                    operator_role=str(principal.role),
                    mission_id=mission.id,
                    request_id=request_id,
                    detail={"reason": reason},
                    session=session,
                )
                await self.transition(
                    session, mission, MissionState.ABORTING,
                    reason=reason, operator_id=principal.operator_id,
                )

                drone_ids = await self.mission_drone_ids(session, mission.id)
                result = WorkflowResult(
                    workflow="MISSION_ABORT",
                    mission_id=mission.id,
                    mission_state=mission.state,
                    detail=reason,
                )

                result.results = await order.everyone(drone_ids)

                final = (
                    MissionState.ABORTED
                    if result.all_ok
                    else MissionState.PARTIAL_ABORT_FAILURE
                )
                await self.transition(
                    session, mission, final, reason=reason,
                    operator_id=principal.operator_id,
                    data={"results": [r.as_dict() for r in result.results]},
                )
                result.mission_state = mission.state
                result.completed_at = datetime.now(UTC)

                await self._events.audit(
                    action="ABORT_COMMAND",
                    result=str(final),
                    operator_id=principal.operator_id,
                    operator_username=principal.username,
                    operator_role=str(principal.role),
                    mission_id=mission.id,
                    request_id=request_id,
                    failure_reason=(
                        None
                        if result.all_ok
                        else "; ".join(
                            f"{r.drone_id}: {r.detail or r.state}"
                            for r in result.results
                            if not r.ok
                        )
                    ),
                    detail=result.as_dict(),
                    session=session,
                )
                logger.warning(
                    "mission_aborted",
                    mission_id=mission_key,
                    final_state=str(final),
                    results=[r.as_dict() for r in result.results],
                )
                return result
            finally:
                self._active_workflows.pop(mission_key, None)

    async def _abort_one(
        self,
        drone_id: str,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None,
        run: str,
    ) -> DroneActionResult:
        state = self._fleet.state(drone_id)
        # An airborne aircraft is sent home. One on the ground is disarmed.
        # Never the other way round: DISARM only when the aircraft is *known*
        # to be on the ground. Unknown in-air state is treated as airborne.
        if state.in_air.value is True or state.armed.value is not False:
            command = (
                CommandType.DISARM if state.in_air.value is False else CommandType.RTL
            )
        else:
            return DroneActionResult(
                drone_id=drone_id,
                requested="NONE",
                state="ALREADY_SAFE",
                acknowledged=True,
                verified=True,
                detail="Aircraft was already disarmed and on the ground",
            )
        result = await self._execute_one(
            drone_id,
            command,
            mission,
            principal,
            request_id,
            idempotency_key=f"{mission.id}:{run}:abort:{drone_id}",
        )
        if command is CommandType.DISARM and not result.ok and state.is_connected:
            # Refused, or not seen: it may just have left the ground (a takeoff
            # was accepted a moment before the order). Then it must come home.
            logger.warning("abort_disarm_failed_sending_home", drone_id=drone_id,
                           error=result.detail)
            result = await self._execute_one(
                drone_id, CommandType.RTL, mission, principal, request_id,
                idempotency_key=f"{mission.id}:{run}:abort-rtl:{drone_id}")
        return result

    # ------------------------------------------------------------------
    # RTL
    # ------------------------------------------------------------------
    async def rtl_all(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None = None,
    ) -> WorkflowResult:
        """Send every mission aircraft home.

        ArduPilot flies the return; the GCS tracks whether each aircraft actually
        entered RTL and reports the ones that did not.
        """
        run = uuid.uuid4().hex

        async def act(ref: Any, drone_id: str) -> DroneActionResult:
            # Known disarmed and on the ground (a delivery aircraft still on
            # its pad): already home, nothing is sent. Unknown: sent home.
            state = self._fleet.state(drone_id)
            if state.in_air.value is False and state.armed.value is False:
                return DroneActionResult(
                    drone_id=drone_id, requested="NONE", state="ALREADY_SAFE",
                    acknowledged=True, verified=True,
                    detail="Aircraft was already disarmed and on the ground")
            return await self._execute_one(
                drone_id, CommandType.RTL, ref, principal, request_id,
                idempotency_key=f"{ref.id}:{run}:rtl-all:{drone_id}",
                allow_degraded_link=True)

        async with self._operator_order(session, mission, act, only_active=False) as order:
            if order.stopped_on_ground:
                return WorkflowResult(
                    workflow="RTL_ALL", mission_id=mission.id, mission_state=mission.state,
                    detail=_STOPPED_ON_GROUND, completed_at=datetime.now(UTC))
            outcomes = await order.everyone(await self.mission_drone_ids(session, mission.id))
            result = WorkflowResult(
                workflow="RTL_ALL",
                mission_id=mission.id,
                mission_state=mission.state,
                results=outcomes,
            )
            if result.any_ok and mission.state in MISSION_TRANSITIONS and (
                MissionState.RTL in MISSION_TRANSITIONS[mission.state]
            ):
                await self.transition(session, mission, MissionState.RTL,
                                      operator_id=principal.operator_id)
            if not result.all_ok:
                result.detail = "; ".join(
                    f"{r.drone_id}: {r.detail or r.state}" for r in result.results if not r.ok
                )
            result.mission_state = mission.state
            result.completed_at = datetime.now(UTC)
            return result

    async def complete(
        self,
        session: AsyncSession,
        mission: Mission,
        principal: TokenPrincipal | None = None,
    ) -> Mission:
        """Close out a mission whose aircraft are home and disarmed."""
        airborne = [
            s.drone_id
            for s in self._fleet.drones_for_mission(str(mission.id))
            if s.in_air.value is True
        ]
        if airborne:
            raise ValidationError(
                "Mission cannot be completed while aircraft are still airborne",
                details={"airborne": airborne},
            )
        return await self.transition(
            session,
            mission,
            MissionState.COMPLETED,
            operator_id=principal.operator_id if principal else None,
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    async def _fan_out(
        self,
        drone_ids: list[str],
        command_type: CommandType,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None,
        parameters: dict[str, Any] | None = None,
        *,
        run: str,
    ) -> list[DroneActionResult]:
        results = await asyncio.gather(
            *(
                self._execute_one(
                    drone_id,
                    command_type,
                    mission,
                    principal,
                    request_id,
                    parameters=parameters,
                    idempotency_key=f"{mission.id}:{run}:{command_type}:{drone_id}",
                    stop=self._stop(mission.id),
                )
                for drone_id in drone_ids
            )
        )
        return list(results)

    async def _execute_one(
        self,
        drone_id: str,
        command_type: CommandType,
        mission: Mission,
        principal: TokenPrincipal,
        request_id: str | None,
        parameters: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        allow_degraded_link: bool = False,
        stop: OperatorStop | None = None,
    ) -> DroneActionResult:
        try:
            outcome: CommandOutcome = await self._commands.execute(
                drone_id=drone_id,
                command_type=command_type,
                principal=principal,
                mission_id=mission.id,
                parameters=parameters,
                request_id=request_id,
                idempotency_key=idempotency_key,
                allow_degraded_link=allow_degraded_link,
                stop=stop,
            )
            return DroneActionResult(
                drone_id=drone_id,
                requested=str(command_type),
                state=str(outcome.state),
                acknowledged=outcome.acknowledged,
                verified=outcome.verified,
                detail=outcome.detail,
            )
        except Exception as exc:
            # A failure on one aircraft must not stop the workflow reaching the
            # others -- especially during an abort.
            logger.error(
                "workflow_command_failed",
                drone_id=drone_id,
                command=str(command_type),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return DroneActionResult(
                drone_id=drone_id,
                requested=str(command_type),
                state="FAILED",
                acknowledged=False,
                verified=False,
                detail=str(exc),
                error_type=type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # timing / status
    # ------------------------------------------------------------------
    def timing(self, mission: Mission) -> dict[str, Any]:
        max_duration = mission.max_duration_s or self._settings.safety.mission_max_duration_s
        if mission.started_at is None:
            return {
                "started_at": None,
                "elapsed_s": None,
                "remaining_s": None,
                "max_duration_s": max_duration,
                "expired": False,
            }
        end = mission.ended_at or datetime.now(UTC)
        elapsed = (end - mission.started_at).total_seconds()
        remaining = max_duration - elapsed
        return {
            "started_at": mission.started_at.isoformat(),
            "ended_at": mission.ended_at.isoformat() if mission.ended_at else None,
            "elapsed_s": round(elapsed, 1),
            "remaining_s": round(remaining, 1),
            "max_duration_s": max_duration,
            "expired": remaining <= 0,
        }

    async def status(self, session: AsyncSession, mission: Mission) -> dict[str, Any]:
        drone_ids = await self.mission_drone_ids(session, mission.id)
        return {
            "mission_id": str(mission.id),
            "name": mission.name,
            "state": str(mission.state),
            # Derived, never stored: see app/services/mission_mode.py.
            "mode": str(operating_mode(mission.state)),
            "state_changed_at": (
                mission.state_changed_at.isoformat() if mission.state_changed_at else None
            ),
            "timing": self.timing(mission),
            "drones": [self._fleet.card(d) for d in drone_ids
                       if self._fleet.connection_manager.has(d)],
            "launch_point": _point_to_latlon(mission.launch_point),
            "search_altitude_m": mission.search_altitude_m,
            "delivery_altitude_m": mission.delivery_altitude_m,
            "abort_reason": mission.abort_reason,
            "failure_reason": mission.failure_reason,
        }

    async def restore_active(self, session: AsyncSession) -> list[str]:
        """Rebuild in-memory mission context after a backend restart.

        Aircraft-to-mission assignment, the geofence evaluation and the
        mission clock live in memory. Without this, a restart mid-mission
        leaves safety supervision blind to the mission. A workflow that was
        interrupted part-way (PRECHECK, ABORTING) cannot be resumed honestly;
        it is closed with an explicit "outcome unknown" record instead.
        """
        restored: list[str] = []
        interrupted = (MissionState.PRECHECK, MissionState.ABORTING)
        result = await session.execute(
            select(Mission).where(
                Mission.state.in_([*MISSION_ACTIVE_STATES, *interrupted])
            )
        )
        for mission in result.scalars().all():
            drone_ids = await self.mission_drone_ids(session, mission.id)
            for drone_id in drone_ids:
                if self._fleet.connection_manager.has(drone_id):
                    self._fleet.assign_mission(drone_id, str(mission.id))
            await self._geofence.load_for_mission(session, mission.id)
            if mission.started_at is not None:
                self._safety.track_mission(
                    str(mission.id),
                    mission.started_at,
                    mission.max_duration_s or self._settings.safety.mission_max_duration_s,
                )
            if mission.state is MissionState.PRECHECK:
                # Nothing is armed in PRECHECK.
                await self.transition(
                    session, mission, MissionState.READY,
                    reason="start interrupted by a backend restart before arming",
                )
            elif mission.state is MissionState.ABORTING:
                await self.transition(
                    session, mission, MissionState.PARTIAL_ABORT_FAILURE,
                    reason=(
                        "abort interrupted by a backend restart; per-aircraft outcome "
                        "unknown -- verify every aircraft and RTL individually"
                    ),
                )
            elif mission.state in (MissionState.ARMING, MissionState.TAKEOFF):
                await self._events.record(
                    event_type="MISSION_WORKFLOW_INTERRUPTED",
                    message=(
                        f"Backend restarted during {mission.state}; whether every "
                        "aircraft armed or took off is unknown. Check each aircraft."
                    ),
                    severity=AlertSeverity.CRITICAL,
                    mission_id=mission.id,
                    session=session,
                )
            restored.append(str(mission.id))
            logger.warning(
                "mission_context_restored",
                mission_id=str(mission.id), state=str(mission.state), drones=drone_ids,
            )
        return restored

    def scouts_for_mission(self, mission_id: uuid.UUID) -> list[str]:
        return [
            s.drone_id
            for s in self._fleet.drones_for_mission(str(mission_id))
            if s.role is DroneRole.SCOUT
        ]


def _not_ok(result: WorkflowResult) -> str:
    return "; ".join(
        f"{r.drone_id}: {r.detail or r.state}" for r in result.results if not r.ok
    )


def _point_to_latlon(geom: Any) -> dict[str, float] | None:
    if geom is None:
        return None
    shape = to_shape(geom)
    return {"latitude": shape.y, "longitude": shape.x}

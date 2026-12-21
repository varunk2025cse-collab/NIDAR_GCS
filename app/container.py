"""Application container.

Builds every service once, in dependency order, and owns their lifecycle.
Constructed by the FastAPI lifespan handler and reached from request handlers
through ``request.app.state.container``.

Startup order is deliberate:

1. Database engine and the drone registry, so aircraft have database ids.
2. Event bus, before anything that publishes.
3. Fleet, telemetry, safety and mission services.
4. Real drone links last -- once everything that consumes telemetry is
   listening, so no aircraft data arrives before there is somewhere to put it.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.ai.detection_validator import DetectionValidator
from app.ai.survivor_event_ingestion import SurvivorEventIngestion
from app.core.config import FleetConfig, Settings, get_fleet_config, get_settings
from app.core.energy import EnergyModelConfig
from app.core.enums import DeliveryConfirmationSource, OperatorRole
from app.core.logging import get_logger
from app.core.security import SlidingWindowRateLimiter, TokenPrincipal
from app.database.session import (
    dispose_engine,
    init_engine,
    session_scope,
    session_scope_optional,
)
from app.drone.connection import AdapterFactory, default_adapter_factory
from app.drone.manager import DroneConnectionManager
from app.realtime.broadcaster import Broadcaster
from app.realtime.event_bus import EventBus, get_event_bus
from app.realtime.websocket_manager import WebSocketManager
from app.services.assignment import AssignmentService
from app.services.command_service import CommandService
from app.services.delivery_confirmation import ConfirmationRegistry
from app.services.delivery_manager import DeliveryManager
from app.services.eligibility import EligibilityPolicy
from app.services.eligibility_facts import EligibilityFactsReader
from app.services.event_service import EventService
from app.services.execution_journal import ExecutionJournal
from app.services.fleet_manager import FleetManager
from app.services.geofence_service import GeofenceService
from app.services.mission_manager import MissionManager
from app.services.orchestrator import MissionOrchestrator, predict_endurance
from app.services.preflight import PreflightService
from app.services.reassignment_store import DbReassignmentStore
from app.services.relook import RelookPolicy
from app.services.safety_engine import SafetyEngine
from app.services.search_manager import SearchSectorManager
from app.services.sector_reassignment import SectorReassignmentService
from app.services.survivor_manager import SurvivorManager
from app.services.system_health import SystemHealthService
from app.services.task_dispatcher import TaskDispatcher
from app.services.task_service import TaskService
from app.services.telemetry_service import TelemetryService
from app.services.video_service import VideoService

logger = get_logger(__name__)

#: Identity attributed to automatic actions (auto-dispatch), so the audit log
#: never attributes a machine decision to a human operator.
SYSTEM_OPERATOR_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Container:
    def __init__(
        self,
        settings: Settings | None = None,
        fleet_config: FleetConfig | None = None,
        event_bus: EventBus | None = None,
        adapter_factory: AdapterFactory = default_adapter_factory,
        energy_model: EnergyModelConfig | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.fleet_config = fleet_config or get_fleet_config()
        # Loaded from config/energy_model.yaml. Absent means UNCALIBRATED,
        # which blocks delivery dispatch rather than guessing.
        self.energy_model = energy_model or self.settings.load_energy_model()
        self.bus = event_bus or get_event_bus()
        self._adapter_factory = adapter_factory
        self._started = False

        # --- transport ---------------------------------------------------
        self.connection_manager = DroneConnectionManager.from_settings(
            self.settings, self.fleet_config, self.bus, adapter_factory
        )

        # --- core services ------------------------------------------------
        self.fleet = FleetManager(self.connection_manager, self.fleet_config, self.settings)
        self.events = EventService(self.bus)
        self.geofence = GeofenceService(self.settings)
        self.telemetry = TelemetryService(self.fleet, self.bus, self.settings)
        self.commands = CommandService(self.fleet, self.events, self.bus, self.settings)
        self.safety = SafetyEngine(self.fleet, self.geofence, self.bus, self.settings)
        self.preflight = PreflightService(
            self.fleet, self.geofence, self.settings, energy_model=self.energy_model
        )

        self.missions = MissionManager(
            self.fleet, self.commands, self.preflight, self.geofence,
            self.safety, self.events, self.bus, self.settings,
        )
        self.search = SearchSectorManager(
            self.fleet, self.commands, self.geofence, self.events, self.bus, self.settings
        )
        # One-click start uploads and starts the scouts' sector plans.
        self.missions.bind_search(self.search)
        # Scout availability + automatic sector reassignment. Default policy
        # (REASSIGNMENT__MODE=autonomous) approves a proposal only when every
        # check PASSes and blocks it otherwise; execution still goes through
        # the execution gate, which refuses in this build.
        self.reassignment_store = DbReassignmentStore(self.fleet)
        self.reassignment = SectorReassignmentService(
            self.fleet, self.commands, self.geofence, self.reassignment_store,
            self.bus, self.settings, self.energy_model,
        )
        self.survivors = SurvivorManager(self.fleet, self.events, self.bus, self.settings)
        self.detection_validator = DetectionValidator(self.settings, self.geofence)
        self.ingestion = SurvivorEventIngestion(
            self.fleet, self.survivors, self.detection_validator, self.settings
        )

        self.confirmations = ConfirmationRegistry(
            DeliveryConfirmationSource(self.settings.delivery_confirmation_source)
        )
        self.deliveries = DeliveryManager(
            self.fleet, self.commands, self.survivors, self.geofence,
            self.events, self.confirmations, self.bus, self.settings,
            energy_model=self.energy_model,
        )
        self.dispatcher = TaskDispatcher(
            self.fleet, self.deliveries, self.survivors, self.bus, self.settings
        )
        self.dispatcher.enable_auto_dispatch(self.settings.auto_dispatch_deliveries)

        # --- realtime -------------------------------------------------------
        self.websockets = WebSocketManager()
        self.broadcaster = Broadcaster(
            self.bus, self.websockets, self.fleet, self.settings
        )

        # --- ancillary --------------------------------------------------------
        self.video = VideoService(
            self.settings.camera_config_file,
            secret_key=self.settings.secret_key,
            token_ttl_s=self.settings.video_playback_token_ttl_s,
            gateway_api_user=self.settings.video_gateway_api_user,
            gateway_api_password=self.settings.video_gateway_api_password,
            gateway_poll_s=self.settings.video_gateway_poll_s,
            media_stale_s=self.settings.video_media_stale_s,
        )
        # --- Stage D orchestrator (D1 tasks, D2 eligibility, D3 live wiring) ---
        # Assigning a task records who owns the work. Plans are uploaded only by
        # the execution-gated start and the gated D4 dispatch (journalled),
        # which refuse every aircraft action in this build.
        self.tasks = TaskService(self.events)
        self.eligibility_facts = EligibilityFactsReader(
            self.fleet, self.video, self.safety,
            availability=lambda drone_id: self.reassignment.tracker(drone_id).state)
        self.assignment = AssignmentService(
            self.tasks, self.eligibility_facts, self.events,
            lambda: EligibilityPolicy.from_settings(self.settings, self.energy_model),
            max_evaluation_age_s=self.settings.safety.command_requires_telemetry_age_s,
        )
        # Durable start protocol: intent persisted before each external effect.
        self.journal = ExecutionJournal(self.events)
        self.missions.journal = self.journal
        energy = self.energy_model
        reserve = max(self.settings.safety.battery_reserve_pct, energy.reserve_pct)
        self.orchestrator = MissionOrchestrator(
            self.tasks, self.assignment, self.search, self.fleet, self.events, self.bus,
            journal=self.journal,
            availability=lambda drone_id: self.reassignment.tracker(drone_id).state,
            # D4: re-allocation of lost work waits for airspace evidence.
            airspace=self.reassignment.airspace_check,
            # D4: proactive battery hand-off only with a calibrated model.
            endurance=lambda pct, route_m: predict_endurance(
                pct, route_m, calibrated=bool(energy.is_calibrated),
                pct_per_km=energy.battery_pct_per_km,
                environmental_factor=energy.environmental_factor,
                safety_margin_factor=energy.safety_margin_factor, reserve_pct=reserve),
            # D4: in-flight dispatch, gated + journalled by MissionManager.
            missions=self.missions,
            dispatch_timeout_s=self.settings.reassignment.handover_timeout_s,
            # E4: automatic re-look of unconfirmed survivors (never confirms).
            survivors=self.survivors,
            geofence=self.geofence,
            relook=RelookPolicy(max_attempts=self.settings.survivor.relook_max_attempts,
                                timeout_s=self.settings.survivor.relook_timeout_s,
                                grace_s=self.settings.survivor.relook_grace_s),
            relook_accuracy_limit_m=self.settings.survivor.max_auto_confirm_accuracy_m,
            delivery_flight=self.settings.delivery_flight,
            delivery_cruise_speed_mps=self.settings.safety.delivery_cruise_speed_mps,
        )
        self.missions.orchestrator = self.orchestrator
        # Stage F: each delivery task carries a linked delivery record.
        self.orchestrator.deliveries = self.deliveries
        # Every ownership move of a reassignment goes through D2: checked before
        # any upload, recorded through the task service at handover.
        self.reassignment.handover_check = self.orchestrator.precheck_handover
        self.reassignment_store.bind_orchestrator(self.orchestrator)
        self.health = SystemHealthService(
            self.fleet, self.telemetry, self.bus, self.settings
        )
        self.command_rate_limiter = SlidingWindowRateLimiter(
            limit=self.settings.rate_limit_commands_per_minute
        )
        # Failed sign-ins only; a successful sign-in is never throttled by
        # the attempts of other devices. See Settings.login_failures_*.
        self.login_account_limiter = SlidingWindowRateLimiter(
            limit=self.settings.login_failures_per_account,
            window_s=self.settings.login_failure_window_s,
            message="Too many failed sign-in attempts; wait before trying again",
        )
        self.login_source_limiter = SlidingWindowRateLimiter(
            limit=self.settings.login_failures_per_source,
            window_s=self.settings.login_failure_window_s,
            message="Too many failed sign-in attempts from this device",
        )

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def startup(self) -> None:
        if self._started:
            return
        logger.info(
            "container_starting",
            environment=self.settings.environment,
            drones=[d.drone_id for d in self.fleet_config.drones],
        )

        init_engine()

        # 1. Reconcile the configured fleet with the database.
        try:
            async with session_scope() as session:
                await self.fleet.sync_registry(session)
        except Exception as exc:
            # The GCS still starts: losing the database must not stop an
            # operator from seeing live aircraft. Persistence is degraded and
            # the health endpoint says so.
            logger.error(
                "drone_registry_sync_failed", error=str(exc), error_type=type(exc).__name__
            )

        # 2. Event bus, before any publisher exists.
        await self.bus.start()

        # 3. Wire subscribers.
        self.events.register(
            resolve_drone_uuid=self.fleet.drone_uuid,
            resolve_mission_uuid=_to_uuid,
        )
        self.broadcaster.register()
        self.dispatcher.register()
        self.orchestrator.register()
        self.dispatcher.set_system_principal(
            TokenPrincipal(
                operator_id=SYSTEM_OPERATOR_ID,
                username="system",
                role=OperatorRole.OPERATOR,
                token_id="system",
                expires_at=_far_future(),
            )
        )
        self.health.bind(websocket_manager=self.websockets, safety_engine=self.safety)
        self.reassignment.system_principal = TokenPrincipal(
            operator_id=SYSTEM_OPERATOR_ID, username="system", role=OperatorRole.OPERATOR,
            token_id="system", expires_at=_far_future(),
        )
        self.orchestrator.system_principal = self.reassignment.system_principal

        # 4. Restore standing alerts from before a restart.
        await self.safety.load_active_from_db()

        # 5. Background loops.
        await self.broadcaster.start()
        await self.video.start()
        if self.settings.enable_safety_engine:
            await self.safety.start()
        await self.health.start()

        # 6. Real aircraft last, once every consumer is listening.
        if self.settings.enable_drone_connections:
            await self.connection_manager.start()
            self.telemetry.install()
        else:
            logger.warning(
                "drone_connections_disabled",
                detail="No link to any aircraft will be attempted in this process",
            )

        # 7. Missions that were live when the backend last stopped: rebuild
        #    assignments, fences, the mission clock, sector assignments and
        #    delivery arrival monitors, then follow search progress.
        await self._restore_live_context()
        await self.search.start()
        await self.reassignment.start()
        await self.orchestrator.start()

        if not self.energy_model.is_calibrated:
            logger.warning(
                "delivery_energy_model_uncalibrated",
                detail=(
                    "Delivery dispatch is blocked: the battery cost of a delivery "
                    "has never been measured on this airframe. Run "
                    "scripts/calibrate_energy.py after the calibration flights."
                ),
                config_file=self.settings.energy_model_file,
            )

        self._started = True
        logger.info("container_started")

    async def shutdown(self) -> None:
        if not self._started:
            return
        logger.info("container_stopping")

        # Reverse order: stop talking to aircraft first, then the consumers.
        await self.orchestrator.stop()
        await self.reassignment.stop()
        await self.search.stop()
        await self.connection_manager.stop()
        await self.deliveries.shutdown()
        await self.health.stop()
        await self.safety.stop()
        await self.video.stop()
        await self.broadcaster.stop()
        await self.websockets.disconnect_all()
        await self.bus.stop()
        await dispose_engine()

        self._started = False
        logger.info("container_stopped")

    async def _recover_executions(self) -> None:
        """A start that was mid-dispatch when the process stopped is never
        resumed: its open steps become UNCERTAIN, then are resolved from the
        persisted command records where possible. Isolated from the rest of
        the restore: a database without migration 0005 logs and continues."""
        try:
            async with session_scope_optional() as session:
                if session is None:
                    return
                interrupted = await self.journal.recover(session)
                for execution_id in interrupted:
                    await self.journal.reconcile_uncertain(session, execution_id)
                if interrupted:
                    logger.error("mission_executions_interrupted",
                                 executions=[str(e) for e in interrupted])
        except Exception as exc:
            logger.error("execution_recovery_failed", error=str(exc),
                         error_type=type(exc).__name__,
                         hint="apply migration 0005_execution_journal")

    async def _restore_live_context(self) -> None:
        await self._recover_executions()
        try:
            async with session_scope_optional() as session:
                if session is None:
                    logger.error(
                        "live_context_not_restored",
                        detail="Database unavailable at start-up; active missions are "
                        "not supervised until it returns and the backend restarts.",
                    )
                    return
                missions = await self.missions.restore_active(session)
                sectors = await self.search.restore_assignments(session)
                deliveries = await self.deliveries.restore_monitors(session)
                logger.info(
                    "live_context_restored",
                    missions=missions, sectors=sectors, deliveries=deliveries,
                )
        except Exception as exc:
            logger.error(
                "live_context_restore_failed", error=str(exc), error_type=type(exc).__name__
            )

    # ------------------------------------------------------------------
    # diagnostics
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "started": self._started,
            "environment": self.settings.environment,
            "event_bus": self.bus.stats(),
            "websockets": self.websockets.stats(),
            "telemetry": self.telemetry.stats(),
            "safety": self.safety.status(),
            "dispatcher": self.dispatcher.status(),
            "video": self.video.summary(),
            "confirmations": self.confirmations.describe(),
            "energy_model": self.energy_model.describe(),
            "links": self.connection_manager.diagnostics(),
        }


def _to_uuid(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError):
        return None


def _far_future() -> Any:
    from datetime import UTC, datetime, timedelta

    return datetime.now(UTC) + timedelta(days=3650)

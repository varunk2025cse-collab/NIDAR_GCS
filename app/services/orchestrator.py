"""Live mission orchestrator (Stage D, phase D3).

Joins the D1 task lifecycle and the D2 eligibility/assignment engine to the
real mission lifecycle. It owns no state of its own: tasks change only through
``TaskService``, sectors only through ``SearchSectorManager``, aircraft are
chosen only by ``AssignmentService`` and the mission state only by
``MissionManager.transition`` (which this module never calls).

Two entry points:

* :meth:`MissionOrchestrator.prepare_execution` -- called by
  ``MissionManager.start`` *after* the execution gate and preflight passed and
  the mission reached PRECHECK, before any plan is uploaded, inside the start
  transaction. It creates one SEARCH_SECTOR task per planned, routed sector
  (idempotently) and gives each to an eligible mission aircraft through D2.
  The sectors left ASSIGNED are exactly what start then uploads. If start
  fails, the whole transaction -- tasks included -- rolls back with it.
* :meth:`MissionOrchestrator.reconcile` -- runs in its own transaction, from a
  periodic loop and from bus hints. It makes each task follow the persisted
  evidence of its sector, retries work it blocked itself (bounded), queues and
  assigns waiting work, creates survivor work only for detection-confirmed
  survivors, and cancels open work when the mission ends.

Every event is a hint only. Reconcile re-reads the database, so a duplicate,
late or dropped event changes nothing that the next pass would not.

Ownership changes only through D2 (D3 acceptance remediation): automatic
allocation, an operator's sector request and a verified reassignment handover
all go through ``AssignmentService`` (:meth:`record_handover`,
:meth:`assign_sector_by_request`). A sector whose owner changed any other way is
reported as inconsistent (recovery required) and is never adopted.

Stage D4 (failure handling and reassignment):

* A task whose aircraft is confirmed out of service (reassignment tracker
  UNAVAILABLE) leaves it at once: task REASSIGNED, sector released with its
  ownership history row closed, progress kept, and a recovery record on the
  sector (remaining work from the last trusted progress; the leg in progress
  is re-flown). D2 never gives the work back to that aircraft.
* The work is re-allocated only once there is evidence the lost aircraft's
  airspace is clear (``airspace``); otherwise it waits, recorded once.
* D2 may queue it on an aircraft that is already flying its own task
  (QUEUED, one combined plan) when the whole queue is costed.
* A calibrated energy model that predicts the owner cannot finish above
  reserve hands its remainder off the same way; uncalibrated is UNKNOWN and
  only the critical-battery threshold (tracker) acts.
* Work committed while the mission flies is dispatched by
  :meth:`MissionOrchestrator.dispatch_pending` through the execution gate and
  the durable journal (``MissionManager.dispatch_task_plan``), and counts as
  flown only after telemetry shows the aircraft flying that plan.
* Durable dispatch (D4 acceptance remediation): every fact verification uses
  is persisted -- the task's dispatch marker (journal execution id, plan
  fingerprint and length, acknowledgement time, committed together with the
  journal's COMPLETED) and the journal itself. Telemetry counts only if it
  arrived after the acknowledgement; the timeout runs from the
  acknowledgement; a restart resolves an unfinished dispatch from the journal
  and never re-sends.
* Queued work is promoted on evidence: an unsent follow-on once its owner
  holds nothing; a verified combined plan only once telemetry shows the
  aircraft inside that sector's segment.

Assigning a task records who owns the work. Aircraft are commanded only
through the execution-gated paths (start, and the D4 dispatch), which refuse
every aircraft action in this build.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DeliveryFlightConfig
from app.core.enums import (
    DELIVERY_ACTIVE_STATES,
    EXECUTION_ACTIVE_STATES,
    MISSION_ACTIVE_STATES,
    MISSION_TERMINAL_STATES,
    TASK_COMMITTED_STATES,
    TASK_HOLDING_STATES,
    TASK_TERMINAL_STATES,
    DeliveryState,
    ExecutionState,
    ExecutionStepState,
    MissionState,
    SectorState,
    SurvivorState,
    TaskState,
    TaskType,
    TelemetryStatus,
)
from app.core.exceptions import (
    ConflictError,
    ExecutionStateUncertainError,
    GCSError,
    LaunchAreaWait,
)
from app.core.geo import haversine_m
from app.core.logging import get_logger
from app.drone.ardupilot_config import return_settings
from app.drone.flight_modes import ModeMeaning, meaning
from app.drone.types import MissionItemSpec
from app.models.delivery import DeliveryTask
from app.models.event import MissionEvent
from app.models.mission import Mission, MissionDroneAssignment
from app.models.mission_execution import MissionExecution
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector, Waypoint
from app.models.survivor import Survivor
from app.realtime.event_bus import EventType
from app.services.decision_log import (
    DECISION_EVENT,
    Decision,
    DecisionKind,
    Outcome,
    Provenance,
    record_decision,
)
from app.services.delivery_kits import attempt_history, kit_evidence, tried_by
from app.services.delivery_plan import DeliveryPlan, delivery_plan
from app.services.delivery_release import (
    PositionSample,
    ReleaseWindow,
    delivery_evidence,
    release_report,
)
from app.services.eligibility_facts import recovery_resume_index, task_facts
from app.services.execution_journal import is_dispatch, plan_fingerprint
from app.services.relook import (
    RELOOK_POLICY_VERSION,
    RelookPolicy,
    choose_relook_aircraft,
    new_sightings,
    pattern_altitude_m,
    verification_pattern,
)
from app.services.sector_reassignment import SectorWork, WaypointWork, remaining_work
from app.services.separation import (
    Flight,
    Leg,
    altitude_steps,
    column,
    conflict,
    first_conflict,
    there_and_back,
    way_home,
)
from app.services.survivor_evidence import CONFIRMED_STATES, detection_confirmed
from app.services.task_service import task_order_key

logger = get_logger(__name__)

POLICY_VERSION = "D4-orchestrator-2"

#: Sector states that are still planned work (a task is created for them).
PLANNED_SECTOR_STATES = frozenset(
    {SectorState.UNASSIGNED, SectorState.ASSIGNED, SectorState.BLOCKED})
#: Mission states in which waiting work may be given to an aircraft.
ALLOCATING_MISSION_STATES = frozenset({
    MissionState.PRECHECK, MissionState.ARMING, MissionState.TAKEOFF,
    MissionState.SEARCHING, MissionState.SURVIVOR_RESPONSE, MissionState.DELIVERY,
})
#: Mission states in which the orchestrator follows evidence at all.
FOLLOWING_MISSION_STATES = MISSION_ACTIVE_STATES | {MissionState.PRECHECK}
#: Mission states in which committed work must be flown by an in-flight
#: dispatch (the start path uploads everything before SEARCHING).
IN_FLIGHT_MISSION_STATES = frozenset({
    MissionState.SEARCHING, MissionState.SURVIVOR_RESPONSE, MissionState.DELIVERY,
})
#: Mission states in which a dispatch is sent (D4: search only).
DISPATCH_MISSION_STATES = frozenset({MissionState.SEARCHING})
#: Unheld task states the allocator works on.
UNHELD_STATES = frozenset({TaskState.PENDING, TaskState.ELIGIBILITY_CHECK,
                           TaskState.REASSIGNED})
#: Prefix of a block the orchestrator made because no mission aircraft *can*
#: do the work (capability or membership) -- retried, bounded.
ALLOCATION_PREFIX = "NO_CAPABLE_AIRCRAFT"
#: Prefix of a block made because the task itself cannot be worked (no route).
UNWORKABLE_PREFIX = "TASK_UNWORKABLE"
#: Blocks written before the remediation used this prefix; still retried.
LEGACY_ALLOCATION_PREFIX = "NO_ELIGIBLE_AIRCRAFT"
#: Prefix of a block made because a dispatch was refused before anything flew
#: (e.g. the execution gate). Retried, bounded.
DISPATCH_PREFIX = "DISPATCH_FAILED"
RETRYABLE_PREFIXES = (ALLOCATION_PREFIX, UNWORKABLE_PREFIX, LEGACY_ALLOCATION_PREFIX,
                      DISPATCH_PREFIX)
#: Prefix of a sector block the orchestrator made.
SECTOR_BLOCK_PREFIX = "[orchestrator] "
#: Decision code of "queued until a capable aircraft is free".
WAIT_CODE = "WAITING_FOR_CAPABLE_AIRCRAFT"
#: Remediation R-2: a mission's pass raised an unexpected error.
PASS_FAILED_CODE = "ORCHESTRATION_PASS_FAILED"
#: How long a failure record without a task is suppressed after it was written.
UNTASKED_FAILURE_WINDOW = timedelta(minutes=15)

#: Blockers that mean "this aircraft can never do this task in this mission":
#: missing capability (configuration), not a member, not usable at all. Every
#: other blocker (battery, link, telemetry freshness, health, geofence,
#: commitments, UNKNOWN evidence) is temporary: the task waits, PENDING.
STRUCTURAL_CODES = frozenset({
    "SEARCH_SENSOR_NOT_CONFIGURED", "SEARCH_CAPABILITY_MISSING",
    "DELIVERY_CAPABILITY_MISSING", "PAYLOAD_CAPACITY_UNKNOWN",
    "PAYLOAD_COMPATIBILITY_UNKNOWN", "PAYLOAD_TOO_HEAVY",
    "NOT_MISSION_MEMBER", "MEMBER_OF_OTHER_MISSION",
    "AIRCRAFT_DISABLED", "AIRCRAFT_NOT_REGISTERED", "IDENTITY_RECORD_MISMATCH",
    "NOT_RECOVERY_SUBJECT",
    # D4: the aircraft lost or handed off this very work; never given back.
    "PREVIOUS_OWNER_RELEASED",
})
#: Blockers that are facts of the task itself, the same for every candidate.
TASK_CODES = frozenset({"TASK_CLOSED", "TASK_MISSION_MISMATCH",
                        "TASK_NOT_AIRCRAFT_ASSIGNABLE", "SEARCH_ROUTE_MISSING"})
#: Reassignment-tracker states meaning the aircraft is out of service.
OUT_OF_SERVICE = frozenset({"UNAVAILABLE", "REASSIGNMENT_PENDING", "REASSIGNED"})
#: Trigger of a proactive hand-off predicted by the calibrated energy model.
BATTERY_TRIGGER = "BATTERY_PREDICTED_SHORTFALL"


class ReleaseState(StrEnum):
    """``task.evidence["delivery"]["release"]["state"]`` (Stage F3)."""

    SENDING = "SENDING"      # intent committed; the command may have gone out
    ACKNOWLEDGED = "ACKNOWLEDGED"  # the autopilot accepted it (not: delivered)
    REFUSED = "REFUSED"      # the autopilot said no; the kit is still aboard
    NOT_SENT = "NOT_SENT"    # stopped before anything was transmitted
    UNCERTAIN = "UNCERTAIN"  # no answer: the kit may be gone; never repeated


class DispatchState(StrEnum):
    """``task.evidence["dispatch"]["state"]`` (Stage D4)."""

    REQUIRED = "REQUIRED"    # committed while the mission flies; must be sent
    SENDING = "SENDING"      # journal execution begun; commands being sent
    ACKNOWLEDGED = "ACKNOWLEDGED"  # START acknowledged (time persisted); not yet seen
    SENT = "SENT"            # legacy (pre-remediation) marker: resolved from the journal
    VERIFIED = "VERIFIED"    # telemetry after the acknowledgement shows this plan
    FAILED = "FAILED"        # refused before anything flew (retried, bounded)
    INCOMPLETE = "INCOMPLETE"  # stopped after something may have flown: recovery
    UNCERTAIN = "UNCERTAIN"  # command outcome unknown: recovery
    TIMED_OUT = "TIMED_OUT"  # sent, never seen flying it: recovery


@dataclass(frozen=True, slots=True)
class EnduranceVerdict:
    status: str  # PASS | FAIL | UNKNOWN
    message: str
    need_pct: float | None = None
    left_pct: float | None = None


def predict_endurance(
    battery_pct: float | None, route_m: float | None, *, calibrated: bool,
    pct_per_km: float, environmental_factor: float, safety_margin_factor: float,
    reserve_pct: float,
) -> EnduranceVerdict:
    """Can the owner finish its remaining work and return above reserve?

    Only a calibrated model may answer; uncalibrated, or any missing input,
    is UNKNOWN (never PASS, never FAIL) -- then only the tracker's critical
    battery threshold acts."""
    if not calibrated:
        return EnduranceVerdict("UNKNOWN", "energy model uncalibrated: no prediction")
    if battery_pct is None or route_m is None:
        return EnduranceVerdict("UNKNOWN", "battery or remaining route unknown")
    need = route_m / 1000.0 * pct_per_km * environmental_factor * safety_margin_factor
    left = battery_pct - need
    msg = (f"{need:.1f}% needed for the remaining {route_m / 1000:.2f} km incl. return; "
           f"{left:.1f}% would remain (reserve {reserve_pct:.0f}%)")
    return EnduranceVerdict("PASS" if left >= reserve_pct else "FAIL", msg, need, left)


# ---------------------------------------------------------------------------
# pure rule: what a task must do to agree with its sector
# ---------------------------------------------------------------------------
class FollowKind(StrEnum):
    NONE = "NONE"              # already consistent
    ADVANCE = "ADVANCE"        # walk the task along ``path``
    INCONSISTENT = "INCONSISTENT"  # no truthful transition: recovery required


@dataclass(frozen=True, slots=True)
class FollowStep:
    kind: FollowKind
    path: tuple[TaskState, ...] = ()
    reason: str = ""


def follow_sector(
    task_state: TaskState,
    task_owner: uuid.UUID | None,
    sector_state: SectorState,
    sector_owner: uuid.UUID | None,
) -> FollowStep:
    """The task transitions that make a SEARCH_SECTOR task agree with its sector.

    The sector's *coverage* is the evidence the task follows. Its *owner* is
    not: ownership moves only through the task service and D2
    (``record_handover``), which keeps task and sector owner equal. An owner
    that differs from the task's means it was changed outside that path, so it
    is reported (INCONSISTENT) and never adopted. A task completes only through
    IN_PROGRESS, i.e. only after the sector was seen being flown and covered.
    """
    s, t = SectorState, TaskState
    if task_state in TASK_TERMINAL_STATES:
        return FollowStep(FollowKind.NONE)
    if sector_state is s.ABORTED:
        return FollowStep(FollowKind.ADVANCE, (t.CANCELLED,), "sector coverage was aborted")

    owned = sector_state in (s.ASSIGNED, s.IN_PROGRESS, s.COMPLETED)
    if task_state is t.QUEUED:
        # Follow-on work (D4): its sector stays ASSIGNED to the same aircraft
        # until the orchestrator promotes it after the active task ended.
        if sector_state is s.UNASSIGNED:
            return FollowStep(FollowKind.ADVANCE, (t.REASSIGNED,),
                              "queued sector released; work kept for a new owner")
        if sector_state is s.BLOCKED:
            return FollowStep(FollowKind.ADVANCE, (t.BLOCKED,), "sector blocked")
        if sector_owner is None or sector_owner != task_owner:
            return FollowStep(FollowKind.INCONSISTENT, (),
                              "sector owner changed outside the task service")
        if sector_state is s.ASSIGNED:
            return FollowStep(FollowKind.NONE)
        return FollowStep(FollowKind.INCONSISTENT, (),
                          f"queued work shows sector {sector_state} before it was promoted")
    if task_state in TASK_HOLDING_STATES:
        if owned and sector_owner is not None and sector_owner != task_owner:
            return FollowStep(FollowKind.INCONSISTENT, (),
                              "sector owner changed outside the task service")
        if sector_state is s.UNASSIGNED:
            return FollowStep(FollowKind.ADVANCE, (t.REASSIGNED,),
                              "sector released by its aircraft; work kept for a new owner")
        if sector_state is s.BLOCKED:
            return FollowStep(FollowKind.ADVANCE, (t.BLOCKED,), "sector blocked")
        if owned and sector_owner is None:
            return FollowStep(FollowKind.INCONSISTENT, (),
                              f"sector {sector_state} has no owner")
        if task_state is t.ASSIGNED:
            if sector_state is s.ASSIGNED:
                return FollowStep(FollowKind.NONE)
            if sector_state is s.IN_PROGRESS:
                return FollowStep(FollowKind.ADVANCE, (t.IN_PROGRESS,),
                                  "aircraft confirmed flying the sector")
            return FollowStep(FollowKind.ADVANCE, (t.IN_PROGRESS, t.COMPLETED),
                              "sector flown and covered")
        # IN_PROGRESS
        if sector_state is s.IN_PROGRESS:
            return FollowStep(FollowKind.NONE)
        if sector_state is s.COMPLETED:
            return FollowStep(FollowKind.ADVANCE, (t.COMPLETED,),
                              "sector coverage completed")
        return FollowStep(FollowKind.INCONSISTENT, (),
                          "sector went back to ASSIGNED while its task was in progress")

    # Not held: PENDING, ELIGIBILITY_CHECK, REASSIGNED, BLOCKED, FAILED.
    if sector_state is s.UNASSIGNED:
        return FollowStep(FollowKind.NONE)
    if sector_state is s.BLOCKED:
        if task_state in (t.BLOCKED, t.FAILED):
            return FollowStep(FollowKind.NONE)
        return FollowStep(FollowKind.ADVANCE, (t.BLOCKED,), "sector blocked")
    if sector_owner is not None:
        return FollowStep(FollowKind.INCONSISTENT, (),
                          "sector owner changed outside the task service")
    return FollowStep(FollowKind.INCONSISTENT, (),
                      f"sector {sector_state} is owned while its task is {task_state}")


# ---------------------------------------------------------------------------
# pure rule: wait, or block?
# ---------------------------------------------------------------------------
class AllocationVerdict(StrEnum):
    ASSIGNABLE = "ASSIGNABLE"                    # D2 selected an aircraft
    WAIT = "WAIT"                                # a capable aircraft exists, not usable now
    NO_CAPABLE_AIRCRAFT = "NO_CAPABLE_AIRCRAFT"  # no member can ever do it
    TASK_UNWORKABLE = "TASK_UNWORKABLE"          # the task itself cannot be worked


@dataclass(frozen=True, slots=True)
class AllocationAssessment:
    verdict: AllocationVerdict
    capable: tuple[str, ...] = ()
    incapable: tuple[str, ...] = ()
    reason: str = ""


def assess_allocation(candidates: Any, selected_aircraft_id: str | None,
                      ) -> AllocationAssessment:
    """Classify D2's verdict for one task (D-1).

    Candidates are first filtered by what the task *needs*: an aircraft with a
    structural blocker (no capability, not a member, unusable) cannot affect
    whether the work waits. If any capable aircraft remains -- however busy,
    low on battery or out of contact right now -- the work waits PENDING and
    is never failed for it. Only when no capable aircraft exists at all is the
    task blocked (and retried, bounded).
    """
    results = list(candidates)
    if selected_aircraft_id is not None:
        return AllocationAssessment(AllocationVerdict.ASSIGNABLE,
                                    capable=(selected_aircraft_id,))
    task_blockers = sorted({b for r in results for b in r.blockers if b in TASK_CODES})
    if task_blockers:
        return AllocationAssessment(AllocationVerdict.TASK_UNWORKABLE,
                                    reason="the task cannot be worked: "
                                           + ", ".join(task_blockers))
    capable = tuple(r.aircraft_id for r in results
                    if not set(r.blockers) & STRUCTURAL_CODES)
    incapable = tuple(r.aircraft_id for r in results if r.aircraft_id not in capable)
    if capable:
        temporary = sorted({b for r in results if r.aircraft_id in capable
                            for b in r.blockers})
        return AllocationAssessment(
            AllocationVerdict.WAIT, capable, incapable,
            f"waiting for {', '.join(capable)} ({', '.join(temporary) or 'busy'})")
    return AllocationAssessment(
        AllocationVerdict.NO_CAPABLE_AIRCRAFT, (), incapable,
        "no mission aircraft has the capability this task needs"
        if results else "the mission has no aircraft")


@dataclass(frozen=True, slots=True)
class OwnershipOutcome:
    """Result of an ownership request (handover or operator request).

    A refusal is a value, not an exception, so the caller can persist the
    explanation even though ownership did not move.
    """

    accepted: bool
    code: str
    message: str
    drone_id: str | None = None
    sector_code: str | None = None
    task_id: uuid.UUID | None = None
    blockers: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "code": self.code, "message": self.message,
                "drone_id": self.drone_id, "sector_code": self.sector_code,
                "task_id": str(self.task_id) if self.task_id else None,
                "blockers": list(self.blockers)}


class _SeparationWait(Exception):  # noqa: N818 - control flow while building a plan
    """The flight cannot be kept apart from another aircraft yet."""

    def __init__(self, task_id: uuid.UUID, label: str, blocker: str, reason: str) -> None:
        super().__init__(reason)
        self.task_id, self.label, self.blocker, self.reason = task_id, label, blocker, reason


class _Refused(Exception):  # noqa: N818 - control flow inside a savepoint
    def __init__(self, code: str, message: str, blockers: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code, self.message, self.blockers = code, message, blockers


# ---------------------------------------------------------------------------
# summaries
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class OrchestrationSummary:
    mission_id: uuid.UUID
    created: int = 0
    existing: int = 0
    duplicates_suppressed: int = 0
    assigned: list[tuple[str, str]] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)
    #: Still waiting for a free aircraft; nothing changed, nothing written.
    waiting: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    followed: int = 0
    retried: int = 0
    failed: int = 0
    cancelled: int = 0
    recovery: list[str] = field(default_factory=list)
    step_failures: list[str] = field(default_factory=list)
    #: D4: work released from an out-of-service (or handed-off) aircraft.
    released: list[str] = field(default_factory=list)
    #: D4: committed as queued follow-on work (sector, aircraft).
    follow_on: list[tuple[str, str]] = field(default_factory=list)
    #: D4: queued work promoted after the active task ended.
    promoted: list[str] = field(default_factory=list)
    #: D4: dispatches verified from telemetry.
    verified: list[str] = field(default_factory=list)
    #: E4: re-look lifecycle ("<label>: <what happened>").
    relooks: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.created or self.assigned or self.queued or self.blocked
                    or self.followed or self.retried or self.failed or self.cancelled
                    or self.recovery or self.step_failures or self.released
                    or self.follow_on or self.promoted or self.verified or self.relooks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mission_id": str(self.mission_id), "created": self.created,
            "existing": self.existing, "duplicates_suppressed": self.duplicates_suppressed,
            "assigned": [list(a) for a in self.assigned], "queued": self.queued,
            "waiting": self.waiting, "blocked": self.blocked, "followed": self.followed,
            "retried": self.retried,
            "failed": self.failed, "cancelled": self.cancelled, "recovery": self.recovery,
            "step_failures": self.step_failures, "released": self.released,
            "follow_on": [list(f) for f in self.follow_on], "promoted": self.promoted,
            "verified": self.verified, "relooks": self.relooks,
        }


SessionFactory = Callable[[], contextlib.AbstractAsyncContextManager[AsyncSession | None]]


def _default_session_factory() -> contextlib.AbstractAsyncContextManager[AsyncSession | None]:
    from app.database.session import session_scope_optional

    return session_scope_optional()


# ---------------------------------------------------------------------------
# the orchestrator
# ---------------------------------------------------------------------------
class MissionOrchestrator:
    def __init__(
        self,
        tasks: Any,
        assignment: Any,
        search: Any,
        fleet: Any,
        events: Any,
        bus: Any,
        *,
        session_factory: SessionFactory | None = None,
        interval_s: float = 5.0,
        retry_cooldown_s: float = 30.0,
        provenance: Provenance = Provenance.LIVE,
        clock: Callable[[], datetime] | None = None,
        journal: Any | None = None,
        availability: Callable[[str], Any] | None = None,
        lock_timeout_ms: int = 3000,
        airspace: Callable[[str], Any] | None = None,
        endurance: Callable[[float | None, float | None], EnduranceVerdict] | None = None,
        missions: Any | None = None,
        dispatch_timeout_s: float = 60.0,
        survivors: Any | None = None,
        geofence: Any | None = None,
        relook: RelookPolicy | None = None,
        relook_accuracy_limit_m: float = 30.0,
        delivery_flight: DeliveryFlightConfig | None = None,
        delivery_cruise_speed_mps: float = 8.0,
    ) -> None:
        self._tasks = tasks
        self._assignment = assignment
        self._search = search
        self._fleet = fleet
        self._events = events
        self._bus = bus
        self._session_factory = session_factory or _default_session_factory
        self._interval_s = interval_s
        self._retry_cooldown = timedelta(seconds=retry_cooldown_s)
        self._provenance = provenance
        self._clock = clock or (lambda: datetime.now(UTC))
        #: Durable start journal: a mission with an active execution is left
        #: alone (start owns it until its outcome is persisted).
        self._journal = journal
        #: drone_id -> reassignment-tracker availability (AIRCRAFT_UNAVAILABLE).
        self._availability = availability
        self._lock_timeout_ms = int(lock_timeout_ms)
        #: D4: drone_id -> evidence that a lost aircraft has left the area
        #: (``status`` PASS/WARN/..., ``reason``). None = no source: never clear.
        self._airspace = airspace
        #: D4: (battery %, remaining route m) -> EnduranceVerdict. None = no model.
        self._endurance = endurance
        #: D4: MissionManager, for gated in-flight dispatch. None = no dispatch.
        self._missions = missions
        self._dispatch_timeout = timedelta(seconds=dispatch_timeout_s)
        #: E4: SurvivorManager (counted sightings, LOST). None = no re-look.
        self._survivors = survivors
        #: E4: GeofenceService; a re-look pattern is dispatched only when every
        #: point is shown inside the mission fence. None = never dispatched.
        self._geofence = geofence
        self._relook = relook or RelookPolicy()
        #: E4: the confirmation accuracy limit; a worse fix is re-looked lower.
        self._relook_limit_m = float(relook_accuracy_limit_m)
        #: Principal the dispatch commands are attributed to (set by the container).
        self.system_principal: Any | None = None
        #: Stage F2: the shape of a delivery flight (drop height, hold window).
        self._delivery_flight = delivery_flight or DeliveryFlightConfig()
        self._delivery_cruise_mps = float(delivery_cruise_speed_mps)
        #: Stage F: DeliveryManager, for the delivery record linked to each
        #: delivery task (set by the container). None = deliveries wait.
        self.deliveries: Any | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._dirty: set[uuid.UUID] = set()
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        #: Mission -> when its current run of failed passes began (R-2).
        self._pass_failures: dict[uuid.UUID, datetime] = {}
        #: Mission -> its dispatch running in the background (M-2, W-7).
        self._dispatch_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}

    # ------------------------------------------------------------ lifecycle
    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    def register(self) -> None:
        """Bus events only mark a mission for a look; the loop does the work."""
        for event_type in (EventType.SEARCH_SECTOR_UPDATED, EventType.MISSION_STATE_CHANGED,
                           EventType.SECTOR_REASSIGNMENT_UPDATED,
                           EventType.SURVIVOR_CONFIRMED):
            self._bus.on(event_type, self._on_hint)

    async def _on_hint(self, event: Any) -> None:
        mission_id = _to_uuid(getattr(event, "mission_id", None))
        if mission_id is None:
            return
        self._dirty.add(mission_id)
        self._wake.set()

    async def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop(), name="mission-orchestrator")

    async def stop(self) -> None:
        task, self._loop_task = self._loop_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # In-flight dispatches end as they did when they ran inside the loop:
        # cancelled; restart recovery marks an interrupted send UNCERTAIN.
        pending, self._dispatch_tasks = list(self._dispatch_tasks.values()), {}
        for job in pending:
            job.cancel()
        for job in pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job

    async def _loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval_s)
            self._wake.clear()
            dirty, self._dirty = self._dirty, set()
            try:
                watched = set(await self._missions_to_watch())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the missions hinted this pass are still passed
                logger.error("orchestrator_watch_list_failed", error=str(exc),
                             error_type=type(exc).__name__)
                watched = set()
            for mission_id in sorted(dirty | watched, key=str):
                await self._pass_one(mission_id)

    async def _pass_one(self, mission_id: uuid.UUID) -> None:
        """Reconcile, then dispatch, one mission -- isolated from the others.

        R-2: an unexpected error in one mission never stops the pass for the
        rest. The failing mission sends nothing new this pass, and the operator
        is told once per failure streak, durably, that its automatic handling
        is not running.

        M-2 (W-7): the dispatch (uploads, read-backs, starts: seconds per
        aircraft) runs as this mission's own background task, so it never
        holds up the other missions. While it runs, this mission is skipped:
        it waits for its dispatch exactly as it did when the two ran in line.
        """
        running = self._dispatch_tasks.get(mission_id)
        if running is not None and not running.done():
            return
        try:
            await self.reconcile(mission_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._pass_failed(mission_id, exc)
            return
        if self._missions is None:
            self._pass_failures.pop(mission_id, None)
            return
        self._dispatch_tasks[mission_id] = asyncio.create_task(
            self._dispatch_in_background(mission_id), name=f"dispatch-{mission_id}")

    async def _dispatch_in_background(self, mission_id: uuid.UUID) -> None:
        try:
            await self.dispatch_pending(mission_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._pass_failed(mission_id, exc)
            return
        self._pass_failures.pop(mission_id, None)

    async def _pass_failed(self, mission_id: uuid.UUID, exc: Exception) -> None:
        started = self._pass_failures.setdefault(mission_id, self._clock())
        logger.error("orchestrator_mission_pass_failed", mission_id=str(mission_id),
                     error=str(exc), error_type=type(exc).__name__,
                     failing_since=started.isoformat(), exc_info=exc)
        try:
            async with self._session_factory() as session:
                if session is None:
                    return
                await self._decide_once(
                    session, mission_id, DecisionKind.MISSION_RECOVERY_REQUIRED,
                    Outcome.BLOCKED,
                    "Automatic handling of this mission is NOT running (internal error "
                    f"{type(exc).__name__}); loss handling, re-looks and new plans are "
                    "stopped for it -- watch the aircraft and Abort/Recall if needed",
                    code=PASS_FAILED_CODE, since=started,
                    evidence={"error_type": type(exc).__name__,
                              "failing_since": started.isoformat()})
        except asyncio.CancelledError:
            raise
        except Exception as record_exc:  # logged above; never stops the loop
            logger.error("orchestrator_pass_failure_not_recorded", mission_id=str(mission_id),
                         error=str(record_exc), error_type=type(record_exc).__name__)

    async def _missions_to_watch(self) -> list[uuid.UUID]:
        async with self._session_factory() as session:
            if session is None:
                return []
            open_work = select(MissionTask.mission_id).where(
                MissionTask.state.not_in(TASK_TERMINAL_STATES))
            live = select(Mission.id).where(Mission.state.in_(FOLLOWING_MISSION_STATES))
            rows = await session.execute(open_work.union(live))
            return [r[0] for r in rows.all()]

    def _lock(self, mission_id: uuid.UUID) -> asyncio.Lock:
        return self._locks.setdefault(str(mission_id), asyncio.Lock())

    # ---------------------------------------------------------- start hook
    async def prepare_execution(
        self, session: AsyncSession, mission: Mission,
    ) -> OrchestrationSummary:
        """Create and assign the mission's search tasks inside the start transaction.

        Only reachable from ``MissionManager.start`` after the execution gate
        and preflight have passed. Idempotent: a second start of the same
        mission finds the open tasks and creates none.
        """
        if mission.state is not MissionState.PRECHECK:
            raise ConflictError(
                f"Orchestration starts only from PRECHECK (mission is {mission.state})",
                code="ORCHESTRATION_NOT_STARTABLE")
        summary = OrchestrationSummary(mission.id)
        async with self._lock(mission.id):
            await session.execute(
                select(Mission.id).where(Mission.id == mission.id).with_for_update())
            sectors = await self._sectors(session, mission.id)
            routed = await self._routed_sector_ids(session, mission.id)
            open_by_sector = {t.sector_id: t for t in await self._open_tasks(session, mission.id)
                              if t.sector_id is not None}

            for sector in sectors.values():
                if sector.state not in PLANNED_SECTOR_STATES:
                    continue
                if sector.id in open_by_sector:
                    summary.existing += 1
                    continue
                await self._create_search_task(session, mission, sector,
                                               sector.id in routed, summary)

            await self._allocate_all(session, mission, summary)
            await self._release_unheld(session, mission, summary)
            await self._sync_fleet_pointers(session, mission.id)
            await self._decide(
                session, mission.id, DecisionKind.MISSION_SCHEDULED, Outcome.APPLIED,
                f"Orchestration started: {summary.created} task(s) created, "
                f"{summary.existing} already open, {len(summary.assigned)} assigned, "
                f"{len(summary.queued)} queued, {len(summary.blocked)} blocked",
                evidence={"policy_version": POLICY_VERSION, **summary.as_dict()})
        return summary

    # ------------------------------------------------------------ reconcile
    async def reconcile(self, mission_id: uuid.UUID) -> OrchestrationSummary | None:
        """One consistent pass over one mission, in its own transaction.

        Returns None when the database is unavailable or the mission row is
        locked by another workflow (e.g. a start in progress); the next pass
        tries again.
        """
        async with self._lock(mission_id):
            try:
                async with self._session_factory() as session:
                    if session is None:
                        return None
                    await self._bound_lock_waits(session)
                    mission = (await session.execute(
                        select(Mission).where(Mission.id == mission_id)
                        .with_for_update(skip_locked=True)
                        .execution_options(populate_existing=True))).scalars().first()
                    if mission is None:
                        return None
                    if await self._execution_active(session, mission.id):
                        # A start is between durable checkpoints; it owns the
                        # mission until its outcome is persisted.
                        return OrchestrationSummary(mission.id)
                    summary = await self._reconcile_locked(session, mission)
            except DBAPIError as exc:
                # Contention (e.g. a deadlock with the progress monitor) or an
                # outage: the transaction rolled back as a whole; retry later.
                logger.warning("orchestrator_reconcile_rolled_back",
                               mission_id=str(mission_id), error=str(exc.orig or exc))
                return None
        if summary.changed:
            logger.info("orchestrator_reconciled", **summary.as_dict())
        return summary

    async def _reconcile_locked(
        self, session: AsyncSession, mission: Mission,
    ) -> OrchestrationSummary:
        summary = OrchestrationSummary(mission.id)
        sectors = await self._sectors(session, mission.id, lock=True)
        tasks = await self._open_tasks(session, mission.id, lock=True)

        if mission.state in MISSION_TERMINAL_STATES:
            for task_id, sector_id in [(t.id, t.sector_id) for t in tasks]:
                await self._cancel(session, mission, task_id, sector_id, summary)
            await self._sync_delivery_records(session, mission, summary)
            return summary
        if mission.state not in FOLLOWING_MISSION_STATES:
            return summary  # DRAFT / READY: nothing has started

        # Ids, not ORM objects: a rolled-back step expires what it touched.
        refs = [(t.id, t.task_type, t.sector_id) for t in tasks]
        for task_id, task_type, sector_id in refs:
            if task_type is TaskType.SEARCH_SECTOR and sector_id in sectors:
                await self._follow(session, mission, task_id, sector_id, summary)

        await self._verify_dispatches(session, mission, summary)
        await self._recover_lost_owners(session, mission, summary)
        await self._watch_endurance(session, mission, summary)
        await self._promote_queued(session, mission, summary)
        await self._watch_lost_aircraft(session, mission, summary)
        await self._follow_relooks(session, mission, summary)
        # Before this pass's endings: a failed delivery is on record first.
        await self._retry_deliveries(session, mission, summary)
        await self._follow_deliveries(session, mission, summary)
        await self._sync_delivery_records(session, mission, summary)
        if mission.state in ALLOCATING_MISSION_STATES:
            for task_id, task_type, sector_id in refs:
                if task_type is TaskType.VERIFY_DETECTION:
                    continue  # a re-look ends instead (bounded attempts, E4)
                await self._retry(session, mission, task_id, sector_id, summary)
            await self._survivor_work(session, mission, summary)
            await self._relook_work(session, mission, summary)
            await self._allocate_relooks(session, mission, summary)
            await self._allocate_deliveries(session, mission, summary)
            await self._allocate_all(session, mission, summary)
        await self._sync_fleet_pointers(session, mission.id)
        return summary

    # -------------------------------------------------------------- creation
    async def _create_search_task(
        self, session: AsyncSession, mission: Mission, sector: SearchSector, routed: bool,
        summary: OrchestrationSummary,
    ) -> None:
        sector_id, code = sector.id, sector.sector_code

        async def create() -> None:
            task = await self._tasks.create(
                session, mission.id, TaskType.SEARCH_SECTOR, sector=sector,
                reason=f"planned sector {code} needs coverage",
                evidence={"source": "mission_start", "policy_version": POLICY_VERSION})
            if not routed:
                if sector.assigned_drone_uuid is not None:
                    await self._search.release(session, sector, "sector has no route")
                await self._tasks.transition(session, task, TaskState.BLOCKED,
                                             reason="sector has no route to fly",
                                             sector_code=code)
                await self._search.block(session, sector,
                                         SECTOR_BLOCK_PREFIX + "sector has no route to fly")
                summary.blocked.append(code)
            elif sector.state is SectorState.BLOCKED:
                await self._tasks.transition(
                    session, task, TaskState.BLOCKED, sector_code=code,
                    reason=f"sector blocked: {sector.blocked_reason or 'no reason recorded'}")
                summary.blocked.append(code)

        failure = await self._savepoint(session, create)
        if failure is None:
            summary.created += 1
            return
        if _is_unique_violation(failure):
            summary.duplicates_suppressed += 1
            await self._decide(session, mission.id, DecisionKind.ORCHESTRATION_EVENT_IGNORED,
                               Outcome.REJECTED,
                               f"sector {code} already has an open task; duplicate not created",
                               sector_code=code, evidence={"sector_id": str(sector_id)})
            return
        await self._step_failed(session, mission.id, f"creating the task for sector {code}",
                                failure, summary, sector_code=code)

    async def _survivor_work(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Delivery work exists only for a survivor confirmed by detection evidence.

        The task is the required work; ``_allocate_deliveries`` gives it to an
        eligible aircraft that carries a kit (Stage F).
        """
        survivors = (await session.execute(
            select(Survivor).where(Survivor.mission_id == mission.id,
                                   Survivor.state.in_(CONFIRMED_STATES))
            .order_by(Survivor.id))).scalars().all()
        if not survivors:
            return
        has_task = set((await session.execute(
            select(MissionTask.survivor_id).where(
                MissionTask.mission_id == mission.id,
                MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT,
                MissionTask.survivor_id.isnot(None)))).scalars().all())
        for survivor in survivors:
            if survivor.id in has_task:
                continue
            evidence = await detection_confirmed(session, survivor.id, mission.id)
            if not evidence.valid:
                logger.debug("orchestrator_survivor_not_eligible",
                             survivor_id=str(survivor.id), code=evidence.code)
                continue
            survivor_id = survivor.id

            async def create(sid: uuid.UUID = survivor_id, n: int = evidence.accepted_detections,
                             ) -> None:
                task = await self._tasks.create(
                    session, mission.id, TaskType.DELIVER_SURVIVOR_KIT, survivor_id=sid,
                    reason="survivor confirmed by detection evidence needs a kit",
                    evidence={"confirmation": "DETECTION_EVIDENCE", "accepted_detections": n,
                              "policy_version": POLICY_VERSION})
                await record_decision(
                    self._events, session, mission.id,
                    Decision(kind=DecisionKind.DELIVERY_TASK_CREATED, outcome=Outcome.APPLIED,
                             reason="survivor confirmed by detection evidence; a kit delivery "
                                    "is required",
                             task_id=task.id, survivor_id=sid,
                             evidence={"code": "DELIVERY_REQUIRED", "accepted_detections": n}),
                    provenance=self._provenance)

            failure = await self._savepoint(session, create)
            if failure is None:
                summary.created += 1
            elif _is_unique_violation(failure):
                summary.duplicates_suppressed += 1
            else:
                await self._step_failed(session, mission.id, "creating survivor delivery work",
                                        failure, summary)

    # ------------------------------------------------- E4: automatic re-look
    async def _relook_work(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """One re-look task per survivor still VALIDATING (Stage E4).

        A failed re-look is retried through the task service (FAILED ->
        PENDING, counted on the task), so there is never more than one open.
        Bounded: ``max_attempts`` per survivor, counted again only after a new
        detection reopened a LOST survivor (and never more than the task
        service's retry limit allows). When the last attempt has failed, the
        survivor is recorded LOST with every attempt and the task cancelled.
        Nothing here confirms a survivor: only a new counted sighting can,
        through the detection evidence rules."""
        if (self._survivors is None or self._relook.max_attempts <= 0
                or mission.state not in DISPATCH_MISSION_STATES):
            return
        limit = min(self._relook.max_attempts, self._tasks.max_retries + 1)
        ids = (await session.execute(
            select(Survivor.id).where(Survivor.mission_id == mission.id,
                                      Survivor.state == SurvivorState.VALIDATING)
            .order_by(Survivor.id))).scalars().all()
        if not ids:
            return
        by_survivor: dict[uuid.UUID, list[MissionTask]] = {}
        for task in await self._verify_tasks(session, mission.id):
            by_survivor.setdefault(task.survivor_id, []).append(task)
        for survivor_id in ids:
            survivor = await self._reload_survivor(session, survivor_id)
            if survivor is None or survivor.state is not SurvivorState.VALIDATING:
                continue
            tasks = _attempts_since_reopen(survivor, by_survivor.get(survivor_id, []))
            used = sum(t.attempt + 1 for t in tasks)
            current = next((t for t in tasks if t.state not in TASK_TERMINAL_STATES), None)
            if current is not None and current.state is not TaskState.FAILED:
                continue  # in progress
            if used >= limit:
                await self._mark_lost(session, mission, survivor, current, tasks, summary)
                continue
            if current is not None:
                if self._clock() - (current.state_changed_at
                                    or self._clock()) >= self._retry_cooldown:
                    await self._retry_relook(session, mission, survivor, current, used + 1,
                                             limit, summary)
                continue
            await self._create_relook(session, mission, survivor, used + 1, limit, summary)

    async def _relook_info(
        self, session: AsyncSession, survivor: Survivor, attempt: int, limit: int,
    ) -> tuple[dict[str, Any], int]:
        """What the re-look starts from: who has sighted the survivor and which
        sightings already count, so only a *new* one can end it."""
        sightings = await self._survivors.sighting_evidence(session, survivor)
        return ({"created_at": self._clock().isoformat(), "attempt": attempt,
                 "max_attempts": limit, "survivor_code": survivor.survivor_code,
                 "seen_by": sorted({s.drone for s in sightings}),
                 "sightings_before": [[s.drone, s.track] for s in sightings],
                 "location_accuracy_m": survivor.location_accuracy_m,
                 "accuracy_limit_m": self._relook_limit_m}, len(sightings))

    async def _retry_relook(
        self, session: AsyncSession, mission: Mission, survivor: Survivor, task: MissionTask,
        attempt: int, limit: int, summary: OrchestrationSummary,
    ) -> None:
        previous = dict((task.evidence or {}).get("relook") or {})
        info, _ = await self._relook_info(session, survivor, attempt, limit)
        info["history"] = [*previous.get("history", []),
                           {k: previous.get(k) for k in ("attempt", "outcome", "ended_at")}]
        label = _relook_label(task)

        async def retry() -> None:
            if (task.evidence or {}).get("dispatch"):
                await self._tasks.annotate(session, task, "dispatch", None,
                                           reason=f"{label}: previous attempt ended")
            await self._tasks.annotate(session, task, "relook", info,
                                       reason=f"{label}: attempt {attempt} of {limit}")
            await self._tasks.transition(
                session, task, TaskState.PENDING,
                reason=f"{label}: automatic re-look attempt {attempt} of {limit}")

        if await self._run_step(session, mission.id, f"retrying {label}", retry, summary,
                                task_id=task.id, recover=False):
            summary.retried += 1
            summary.relooks.append(f"{label}: attempt {attempt}")

    async def _create_relook(
        self, session: AsyncSession, mission: Mission, survivor: Survivor, attempt: int,
        limit: int, summary: OrchestrationSummary,
    ) -> None:
        code, survivor_id = survivor.survivor_code, survivor.id
        accuracy = survivor.location_accuracy_m
        info, counted = await self._relook_info(session, survivor, attempt, limit)
        why = (f"{counted} counted sighting(s)" if accuracy is not None
               and accuracy <= self._relook_limit_m else
               f"{counted} counted sighting(s), located to "
               + (f"+/-{accuracy:.0f} m" if accuracy is not None else "an unknown accuracy"))

        async def create() -> None:
            await self._tasks.create(
                session, mission.id, TaskType.VERIFY_DETECTION, survivor_id=survivor_id,
                reason=f"{code} is not confirmed ({why}); automatic re-look "
                       f"{attempt} of {limit}",
                evidence={"policy_version": RELOOK_POLICY_VERSION, "relook": info})

        failure = await self._savepoint(session, create)
        if failure is None:
            summary.created += 1
            summary.relooks.append(f"re-look {code}: attempt {attempt} created")
        elif _is_unique_violation(failure):
            summary.duplicates_suppressed += 1
        else:
            await self._step_failed(session, mission.id, f"creating the re-look for {code}",
                                    failure, summary)

    async def _mark_lost(
        self, session: AsyncSession, mission: Mission, survivor: Survivor,
        current: MissionTask | None, tasks: list[MissionTask], summary: OrchestrationSummary,
    ) -> None:
        sightings = await self._survivors.sighting_evidence(session, survivor)
        code = survivor.survivor_code
        record = []
        for t in tasks:
            info = (t.evidence or {}).get("relook") or {}
            for entry in [*info.get("history", []),
                          {k: info.get(k) for k in ("attempt", "outcome", "ended_at")}]:
                record.append({"task_id": str(t.id), **entry})
        attempts = tasks
        reason = (f"not confirmed after {len(record)} automatic re-look attempt(s); "
                  f"{len(sightings)} counted sighting(s)")

        async def lose() -> None:
            if current is not None:
                await self._tasks.transition(session, current, TaskState.CANCELLED,
                                             reason=f"{_relook_label(current)}: attempts "
                                                    "exhausted; survivor recorded LOST")
            await self._survivors.transition(
                session, survivor, SurvivorState.LOST, reason=reason,
                evidence={"policy_version": RELOOK_POLICY_VERSION, "attempts": record,
                          "counted_sightings": len(sightings),
                          "location_accuracy_m": survivor.location_accuracy_m,
                          "counts_as_evidence": False})
            await record_decision(
                self._events, session, mission.id,
                Decision(kind=DecisionKind.TASK_FAILED, outcome=Outcome.APPLIED,
                         reason=f"{code} {reason}; recorded LOST (a new detection reopens it)",
                         task_id=attempts[-1].id if attempts else None,
                         survivor_id=survivor.id,
                         evidence={"code": "RELOOK_EXHAUSTED", "attempts": record,
                                   "policy_version": RELOOK_POLICY_VERSION}),
                provenance=self._provenance)

        if await self._run_step(session, mission.id, f"recording {code} lost", lose, summary):
            summary.relooks.append(f"re-look {code}: LOST after {len(record)} attempt(s)")

    async def _allocate_relooks(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        if mission.state not in DISPATCH_MISSION_STATES:
            return
        waiting = sorted((t for t in await self._open_tasks(session, mission.id)
                          if t.task_type is TaskType.VERIFY_DETECTION
                          and t.state in UNHELD_STATES), key=task_order_key)
        for task_id in [t.id for t in waiting]:
            await self._allocate_relook(session, mission, task_id, summary)

    async def _allocate_relook(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        """D2 decides who is eligible; among D2's ranked eligible aircraft one
        that has not sighted this survivor yet is preferred (independence),
        and D2 re-judges that choice. Committed in flight, so the gated D4
        dispatch is the only way it is ever flown."""
        task = await self._reload_task(session, task_id)
        if task.state not in UNHELD_STATES:
            return
        label = _relook_label(task)
        if not await self._airspace_clear(session, mission, task, None, summary):
            return
        recommendation = await self._assignment.preview(
            session, mission.id, task.id, allow_follow_on=True)
        seen_by = ((task.evidence or {}).get("relook") or {}).get("seen_by") or []
        choice = choose_relook_aircraft(recommendation.ranking, seen_by)
        if choice is not None and choice.drone_uuid != recommendation.selected_drone_uuid:
            recommendation = await self._assignment.recommend_for(
                session, mission.id, task.id, choice.aircraft_id, allow_follow_on=True)

        if recommendation.selected_drone_uuid is None:
            if task.state is not TaskState.PENDING:
                async def queue() -> None:
                    if task.state is TaskState.REASSIGNED:
                        await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                                     reason="looking for a new owner")
                    if task.state is TaskState.ELIGIBILITY_CHECK:
                        await self._tasks.transition(
                            session, task, TaskState.PENDING,
                            reason=f"queued: {recommendation.explanation}"[:250])

                if not await self._run_step(session, mission.id, f"queueing {label}", queue,
                                            summary, task_id=task.id, recover=False):
                    return
                task = await self._reload_task(session, task.id)
            summary.waiting.append(label)
            await self._decide_once(
                session, mission.id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
                f"{label} waits for an eligible aircraft: {recommendation.explanation}",
                code="RELOOK_WAITING_FOR_AIRCRAFT", task_id=task.id,
                since=task.state_changed_at,
                evidence={"rejected": [{"aircraft_id": c.aircraft_id,
                                        "blockers": list(c.blockers)}
                                       for c in recommendation.rejected]})
            return

        committed: dict[str, Any] = {}

        async def assign() -> None:
            if task.state in (TaskState.PENDING, TaskState.REASSIGNED):
                await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                             reason="checking mission aircraft eligibility")
            outcome = await self._assignment.commit(session, mission.id, recommendation)
            committed["outcome"] = outcome
            if not outcome.committed:
                await self._tasks.transition(session, task, TaskState.PENDING,
                                             reason=f"assignment deferred: {outcome.code}")
                return
            drone_id = recommendation.selected_aircraft_id
            independent = str(recommendation.selected_drone_uuid) not in {
                str(s) for s in seen_by}
            await self._tasks.annotate(
                session, task, "dispatch",
                {"state": str(DispatchState.REQUIRED), "drone_id": drone_id,
                 "at": self._clock().isoformat(), "follow_on": outcome.code == "QUEUED"},
                reason=f"re-look committed to {drone_id}; plan must be dispatched")
            await self._decide(
                session, mission.id, DecisionKind.AIRCRAFT_SELECTED, Outcome.APPLIED,
                f"{label} given to {drone_id}: "
                + ("an aircraft that has not sighted it yet" if independent else
                   "a revisit by an aircraft that already sighted it (counts only after "
                   "the independence gap)"),
                drone_id=drone_id, task_id=task.id,
                evidence={"code": "RELOOK_ASSIGNED", "independent_aircraft": independent,
                          "seen_by": list(seen_by), "policy_version": RELOOK_POLICY_VERSION})

        if not await self._run_step(session, mission.id, f"assigning {label}", assign, summary,
                                    task_id=task.id, recover=False):
            return
        outcome = committed.get("outcome")
        if outcome is not None and outcome.committed:
            pair = (label, recommendation.selected_aircraft_id or "")
            (summary.follow_on if outcome.code == "QUEUED" else summary.assigned).append(pair)
        elif outcome is not None:
            summary.queued.append(label)

    # ------------------------------------------------- Stage F: delivery
    async def _allocate_deliveries(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        if mission.state not in DISPATCH_MISSION_STATES or self.deliveries is None:
            return
        waiting = [t for t in await self._open_tasks(session, mission.id)
                   if t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                   and t.state in UNHELD_STATES]
        # Tasks created in one pass share created_at, so the task id would
        # decide who gets a scarce kit. Instead, at equal priority the
        # survivor confirmed first is served first (then by code), so the
        # order is fixed and can be explained.
        latest = datetime.max.replace(tzinfo=UTC)
        confirmed: dict[uuid.UUID, tuple[datetime, str]] = {}
        for t in waiting:
            s = await self._reload_survivor(session, t.survivor_id)
            confirmed[t.id] = ((s.confirmed_at or s.first_detected_at or latest,
                                s.survivor_code) if s is not None else (latest, ""))
        waiting.sort(key=lambda t: (-t.priority, *confirmed[t.id], task_order_key(t)))
        for task_id in [t.id for t in waiting]:
            await self._allocate_delivery(session, mission, task_id, summary)

    async def _allocate_delivery(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        """D2 picks an eligible aircraft that still carries a kit (the
        pre-Start checklist, one kit per sortie). It must be free: a kit
        delivery is never queued behind other work. Committed together with
        the linked delivery record, so both exist or neither does."""
        task = await self._reload_task(session, task_id)
        if task.state not in UNHELD_STATES:
            return
        survivor = await self._reload_survivor(session, task.survivor_id)
        label = _delivery_label(task, survivor)
        info = dict((task.evidence or {}).get("delivery") or {})
        recommendation = None
        if info.get("again"):
            # F5: the aircraft of the last attempt, while it is still flying
            # with its kit. It needs no separation from itself.
            if self._may_fly_again(info):
                recommendation = await self._assignment.preview(
                    session, mission.id, task.id, allow_follow_on=False)
            if (recommendation is None
                    or str(recommendation.selected_drone_uuid) != info["again"]):
                why = recommendation.explanation if recommendation else "no longer flying its plan"
                recommendation = None
                info.pop("again")

                async def others() -> None:
                    await self._tasks.annotate(
                        session, task, "delivery", info,
                        reason=f"{label}: {info.get('drone_id')} cannot try again ({why}); "
                               "another aircraft is needed"[:250])

                if not await self._run_step(session, mission.id, f"opening {label}", others,
                                            summary, task_id=task.id, recover=False):
                    return
                task = await self._reload_task(session, task.id)
        if recommendation is None:
            if not await self._airspace_clear(session, mission, task, None, summary):
                return
            recommendation = await self._assignment.preview(
                session, mission.id, task.id, allow_follow_on=False)
        if recommendation.selected_drone_uuid is None:
            if task.state is not TaskState.PENDING:
                async def queue() -> None:
                    if task.state is TaskState.REASSIGNED:
                        await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                                     reason="looking for a new owner")
                    if task.state is TaskState.ELIGIBILITY_CHECK:
                        await self._tasks.transition(
                            session, task, TaskState.PENDING,
                            reason=f"queued: {recommendation.explanation}"[:250])

                if not await self._run_step(session, mission.id, f"queueing {label}", queue,
                                            summary, task_id=task.id, recover=False):
                    return
                task = await self._reload_task(session, task.id)
            summary.waiting.append(label)
            await self._decide_once(
                session, mission.id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
                f"{label} waits for an eligible aircraft carrying a kit: "
                f"{recommendation.explanation}",
                code="DELIVERY_WAITING_FOR_AIRCRAFT", task_id=task.id,
                since=task.state_changed_at,
                evidence={"rejected": [{"aircraft_id": c.aircraft_id,
                                        "blockers": list(c.blockers)}
                                       for c in recommendation.rejected]})
            return

        facts = await task_facts(session, task)
        kits = await kit_evidence(session, mission.id)
        committed: dict[str, Any] = {}

        async def assign() -> None:
            if task.state in (TaskState.PENDING, TaskState.REASSIGNED):
                await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                             reason="checking mission aircraft eligibility")
            outcome = await self._assignment.commit(session, mission.id, recommendation)
            committed["outcome"] = outcome
            if not outcome.committed:
                await self._tasks.transition(session, task, TaskState.PENDING,
                                             reason=f"assignment deferred: {outcome.code}")
                return
            drone_id = recommendation.selected_aircraft_id or ""
            record = await self.deliveries.open_orchestrated(
                session, mission, task.survivor_id, drone_id, kit_mass_g=facts.payload_mass_g,
                evidence={"mission_task_id": str(task.id),
                          "eligibility": recommendation.explanation[:500]})
            task.delivery_task_id = record.id
            await self._tasks.annotate(
                session, task, "delivery",
                {"state": "ALLOCATED", "drone_id": drone_id,
                 "drone_uuid": str(recommendation.selected_drone_uuid),
                 "history": attempt_history(info),
                 # F5: only valid while airborne; re-checked at dispatch.
                 "airborne_retry": info.get("again") is not None,
                 "delivery_task_id": str(record.id), "task_code": record.task_code,
                 "kit_approval_id": str(kits.approval_id) if kits.approval_id else None,
                 "kit_mass_g": facts.payload_mass_g, "at": self._clock().isoformat()},
                reason=f"{label} committed to {drone_id} as {record.task_code}")
            await self._tasks.annotate(
                session, task, "dispatch",
                {"state": str(DispatchState.REQUIRED), "drone_id": drone_id,
                 "at": self._clock().isoformat(), "follow_on": False},
                reason=f"{label}: delivery plan must be dispatched")
            await self._decide(
                session, mission.id, DecisionKind.DELIVERY_AIRCRAFT_SELECTED, Outcome.APPLIED,
                f"{label} given to {drone_id} ({record.task_code}): eligible and carrying a "
                "kit", drone_id=drone_id, task_id=task.id,
                evidence={"code": "DELIVERY_ASSIGNED", "delivery_task_id": str(record.id),
                          "kit_mass_g": facts.payload_mass_g})

        if not await self._run_step(session, mission.id, f"assigning {label}", assign, summary,
                                    task_id=task.id, recover=False):
            return
        outcome = committed.get("outcome")
        if outcome is not None and outcome.committed:
            summary.assigned.append((label, recommendation.selected_aircraft_id or ""))
        elif outcome is not None:
            summary.queued.append(label)

    async def _follow_deliveries(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Each delivery being flown, from telemetry only (F2):

        * at the drop index, holding within the arrival radius and height band
          on a fresh position: the record goes AT_TARGET -- the release window
          is open (the release itself is F3);
        * past the drop index with no release commanded: the hold ended
          without a release; the task FAILED and the record with it. The kit
          is still aboard (not spent) and the aircraft is returning home;
        * past the drop index with a release that was never answered (F3): the
          task FAILED, the kit counted as used.

        A release left unsettled by a restart is settled first, whatever the
        telemetry: from the journal, then on the evidence of its moment (F4).

        A plan can be confirmed while the aircraft is still before its
        delivery part (an aircraft already in the air reports step 0 first):
        the task is started here once telemetry shows it inside that part."""
        for task in [t for t in await self._open_tasks(session, mission.id)
                     if t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                     and t.state is TaskState.ASSIGNED]:
            d = dict((task.evidence or {}).get("dispatch") or {})
            segment = _segment_for(d, task.id)
            if d.get("state") != DispatchState.VERIFIED or segment is None:
                continue
            drone_id = d.get("drone_id")
            progress = self._plan_progress(drone_id, d)
            if progress is None or progress.current < int(segment["start"]):
                continue

            async def started(t: MissionTask = task, dd: dict[str, Any] = d,
                              drone: str = drone_id or "", p: Any = progress) -> None:
                await self._delivery_started(session, mission, t, drone, dd, p)

            await self._run_step(session, mission.id,
                                 f"{_delivery_label(task, None)}: on its way", started,
                                 summary, task_id=task.id)
        for task in [t for t in await self._open_tasks(session, mission.id)
                     if t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                     and t.state is TaskState.IN_PROGRESS]:
            info = dict((task.evidence or {}).get("delivery") or {})
            if (info.get("release") or {}).get("state") == ReleaseState.SENDING:
                # The mission has no active execution here: the process stopped
                # between the checkpoints of a release.
                await self._resolve_release(session, mission, task.id, info, summary)
                task = await self._reload_task(session, task.id)
                info = dict((task.evidence or {}).get("delivery") or {})
            if (info.get("release") or {}).get("state") == ReleaseState.ACKNOWLEDGED:
                await self._decide_delivery(session, mission, task.id, summary)
                continue
            d = dict((task.evidence or {}).get("dispatch") or {})
            segment = _segment_for(d, task.id)
            if d.get("state") != DispatchState.VERIFIED or segment is None:
                continue
            drone_id = d.get("drone_id")
            label = _delivery_label(task, None)
            drop = int(segment["drop_index"])
            progress = self._plan_progress(drone_id, d)
            over = self._flight_over(drone_id, d)
            if over is not None and (progress is None or progress.current <= drop):
                if (info.get("release") or {}).get("state") == ReleaseState.UNCERTAIN:
                    await self._end_unknown_release(session, mission, task.id, summary)
                else:
                    await self._end_delivery(
                        session, mission, task.id, TaskState.FAILED, "FLIGHT_ABANDONED",
                        f"{drone_id} {over} before a release; the kit is still aboard", summary)
                continue
            verified = _parse_time(d.get("verified_at"))
            if verified is not None and (self._clock() - verified).total_seconds() > (
                    self._delivery_flight.overdue_after_s):
                await self._recovery_once(
                    session, mission.id, task.id, "DELIVERY_OVERDUE",
                    f"{label}: {drone_id} has been on this flight for over "
                    f"{self._delivery_flight.overdue_after_s:.0f} s without ending it; it may "
                    "still be flying the plan, so the work stays with it -- Abort/Recall if "
                    "it does not come home", summary, drone_id=drone_id)
            if progress is None:
                continue
            if progress.current == drop and not info.get("at_target_at"):
                arrival = self._arrival(drone_id or "", segment)
                if arrival is None:
                    continue

                async def arrived(t: MissionTask = task, ev: dict[str, Any] = arrival,
                                  info: dict[str, Any] = info) -> None:
                    await self._tasks.annotate(
                        session, t, "delivery",
                        {**info, "state": "AT_TARGET", "at_target_at": self._clock().isoformat(),
                         "arrival": ev},
                        reason="holding at the drop point; release window open")
                    if self.deliveries is not None and t.delivery_task_id is not None:
                        await self.deliveries.advance_orchestrated(
                            session, t.delivery_task_id, DeliveryState.AT_TARGET, ev)

                await self._run_step(session, mission.id, f"{label}: at the drop point",
                                     arrived, summary, task_id=task.id)
            elif progress.current > drop and not info.get("release_commanded_at"):
                await self._end_delivery(
                    session, mission, task.id, TaskState.FAILED, "HOLD_ENDED_NO_RELEASE",
                    "the hold over the survivor ended without a release; the kit is still "
                    "aboard and the aircraft is returning home", summary)
            elif (progress.current > drop
                  and (info.get("release") or {}).get("state") == ReleaseState.UNCERTAIN):
                await self._end_unknown_release(session, mission, task.id, summary)

    def _flight_over(self, drone_id: str | None, d: dict[str, Any]) -> str | None:
        """F5: live telemetry, received after the plan was seen flying, showing
        the aircraft no longer flies it: returning or landing by mode, or on
        the ground (once it has had time to take off). None = not shown."""
        verified = _parse_time(d.get("verified_at"))
        if not drone_id or verified is None:
            return None
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return None
        if not state.is_connected:
            return None
        mode, in_air = state.flight_mode, state.in_air
        if (mode.wall_at is not None and mode.wall_at > verified
                and meaning(mode.value) in (ModeMeaning.RETURNING, ModeMeaning.LANDING)):
            return f"left its plan ({mode.value})"
        if (in_air.value is False and in_air.wall_at is not None
                and in_air.wall_at - verified > self._dispatch_timeout):
            return "came down"
        return None

    def _may_fly_again(self, info: dict[str, Any]) -> bool:
        """F5: may the aircraft of the attempt that just ended try again? Only
        after a hold without a release, kit aboard, still flying its plan home.
        Not once it is down: it is never armed again by itself with people
        possibly at it. Not after its autopilot refused the release either."""
        last = (attempt_history(info) or [{}])[-1]
        if (last.get("outcome") != "HOLD_ENDED_NO_RELEASE" or last.get("release_commanded_at")
                or (last.get("release") or {}).get("state") == ReleaseState.REFUSED):
            return False
        try:
            state = self._fleet.state(last.get("drone_id") or "")
        except Exception:
            return False
        return bool(state.is_connected and state.in_air.value is True
                    and meaning(state.flight_mode.value) is ModeMeaning.PLAN)

    async def _retry_deliveries(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """F5: a failed delivery is flown again without being asked.

        Kit still aboard: the same aircraft while it is still flying, else
        another loaded one. Release commanded but not shown (user decision 5):
        another loaded aircraft brings a second kit. Bounded by flights and
        kits per survivor and by the task's retries. An aircraft that already
        tried does not try again, and the next one waits until the previous
        one is shown clear. With no kit left, or a limit reached, the task
        stays FAILED and the operator is told once."""
        if mission.state not in DISPATCH_MISSION_STATES or self.deliveries is None:
            return
        cfg = self._delivery_flight
        for task_id in [t.id for t in await self._open_tasks(session, mission.id)
                        if t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                        and t.state is TaskState.FAILED]:
            task = await self._reload_task(session, task_id)
            info = dict((task.evidence or {}).get("delivery") or {})
            survivor = await self._reload_survivor(session, task.survivor_id)
            if (not info.get("outcome") or survivor is None
                    or survivor.state is not SurvivorState.PENDING_DELIVERY):
                continue
            label = _delivery_label(task, survivor)
            drone_id, history = info.get("drone_id"), attempt_history(info)
            used = sum(1 for a in history if a.get("release_commanded_at"))
            if (len(history) >= cfg.max_flights_per_survivor
                    or used >= cfg.max_kits_per_survivor
                    or task.attempt >= self._tasks.max_retries):
                await self._recovery_once(
                    session, mission.id, task_id, "DELIVERY_ATTEMPTS_EXHAUSTED",
                    f"{label} is not shown delivered after {len(history)} flight(s) and {used} "
                    "kit(s) used; no further flight is sent automatically", summary,
                    drone_id=drone_id)
                continue
            again = info.get("drone_uuid") if self._may_fly_again(info) else None
            kits = await kit_evidence(session, mission.id)
            if again is None and not set(kits.available) - set(tried_by(info)):
                await self._recovery_once(
                    session, mission.id, task_id, "DELIVERY_NO_KIT_LEFT",
                    f"{label} is not shown delivered ({info['outcome']}) and no other aircraft "
                    "carries an unused kit", summary, drone_id=drone_id)
                continue
            owner = info.get("drone_uuid") or str(self._fleet.drone_uuid(drone_id))
            recovery = {"drone_id": drone_id, "drone_uuid": owner,
                        "trigger": info["outcome"],
                        "released_at": self._clock().isoformat(), "returning": True}
            fresh = {"state": "RETRY", "drone_id": drone_id, "task_code": info.get("task_code"),
                     "history": history, **({"again": again} if again else {})}
            second = bool(info.get("release_commanded_at"))
            what = ("a second kit is sent; the first may already be on the ground" if second
                    else f"{drone_id} still has its kit and tries again" if again
                    else "another aircraft takes a kit")
            reason = f"{label}: {info['outcome']}; {what}"[:250]

            async def retry(t: MissionTask = task, fresh: dict[str, Any] = fresh,
                            recovery: dict[str, Any] = recovery, reason: str = reason,
                            second: bool = second, flights: int = len(history),
                            used: int = used, drone_id: str | None = drone_id) -> None:
                if (t.evidence or {}).get("dispatch"):
                    await self._tasks.annotate(session, t, "dispatch", None, reason=reason)
                await self._tasks.annotate(session, t, "recovery", recovery, reason=reason)
                await self._tasks.annotate(session, t, "delivery", fresh, reason=reason)
                t.delivery_task_id = None  # the closed record is named in the history
                await self._tasks.transition(session, t, TaskState.PENDING, reason=reason)
                await self._decide(
                    session, mission.id, DecisionKind.RECOVERY_INITIATED, Outcome.APPLIED,
                    reason, drone_id=drone_id, task_id=t.id,
                    evidence={"code": "DELIVERY_SECOND_KIT" if second else "DELIVERY_RETRY",
                              "flights": flights, "kits_used": used})

            if await self._run_step(session, mission.id, f"retrying {label}", retry, summary,
                                    task_id=task_id, recover=False):
                summary.retried += 1

    async def _end_unknown_release(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        await self._end_delivery(
            session, mission, task_id, TaskState.FAILED, "RELEASE_OUTCOME_UNKNOWN",
            "a release was commanded but never answered; the kit may or may not have been "
            "dropped, so it is counted as used and the delivery is not claimed", summary)

    def _arrival(self, drone_id: str, segment: dict[str, Any]) -> dict[str, Any] | None:
        """Evidence of holding at the drop point: a fresh position within the
        arrival radius and the drop height band. None = not shown."""
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return None
        position = state.position.value
        if (position is None or not state.is_connected
                or self._fleet.policy.status("position", state.position)
                is not TelemetryStatus.FRESH or position.relative_altitude_m is None):
            return None
        target = segment.get("target") or {}
        distance = haversine_m(position.latitude, position.longitude,
                               float(target["latitude"]), float(target["longitude"]))
        height_error = abs(position.relative_altitude_m - float(segment["drop_height_m"]))
        cfg = self._delivery_flight
        if distance > cfg.arrival_radius_m or height_error > cfg.arrival_height_tolerance_m:
            return None
        return {"distance_m": round(distance, 2), "height_m": position.relative_altitude_m,
                "height_error_m": round(height_error, 2),
                "latitude": position.latitude, "longitude": position.longitude,
                "arrival_radius_m": cfg.arrival_radius_m}

    async def _end_delivery(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        to_state: TaskState, outcome: str, detail: str, summary: OrchestrationSummary,
        *, evidence: dict[str, Any] | None = None, delivered_at: datetime | None = None,
    ) -> None:
        """``delivered_at``: the accepted release, only for COMPLETED (F4)."""
        task = await self._reload_task(session, task_id)
        if task.state in TASK_TERMINAL_STATES:
            return
        if (to_state is TaskState.COMPLETED) != (delivered_at is not None):
            raise ValueError("a delivery is COMPLETED only with its release evidence")
        info = dict((task.evidence or {}).get("delivery") or {})
        label = _delivery_label(task, None)
        owner = (self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
                 if task.assigned_drone_uuid else None)
        kinds = {TaskState.COMPLETED: DecisionKind.TASK_COMPLETED,
                 TaskState.FAILED: DecisionKind.TASK_FAILED,
                 TaskState.CANCELLED: DecisionKind.TASK_CANCELLED}
        reason = f"{label}: {detail}"[:250]

        async def end() -> None:
            await self._tasks.annotate(
                session, task, "delivery",
                {**info, "outcome": outcome, "ended_at": self._clock().isoformat(),
                 **(evidence or {})}, reason=reason)
            await self._tasks.transition(session, task, to_state, reason=reason,
                                         drone_id=owner)
            if delivered_at is not None:
                # One savepoint: task, record and survivor agree, or nothing changed.
                await self.deliveries.confirm_orchestrated(
                    session, task.delivery_task_id, detail, delivered_at, evidence or {})
            elif self.deliveries is not None and task.delivery_task_id is not None:
                await self.deliveries.close_orchestrated(
                    session, task.delivery_task_id, reason,
                    failed=to_state is TaskState.FAILED)
            await record_decision(
                self._events, session, mission.id,
                Decision(kind=kinds[to_state], outcome=Outcome.APPLIED, reason=reason,
                         drone_id=owner, task_id=task.id, survivor_id=task.survivor_id,
                         evidence={"code": f"DELIVERY_{outcome}", **(evidence or {})}),
                provenance=self._provenance)

        if await self._run_step(session, mission.id, f"ending {label}", end, summary,
                                task_id=task_id):
            if to_state is TaskState.FAILED:
                summary.failed += 1
            elif to_state is TaskState.CANCELLED:
                summary.cancelled += 1

    async def _sync_delivery_records(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """A delivery record stays active only while its task holds the aircraft.

        * task back in the queue (released, re-queued): the record is
          cancelled and unlinked, so the next owner gets a fresh one;
        * task CANCELLED or FAILED: the record is cancelled and the link kept
          as history;
        * task COMPLETED: never here -- the delivery itself closes it (F4).
        The survivor goes back to the queue whenever a record is cancelled."""
        if self.deliveries is None:
            return
        rows = (await session.execute(
            select(MissionTask.id)
            .join(DeliveryTask, DeliveryTask.id == MissionTask.delivery_task_id)
            .where(MissionTask.mission_id == mission.id,
                   MissionTask.task_type == TaskType.DELIVER_SURVIVOR_KIT,
                   MissionTask.state.notin_(list(TASK_COMMITTED_STATES)),
                   MissionTask.state != TaskState.COMPLETED,
                   DeliveryTask.state.in_(list(DELIVERY_ACTIVE_STATES))))).scalars().all()
        for task_id in rows:
            task = await self._reload_task(session, task_id)
            record_id = task.delivery_task_id
            if record_id is None:
                continue
            label = _delivery_label(task, None)

            async def close(t: MissionTask = task, rid: uuid.UUID = record_id,
                            label: str = label) -> None:
                closed = await self.deliveries.close_orchestrated(
                    session, rid, f"{label}: task {t.state}",
                    failed=t.state is TaskState.FAILED)
                if t.state in TASK_TERMINAL_STATES:
                    return  # the link stays as history
                t.delivery_task_id = None
                info = dict((t.evidence or {}).get("delivery") or {})
                await self._tasks.annotate(
                    session, t, "delivery",
                    {**info, "state": "CLOSED", "record_state":
                     str(closed.state) if closed is not None else None,
                     "closed_at": self._clock().isoformat()},
                    reason=f"{label}: delivery record closed ({t.state})")

            await self._run_step(session, mission.id, f"closing {label} record", close,
                                 summary, task_id=task_id, recover=False)

    async def _follow_relooks(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """End each open re-look on evidence, or when its time is up.

        * the survivor no longer needs one (confirmed, merged, rejected, lost):
          COMPLETED if it was being flown and the survivor is confirmed,
          otherwise CANCELLED;
        * a new counted sighting since the task was created: COMPLETED when
          flown, otherwise CANCELLED (the sighting came from elsewhere);
        * dispatch refused (BLOCKED), timed out, or flown with no new sighting
          after the grace period: FAILED. The next attempt, or LOST, follows."""
        if self._survivors is None:
            return
        for task in [t for t in await self._open_tasks(session, mission.id)
                     if t.task_type is TaskType.VERIFY_DETECTION]:
            await self._follow_relook(session, mission, task.id, summary)

    async def _follow_relook(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        task = await self._reload_task(session, task_id)
        if task.state in TASK_TERMINAL_STATES:
            return
        info = dict((task.evidence or {}).get("relook") or {})
        survivor = await self._reload_survivor(session, task.survivor_id)
        if survivor is None or survivor.state is not SurvivorState.VALIDATING:
            state = survivor.state if survivor is not None else None
            confirmed = state in CONFIRMED_STATES
            await self._end_relook(
                session, mission, task_id,
                TaskState.COMPLETED if confirmed else TaskState.CANCELLED,
                "SURVIVOR_CONFIRMED" if confirmed else "SURVIVOR_CLOSED",
                f"survivor is {state}; no re-look needed", summary)
            return
        if task.state is TaskState.FAILED:
            return  # retried, or the survivor recorded LOST (_relook_work)
        sightings = await self._survivors.sighting_evidence(session, survivor)
        fresh = new_sightings(info.get("sightings_before") or [],
                              [(s.drone, s.track) for s in sightings])
        if fresh:
            await self._end_relook(
                session, mission, task_id, TaskState.COMPLETED, "NEW_SIGHTING",
                f"{len(fresh)} new counted sighting(s); the detection rules decide the survivor",
                summary, evidence={"new_sightings": [list(k) for k in fresh]})
            return
        now = self._clock()
        if self._relook.timed_out(_parse_time(info.get("created_at")), now):
            await self._end_relook(
                session, mission, task_id, TaskState.FAILED, "TIMED_OUT",
                f"not resolved within {self._relook.timeout_s:.0f}s", summary)
            return
        if task.state is TaskState.BLOCKED:
            await self._end_relook(
                session, mission, task_id, TaskState.FAILED, "NOT_FLOWN",
                f"not flown: {task.blocked_reason or 'blocked'}", summary)
            return
        if task.state is not TaskState.IN_PROGRESS:
            return
        flown_at = _parse_time(info.get("flown_at"))
        if flown_at is None:
            if self._relook_flown(task):
                async def flown(t: MissionTask = task) -> None:
                    await self._tasks.annotate(
                        session, t, "relook", {**info, "flown_at": now.isoformat()},
                        reason="re-look pattern flown; waiting for the companion's report")

                await self._run_step(session, mission.id, f"{_relook_label(task)} flown",
                                     flown, summary, task_id=task_id)
            return
        if self._relook.grace_over(flown_at, now):
            await self._end_relook(
                session, mission, task_id, TaskState.FAILED, "FLOWN_NO_NEW_SIGHTING",
                f"pattern flown; no new counted sighting within {self._relook.grace_s:.0f}s",
                summary)

    def _relook_flown(self, task: MissionTask) -> bool:
        """Telemetry received after the acknowledgement shows the aircraft past
        the end of this task's segment of the verified plan (any mode: it may
        loiter or return once the plan ends)."""
        d = (task.evidence or {}).get("dispatch") or {}
        segment = _segment_for(d, task.id)
        acknowledged = _parse_time(d.get("acknowledged_at"))
        if d.get("state") != DispatchState.VERIFIED or segment is None or acknowledged is None:
            return False
        try:
            state = self._fleet.state(d.get("drone_id") or "")
        except Exception:
            return False
        sample = state.mission_progress
        progress = sample.value
        return bool(progress is not None and sample.wall_at is not None
                    and sample.wall_at > acknowledged and state.is_connected
                    and progress.total == d.get("plan_total")
                    and progress.current >= int(segment["end"]))

    async def _end_relook(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        to_state: TaskState, outcome: str, detail: str, summary: OrchestrationSummary,
        *, evidence: dict[str, Any] | None = None,
    ) -> None:
        task = await self._reload_task(session, task_id)
        info = dict((task.evidence or {}).get("relook") or {})
        label = _relook_label(task)
        if to_state is TaskState.COMPLETED and task.state is not TaskState.IN_PROGRESS:
            to_state = TaskState.CANCELLED  # never flown: nothing was completed
        owner = (self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
                 if task.assigned_drone_uuid else None)
        kinds = {TaskState.COMPLETED: DecisionKind.TASK_COMPLETED,
                 TaskState.FAILED: DecisionKind.TASK_FAILED,
                 TaskState.CANCELLED: DecisionKind.TASK_CANCELLED}

        async def end() -> None:
            await self._tasks.annotate(
                session, task, "relook",
                {**info, "outcome": outcome, "ended_at": self._clock().isoformat(),
                 **(evidence or {})}, reason=f"{label}: {outcome}")
            reason = f"{label}: {detail}"[:250]
            if to_state is TaskState.FAILED and task.state not in (
                    TaskState.ASSIGNED, TaskState.IN_PROGRESS, TaskState.BLOCKED):
                await self._tasks.transition(session, task, TaskState.BLOCKED, reason=reason,
                                             drone_id=owner)
            await self._tasks.transition(session, task, to_state, reason=reason,
                                         drone_id=owner)
            await record_decision(
                self._events, session, mission.id,
                Decision(kind=kinds[to_state], outcome=Outcome.APPLIED, reason=reason,
                         drone_id=owner, task_id=task.id, survivor_id=task.survivor_id,
                         evidence={"code": f"RELOOK_{outcome}",
                                   "policy_version": RELOOK_POLICY_VERSION,
                                   **(evidence or {})}),
                provenance=self._provenance)

        if await self._run_step(session, mission.id, f"ending {label}", end, summary,
                                task_id=task_id):
            summary.relooks.append(f"{label}: {outcome}")
            if to_state is TaskState.FAILED:
                summary.failed += 1
            elif to_state is TaskState.CANCELLED:
                summary.cancelled += 1

    async def _promote_relook(
        self, session: AsyncSession, mission: Mission, task: MissionTask, drone_id: str,
        summary: OrchestrationSummary,
    ) -> bool:
        """Queued re-look becomes active once its owner holds nothing else: when
        not yet sent, to be dispatched; when part of a verified plan, only once
        telemetry shows the aircraft inside its segment."""
        dispatch = (task.evidence or {}).get("dispatch") or {}
        flying = False
        if dispatch.get("state") == DispatchState.VERIFIED:
            segment = _segment_for(dispatch, task.id)
            progress = self._plan_progress(drone_id, dispatch)
            if segment is None or progress is None or progress.current < int(segment["start"]):
                return False
            flying = True
        elif dispatch.get("state") not in (None, DispatchState.REQUIRED):
            return False
        label = _relook_label(task)

        async def promote(t: MissionTask = task) -> None:
            await self._tasks.transition(
                session, t, TaskState.ASSIGNED, drone_uuid=t.assigned_drone_uuid,
                drone_id=drone_id,
                reason=("aircraft reached the re-look in its verified plan" if flying else
                        "no other task held; queued re-look promoted, to be dispatched"))
            if flying:
                await self._tasks.transition(
                    session, t, TaskState.IN_PROGRESS, drone_id=drone_id,
                    reason="telemetry shows the aircraft flying the re-look pattern")
                await self._decide(session, mission.id, DecisionKind.TASK_STARTED,
                                   Outcome.APPLIED, f"{label}: re-look started",
                                   drone_id=drone_id, task_id=t.id)

        if await self._run_step(session, mission.id, f"promoting {label}", promote, summary,
                                task_id=task.id):
            summary.promoted.append(label)
            return True
        return False

    async def _fence_refusal(
        self, mission_id: uuid.UUID, points: Any, altitude_m: float,
    ) -> str | None:
        """A re-look plan only with evidence that every point is inside the
        mission fence at the planned altitude. No fence, or UNKNOWN, refuses."""
        if self._geofence is None:
            return "no geofence service: re-look pattern containment cannot be shown"
        for lat, lon in points:
            try:
                status = str(self._geofence.evaluate(mission_id, lat, lon, altitude_m).status)
            except Exception as exc:
                return f"geofence check failed: {exc}"
            if status not in ("INSIDE", "NEAR_BOUNDARY"):
                return f"re-look pattern point ({lat:.6f}, {lon:.6f}) is {status} the fence"
        return None

    async def _verify_tasks(
        self, session: AsyncSession, mission_id: uuid.UUID,
    ) -> list[MissionTask]:
        return list((await session.execute(
            select(MissionTask).where(MissionTask.mission_id == mission_id,
                                      MissionTask.task_type == TaskType.VERIFY_DETECTION)
            .order_by(MissionTask.created_at, MissionTask.id)
            .execution_options(populate_existing=True))).scalars().all())

    async def _reload_survivor(
        self, session: AsyncSession, survivor_id: uuid.UUID | None,
    ) -> Survivor | None:
        if survivor_id is None:
            return None
        return (await session.execute(
            select(Survivor).where(Survivor.id == survivor_id)
            .execution_options(populate_existing=True))).scalars().first()

    # ------------------------------------------------------------ allocation
    async def _allocate_all(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Give every waiting search task to an eligible mission aircraft (D2)."""
        sectors = await self._sectors(session, mission.id)
        waiting = [t for t in await self._open_tasks(session, mission.id)
                   if t.task_type is TaskType.SEARCH_SECTOR and t.state in UNHELD_STATES]
        # Most urgent first; ties in sector-code order (explainable), then id.
        waiting.sort(key=lambda t: (-t.priority, sectors[t.sector_id].sector_code
                                    if t.sector_id in sectors else "", str(t.id)))
        for task_id in [t.id for t in waiting]:
            await self._allocate(session, mission, task_id, summary)

    async def _allocate(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        task = await self._reload_task(session, task_id)
        sector = await self._reload_sector(session, task.sector_id)
        if task.state not in UNHELD_STATES or sector is None:
            return
        code = sector.sector_code
        if sector.state is SectorState.BLOCKED:
            await self._follow(session, mission, task.id, sector.id, summary)
            return
        if sector.state is not SectorState.UNASSIGNED and not (
                sector.state is SectorState.ASSIGNED and task.state is not TaskState.REASSIGNED):
            return  # held by evidence; _follow decides
        if not await self._airspace_clear(session, mission, task, sector, summary):
            return  # recovered work waits until the lost aircraft is shown clear

        in_flight = mission.state in IN_FLIGHT_MISSION_STATES
        recommendation = await self._assignment.preview(
            session, mission.id, task.id, incumbent=sector.assigned_drone_uuid,
            allow_follow_on=in_flight)
        assessment = assess_allocation(recommendation.candidates,
                                       recommendation.selected_aircraft_id)

        if assessment.verdict is AllocationVerdict.WAIT:
            if task.state is not TaskState.PENDING or sector.assigned_drone_uuid is not None:
                async def queue() -> None:
                    if task.state is TaskState.REASSIGNED:
                        await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                                     reason="looking for a new owner",
                                                     sector_code=code)
                    if task.state is TaskState.ELIGIBILITY_CHECK:
                        await self._tasks.transition(
                            session, task, TaskState.PENDING, sector_code=code,
                            reason=f"queued: {assessment.reason}")
                    if sector.assigned_drone_uuid is not None:
                        await self._search.release(
                            session, sector, "planned aircraft cannot take it now; queued")

                if not await self._run_step(session, mission.id, f"queueing {code}", queue,
                                            summary, sector_code=code, task_id=task.id,
                                            recover=False):
                    return
                summary.queued.append(code)
                task = await self._reload_task(session, task.id)
            else:
                summary.waiting.append(code)  # still queued
            await self._announce_wait(session, mission, task, code, recommendation,
                                      assessment)
            return

        async def to_check() -> None:
            if task.state is TaskState.PENDING or task.state is TaskState.REASSIGNED:
                await self._tasks.transition(
                    session, task, TaskState.ELIGIBILITY_CHECK, sector_code=code,
                    reason="checking mission aircraft eligibility")

        if assessment.verdict is not AllocationVerdict.ASSIGNABLE:
            prefix = (ALLOCATION_PREFIX
                      if assessment.verdict is AllocationVerdict.NO_CAPABLE_AIRCRAFT
                      else UNWORKABLE_PREFIX)

            async def block() -> None:
                await to_check()
                await self._assignment.commit(session, mission.id, recommendation)
                for result in recommendation.candidates:
                    await self._decide(
                        session, mission.id, DecisionKind.AIRCRAFT_REJECTED, Outcome.REJECTED,
                        "not eligible: " + ", ".join(result.blockers),
                        drone_id=result.aircraft_id, sector_code=code, task_id=task.id,
                        evidence={"blockers": list(result.blockers),
                                  "policy_version": result.policy_version})
                reason = f"{prefix}: {assessment.reason}"
                await self._tasks.transition(session, task, TaskState.BLOCKED,
                                             reason=reason, sector_code=code)
                if sector.assigned_drone_uuid is not None:
                    await self._search.release(session, sector, prefix)
                await self._search.block(session, sector, SECTOR_BLOCK_PREFIX + reason)

            if await self._run_step(session, mission.id, f"blocking {code}", block, summary,
                                    sector_code=code, task_id=task.id, recover=False):
                summary.blocked.append(code)
            return

        committed: dict[str, Any] = {}

        async def assign() -> None:
            await to_check()
            outcome = await self._assignment.commit(session, mission.id, recommendation)
            committed["outcome"] = outcome
            if not outcome.committed:
                # Stale/changed evidence or a race: back to the queue, re-judged
                # on the next pass from fresh evidence.
                await self._tasks.transition(session, task, TaskState.PENDING,
                                             sector_code=code,
                                             reason=f"assignment deferred: {outcome.code}")
                if sector.assigned_drone_uuid is not None:
                    await self._search.release(session, sector, "assignment deferred")
                return
            drone_id = recommendation.selected_aircraft_id
            new_owner = recommendation.selected_drone_uuid
            if in_flight:
                # Committed while the mission flies: nothing uploads it but
                # the gated D4 dispatch, which needs this marker.
                await self._tasks.annotate(
                    session, task, "dispatch",
                    {"state": str(DispatchState.REQUIRED), "drone_id": drone_id,
                     "at": self._clock().isoformat(), "follow_on": outcome.code == "QUEUED"},
                    reason=f"committed in flight to {drone_id}; plan must be dispatched")
            if sector.assigned_drone_uuid == new_owner and sector.state is SectorState.ASSIGNED:
                return  # the plan's owner was kept
            # ``assign`` closes the previous owner's history row in the same flush.
            await self._search.assign(session, sector, drone_id, capability_verified_by="D2")
            await self._decide(session, mission.id, DecisionKind.SECTOR_ASSIGNED,
                               Outcome.APPLIED,
                               f"sector {code} given to {drone_id}: "
                               + recommendation.explanation,
                               drone_id=drone_id, sector_code=code, task_id=task.id,
                               evidence={"policy_version": POLICY_VERSION})

        if not await self._run_step(session, mission.id, f"assigning {code}", assign, summary,
                                    sector_code=code, task_id=task.id, recover=False):
            return
        outcome = committed.get("outcome")
        if outcome is not None and outcome.committed and outcome.code == "QUEUED":
            summary.follow_on.append((code, recommendation.selected_aircraft_id or ""))
        elif outcome is not None and outcome.committed:
            summary.assigned.append((code, recommendation.selected_aircraft_id or ""))
        elif outcome is not None:
            summary.queued.append(code)

    async def _announce_wait(
        self, session: AsyncSession, mission: Mission, task: MissionTask, code: str,
        recommendation: Any, assessment: AllocationAssessment,
    ) -> None:
        """One explanation per entry into the wait (survives restarts), with the
        per-aircraft reasons; later passes over the same wait write nothing."""
        wrote = await self._decide_once(
            session, mission.id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
            f"queued until a capable mission aircraft is free: {assessment.reason}",
            code=WAIT_CODE, task_id=task.id, since=task.state_changed_at, sector_code=code,
            evidence={"capable": list(assessment.capable),
                      "not_capable": list(assessment.incapable)})
        if not wrote:
            return
        for result in recommendation.candidates:
            await self._decide(
                session, mission.id, DecisionKind.AIRCRAFT_REJECTED, Outcome.REJECTED,
                "not eligible now: " + ", ".join(result.blockers),
                drone_id=result.aircraft_id, sector_code=code, task_id=task.id,
                evidence={"blockers": list(result.blockers),
                          "capable": result.aircraft_id in assessment.capable,
                          "policy_version": result.policy_version})

    async def _release_unheld(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Start uploads every ASSIGNED sector, so none may stay ASSIGNED unless a
        task holds it (e.g. after a rolled-back step left the planner's owner)."""
        for task in await self._open_tasks(session, mission.id):
            if task.task_type is not TaskType.SEARCH_SECTOR or task.state in TASK_COMMITTED_STATES:
                continue
            sector = await self._reload_sector(session, task.sector_id)
            if sector is None or sector.state is not SectorState.ASSIGNED:
                continue

            async def release(target: SearchSector = sector) -> None:
                await self._search.release(session, target, "no task holds this sector")

            await self._run_step(session, mission.id, f"releasing {sector.sector_code}",
                                 release, summary, sector_code=sector.sector_code,
                                 task_id=task.id)

    # ------------------------------------------------------------- following
    async def _follow(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        sector_id: uuid.UUID, summary: OrchestrationSummary,
    ) -> None:
        task = await self._reload_task(session, task_id)
        sector = await self._reload_sector(session, sector_id)
        if sector is None:
            return
        step = follow_sector(task.state, task.assigned_drone_uuid, sector.state,
                             sector.assigned_drone_uuid)
        code = sector.sector_code
        if step.kind is FollowKind.NONE:
            return
        if step.kind is FollowKind.INCONSISTENT:
            await self._recovery_once(session, mission.id, task_id, "TASK_SECTOR_INCONSISTENT",
                                      f"task {task.state} disagrees with sector {code} "
                                      f"{sector.state}: {step.reason}", summary,
                                      sector_code=code)
            return

        kinds = {TaskState.IN_PROGRESS: DecisionKind.TASK_STARTED,
                 TaskState.COMPLETED: DecisionKind.TASK_COMPLETED,
                 TaskState.CANCELLED: DecisionKind.TASK_CANCELLED}
        owner_id = (self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
                    if task.assigned_drone_uuid else None)

        async def advance() -> None:
            for to_state in step.path:  # an illegal step raises and rolls back
                await self._tasks.transition(session, task, to_state, reason=step.reason,
                                             sector_code=code, drone_id=owner_id)
                if to_state in kinds:
                    await self._decide(session, mission.id, kinds[to_state], Outcome.APPLIED,
                                       f"{code}: {step.reason}", drone_id=owner_id,
                                       sector_code=code, task_id=task_id)

        if step.path and not await self._run_step(
                session, mission.id, f"following sector {code}", advance, summary,
                sector_code=code, task_id=task_id):
            return
        if step.path:
            summary.followed += 1

    # ------------------------------------------------------- retry / cancel
    async def _retry(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        sector_id: uuid.UUID | None, summary: OrchestrationSummary,
    ) -> None:
        """Retry only blocks the orchestrator made, after a cooldown, bounded."""
        task = await self._reload_task(session, task_id)
        sector = await self._reload_sector(session, sector_id)
        if task.state is not TaskState.BLOCKED or not (task.blocked_reason or "").startswith(
                RETRYABLE_PREFIXES):
            return
        changed = task.state_changed_at or datetime.min.replace(tzinfo=UTC)
        if self._clock() - changed < self._retry_cooldown:
            return
        code = sector.sector_code if sector is not None else None

        if task.attempt >= self._tasks.max_retries:
            async def fail() -> None:
                await self._tasks.transition(
                    session, task, TaskState.FAILED, sector_code=code,
                    reason=f"retry limit reached ({task.attempt}); {task.blocked_reason}")
                await self._decide(session, mission.id, DecisionKind.MISSION_RECOVERY_REQUIRED,
                                   Outcome.BLOCKED,
                                   f"task for {code or task.task_type} failed after "
                                   f"{task.attempt} retries; Abort or Recall is required",
                                   sector_code=code, task_id=task.id,
                                   evidence={"code": "TASK_RETRY_EXHAUSTED"})

            if await self._run_step(session, mission.id, "failing exhausted task", fail,
                                    summary, sector_code=code):
                summary.failed += 1
                summary.recovery.append(code or str(task.id))
            return

        async def retry() -> None:
            await self._tasks.transition(session, task, TaskState.PENDING, sector_code=code,
                                         reason="retrying after cooldown")
            if sector is not None and sector.state is SectorState.BLOCKED:
                await self._search.release(session, sector, "orchestrator retry")

        if await self._run_step(session, mission.id, "retrying task", retry, summary,
                                sector_code=code):
            summary.retried += 1

    async def _cancel(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        sector_id: uuid.UUID | None, summary: OrchestrationSummary,
    ) -> None:
        task = await self._reload_task(session, task_id)
        sector = await self._reload_sector(session, sector_id)
        code = sector.sector_code if sector is not None else None

        async def cancel() -> None:
            await self._tasks.transition(session, task, TaskState.CANCELLED, sector_code=code,
                                         reason=f"mission {mission.state}")
            if sector is not None and sector.state in (
                    SectorState.ASSIGNED, SectorState.IN_PROGRESS, SectorState.BLOCKED):
                await self._search.mark_aborted(session, sector, f"mission {mission.state}")
            await self._decide(session, mission.id, DecisionKind.TASK_CANCELLED,
                               Outcome.APPLIED, f"mission {mission.state}; open work cancelled",
                               sector_code=code, task_id=task.id)

        if await self._run_step(session, mission.id, "cancelling task", cancel, summary,
                                sector_code=code):
            summary.cancelled += 1

    # ------------------------------------------------- ownership (D-2, D-4)
    async def record_handover(
        self, session: AsyncSession, mission_id: uuid.UUID, sector_id: uuid.UUID,
        drone_id: str, reason: str, *, uploaded_item_count: int | None = None,
    ) -> OwnershipOutcome:
        """Record a verified reassignment handover through D2.

        Called by the reassignment store after telemetry showed the replacement
        flying the takeover plan. In one savepoint: the task leaves the failed
        aircraft (REASSIGNED), D2 judges the replacement (fresh evidence, row
        locks, one task per aircraft), the task is assigned to it, the sector's
        ownership history row is closed and a new one opened, and the task
        follows the sector's coverage. Any refusal rolls all of it back and is
        returned (not raised); nothing is ever adopted without D2.
        """
        async with self._lock(mission_id):
            return await self._transfer(session, mission_id, sector_id, drone_id, reason,
                                        uploaded_item_count=uploaded_item_count)

    async def _transfer(
        self, session: AsyncSession, mission_id: uuid.UUID, sector_id: uuid.UUID,
        drone_id: str, reason: str, *, uploaded_item_count: int | None,
    ) -> OwnershipOutcome:
        sector = await self._reload_sector(session, sector_id)
        if sector is None or sector.mission_id != mission_id:
            return OwnershipOutcome(False, "SECTOR_NOT_FOUND",
                                    "the sector is not part of this mission", drone_id)
        code = sector.sector_code
        task = await self._open_task_for_sector(session, sector.id)
        task_id = task.id if task is not None else None

        async def body() -> None:
            if task is None:
                verdict = await self._assignment.evaluate_for_sector(
                    session, mission_id, sector.id, drone_id)
                if not verdict.eligible:
                    raise _Refused("AIRCRAFT_NOT_ELIGIBLE",
                                   f"{drone_id} is not eligible: {', '.join(verdict.blockers)}",
                                   verdict.blockers)
                await self._search.transfer_ownership(
                    session, sector, drone_id, reason, uploaded_item_count=uploaded_item_count)
                return
            if task.state in TASK_COMMITTED_STATES:
                await self._tasks.transition(session, task, TaskState.REASSIGNED,
                                             reason=f"handover requested: {reason}",
                                             sector_code=code)
            if task.state in (TaskState.REASSIGNED, TaskState.PENDING):
                await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                             reason=f"checking {drone_id} for the handover",
                                             sector_code=code)
            if task.state is not TaskState.ELIGIBILITY_CHECK:
                raise _Refused("TASK_NOT_TRANSFERABLE",
                               f"the sector's task is {task.state}; it cannot change owner")
            recommendation = await self._assignment.recommend_for(
                session, mission_id, task.id, drone_id)
            if recommendation.selected_drone_uuid is None:
                blockers = tuple(b for c in recommendation.candidates for b in c.blockers)
                raise _Refused("AIRCRAFT_NOT_ELIGIBLE",
                               f"{drone_id} is not eligible: {', '.join(blockers)}", blockers)
            outcome = await self._assignment.commit(session, mission_id, recommendation)
            if not outcome.committed:
                raise _Refused(outcome.code, outcome.message)
            await self._search.transfer_ownership(
                session, sector, drone_id, reason, uploaded_item_count=uploaded_item_count)
            if sector.state in (SectorState.IN_PROGRESS, SectorState.COMPLETED):
                await self._tasks.transition(session, task, TaskState.IN_PROGRESS,
                                             reason="replacement flying the sector",
                                             drone_id=drone_id, sector_code=code)
            if sector.state is SectorState.COMPLETED:
                await self._tasks.transition(session, task, TaskState.COMPLETED,
                                             reason="sector coverage completed",
                                             drone_id=drone_id, sector_code=code)
            await self._decide(session, mission_id, DecisionKind.SECTOR_REASSIGNED,
                               Outcome.APPLIED,
                               f"{code} ownership moved to {drone_id} through D2: {reason}; "
                               "history kept", drone_id=drone_id, sector_code=code,
                               task_id=task.id, evidence={"policy_version": POLICY_VERSION})

        try:
            async with session.begin_nested():
                await body()
                await session.flush()
        except _Refused as refused:
            return OwnershipOutcome(False, refused.code, refused.message, drone_id, code,
                                    task_id, refused.blockers)
        except GCSError as exc:  # e.g. an illegal transition: nothing moved
            return OwnershipOutcome(False, exc.code, exc.message, drone_id, code, task_id)
        return OwnershipOutcome(True, "OWNERSHIP_MOVED",
                                f"{code} ownership moved to {drone_id}", drone_id, code, task_id)

    async def record_ownership_refusal(
        self, session: AsyncSession, mission_id: uuid.UUID, outcome: OwnershipOutcome,
        *, source: str, recovery: bool,
    ) -> None:
        """Persist why ownership did not move. ``recovery``: the work is in an
        unsafe in-between state (e.g. a replacement already flying) and needs
        Abort/Recall -- recorded once per task and cause."""
        await self._decide(session, mission_id, DecisionKind.AIRCRAFT_REJECTED,
                           Outcome.REJECTED, f"{source}: {outcome.message}",
                           drone_id=outcome.drone_id, sector_code=outcome.sector_code,
                           task_id=outcome.task_id,
                           evidence={"code": outcome.code, "blockers": list(outcome.blockers),
                                     "source": source})
        if recovery and outcome.task_id is not None:
            await self._recovery_once(
                session, mission_id, outcome.task_id, f"HANDOVER_REFUSED_{outcome.code}",
                f"{source} refused ({outcome.message}); ownership NOT moved", None,
                sector_code=outcome.sector_code, drone_id=outcome.drone_id)

    async def precheck_handover(
        self, mission_id: uuid.UUID, sector_ids: list[uuid.UUID], drone_id: str,
    ) -> OwnershipOutcome:
        """Read-only D2 check, before any upload, that ``drone_id`` could take
        these sectors' work. Fails closed when the database is unavailable."""
        async with self._session_factory() as session:
            if session is None:
                return OwnershipOutcome(False, "PERSISTENCE_UNAVAILABLE",
                                        "database unavailable; handover not checked", drone_id)
            try:
                if len(sector_ids) > 1:
                    return OwnershipOutcome(
                        False, "MULTI_SECTOR_HANDOVER_UNSUPPORTED",
                        "an aircraft holds one task at a time; a multi-sector takeover is "
                        "Stage D4 work", drone_id)
                for sector_id in sector_ids:
                    sector = await self._reload_sector(session, sector_id)
                    if sector is None or sector.mission_id != mission_id:
                        return OwnershipOutcome(False, "SECTOR_NOT_FOUND",
                                                "the sector is not part of this mission",
                                                drone_id)
                    task = await self._open_task_for_sector(session, sector.id, lock=False)
                    if task is None:
                        verdict = await self._assignment.evaluate_for_sector(
                            session, mission_id, sector.id, drone_id)
                        blockers = verdict.blockers
                    else:
                        rec = await self._assignment.recommend_for(session, mission_id,
                                                                   task.id, drone_id)
                        blockers = tuple(b for c in rec.candidates for b in c.blockers)
                    if blockers:
                        return OwnershipOutcome(
                            False, "AIRCRAFT_NOT_ELIGIBLE",
                            f"{drone_id} is not eligible: {', '.join(blockers)}", drone_id,
                            sector.sector_code, task.id if task else None, tuple(blockers))
            finally:
                await session.rollback()
        return OwnershipOutcome(True, "ELIGIBLE", f"{drone_id} is eligible", drone_id)

    async def assign_sector_by_request(
        self, session: AsyncSession, mission: Mission, sector: SearchSector, drone_id: str,
        principal: Any = None,
    ) -> OwnershipOutcome:
        """An operator's sector request, judged by D2 exactly like the allocator.

        * Planning (DRAFT/READY, no task): D2 evaluates the requested aircraft;
          the sector's previous owner row is closed in the same flush.
        * A waiting task (PENDING/REASSIGNED): D2 selects only the requested
          aircraft; it is refused if ineligible.
        * Work already held or flying is never moved by a request (Stage D4).
        Refusals are returned; the route persists them, then reports 409.
        """
        drone_id = drone_id.upper()
        code = sector.sector_code
        if sector.mission_id != mission.id:
            return OwnershipOutcome(False, "SECTOR_NOT_IN_MISSION",
                                    "the sector belongs to another mission", drone_id, code)
        if await self._execution_active(session, mission.id):
            return OwnershipOutcome(False, "EXECUTION_IN_PROGRESS",
                                    "a mission start is in progress", drone_id, code)
        if mission.state in MISSION_TERMINAL_STATES:
            return OwnershipOutcome(False, "MISSION_CLOSED", f"the mission is {mission.state}",
                                    drone_id, code)
        async with self._lock(mission.id):
            task = await self._open_task_for_sector(session, sector.id)
            if task is None:
                if mission.state not in (MissionState.DRAFT, MissionState.READY):
                    return OwnershipOutcome(
                        False, "ORCHESTRATION_REQUIRED",
                        f"the mission is {mission.state}; sectors are allocated by the "
                        "orchestrator", drone_id, code)
                if (sector.state is SectorState.ASSIGNED
                        and sector.assigned_drone_uuid is not None
                        and sector.assigned_drone_uuid == self._fleet.drone_uuid(drone_id)):
                    return OwnershipOutcome(True, "UNCHANGED",
                                            f"{code} is already planned for {drone_id}",
                                            drone_id, code)
                verdict = await self._assignment.evaluate_for_sector(
                    session, mission.id, sector.id, drone_id)
                if not verdict.eligible:
                    return OwnershipOutcome(
                        False, "AIRCRAFT_NOT_ELIGIBLE",
                        f"{drone_id} is not eligible: {', '.join(verdict.blockers)}",
                        drone_id, code, None, verdict.blockers)

                async def plan() -> None:
                    await self._search.assign(session, sector, drone_id, principal,
                                              capability_verified_by="D2")

                failure = await self._savepoint(session, plan)
                if failure is not None:
                    return OwnershipOutcome(False, getattr(failure, "code", "REFUSED"),
                                            getattr(failure, "message", str(failure)),
                                            drone_id, code)
                await self._decide(session, mission.id, DecisionKind.SECTOR_ASSIGNED,
                                   Outcome.APPLIED,
                                   f"sector {code} planned for {drone_id} on request; "
                                   "eligibility verified by D2", drone_id=drone_id,
                                   sector_code=code,
                                   evidence={"source": "operator_request",
                                             "policy_version": verdict.policy_version})
                return OwnershipOutcome(True, "ASSIGNED", f"{code} planned for {drone_id}",
                                        drone_id, code)

            if task.state not in (TaskState.PENDING, TaskState.REASSIGNED):
                return OwnershipOutcome(
                    False, "TASK_NOT_REQUESTABLE",
                    f"the sector's task is {task.state}; held or flying work changes owner "
                    "only through a verified handover", drone_id, code, task.id)
            task_id = task.id
            # Same airspace hold as automatic allocation (D-6): released work
            # is not given to anyone until the aircraft it left is shown clear.
            if not await self._airspace_clear(session, mission, task, sector,
                                              OrchestrationSummary(mission.id)):
                lost = ((sector.attributes or {}).get("recovery") or {}).get("drone_id")
                return OwnershipOutcome(
                    False, "AIRSPACE_NOT_CLEAR",
                    f"{code} was released by {lost}; it is not reassigned until {lost} is "
                    "shown clear of the area", drone_id, code, task_id)

            async def take() -> None:
                await self._tasks.transition(session, task, TaskState.ELIGIBILITY_CHECK,
                                             reason=f"operator requested {drone_id}",
                                             sector_code=code)
                recommendation = await self._assignment.recommend_for(
                    session, mission.id, task.id, drone_id)
                if recommendation.selected_drone_uuid is None:
                    blockers = tuple(b for c in recommendation.candidates for b in c.blockers)
                    raise _Refused("AIRCRAFT_NOT_ELIGIBLE",
                                   f"{drone_id} is not eligible: {', '.join(blockers)}",
                                   blockers)
                outcome = await self._assignment.commit(session, mission.id, recommendation)
                if not outcome.committed:
                    raise _Refused(outcome.code, outcome.message)
                await self._search.assign(session, sector, drone_id, principal,
                                          capability_verified_by="D2")
                if mission.state in IN_FLIGHT_MISSION_STATES:
                    await self._tasks.annotate(
                        session, task, "dispatch",
                        {"state": str(DispatchState.REQUIRED), "drone_id": drone_id,
                         "at": self._clock().isoformat(), "follow_on": False},
                        reason=f"committed in flight to {drone_id}; plan must be dispatched")
                await self._decide(session, mission.id, DecisionKind.SECTOR_ASSIGNED,
                                   Outcome.APPLIED,
                                   f"sector {code} given to {drone_id} on request through D2",
                                   drone_id=drone_id, sector_code=code, task_id=task_id,
                                   evidence={"source": "operator_request",
                                             "policy_version": POLICY_VERSION})

            try:
                async with session.begin_nested():
                    await take()
                    await session.flush()
            except _Refused as refused:
                return OwnershipOutcome(False, refused.code, refused.message, drone_id, code,
                                        task_id, refused.blockers)
            except GCSError as exc:
                return OwnershipOutcome(False, exc.code, exc.message, drone_id, code, task_id)
            return OwnershipOutcome(True, "ASSIGNED", f"{code} given to {drone_id}", drone_id,
                                    code, task_id)

    async def release_sector_by_request(
        self, session: AsyncSession, mission: Mission, sector: SearchSector, reason: str,
    ) -> OwnershipOutcome:
        """Release only planned, task-free sectors; orchestrated work is never
        released around the task service."""
        code = sector.sector_code
        if sector.mission_id != mission.id:
            return OwnershipOutcome(False, "SECTOR_NOT_IN_MISSION",
                                    "the sector belongs to another mission", None, code)
        if await self._execution_active(session, mission.id):
            return OwnershipOutcome(False, "EXECUTION_IN_PROGRESS",
                                    "a mission start is in progress", None, code)
        task = await self._open_task_for_sector(session, sector.id)
        if task is not None:
            return OwnershipOutcome(False, "ORCHESTRATION_OWNS_SECTOR",
                                    f"the sector has an open task ({task.state}); only the "
                                    "orchestrator changes it", None, code, task.id)
        if mission.state not in (MissionState.DRAFT, MissionState.READY):
            return OwnershipOutcome(False, "ORCHESTRATION_REQUIRED",
                                    f"the mission is {mission.state}", None, code)
        await self._search.release(session, sector, reason)
        return OwnershipOutcome(True, "RELEASED", f"{code} released", None, code)

    # ------------------------------------------------- cleanup (findings 1, 2)
    async def release_after_ground_stop(
        self, session: AsyncSession, mission: Mission, reason: str,
    ) -> OrchestrationSummary:
        """The start stopped on the ground: cancel the open work (with a
        record) so no task keeps holding an aircraft, and free the sectors."""
        async with self._lock(mission.id):
            return await self._cancel_open_work(session, mission,
                                                f"start stopped on the ground: {reason}")

    async def cancel_for_plan_clear(
        self, session: AsyncSession, mission: Mission,
    ) -> OrchestrationSummary:
        """Before a plan is cleared: cancel its open tasks with history, so the
        sector rows can go while the task records (sector_id SET NULL) stay."""
        if mission.state not in (MissionState.DRAFT, MissionState.READY):
            raise ConflictError(f"The mission is {mission.state}; the plan cannot be cleared",
                                code="PLAN_IN_USE")
        async with self._lock(mission.id):
            return await self._cancel_open_work(session, mission, "search plan cleared")

    async def _cancel_open_work(
        self, session: AsyncSession, mission: Mission, reason: str,
    ) -> OrchestrationSummary:
        summary = OrchestrationSummary(mission.id)
        for task in await self._open_tasks(session, mission.id, lock=True):
            task_id = task.id
            sector = await self._reload_sector(session, task.sector_id)
            code = sector.sector_code if sector is not None else None

            async def cancel(t: MissionTask = task, sector: SearchSector | None = sector,
                             code: str | None = code) -> None:
                await self._tasks.transition(session, t, TaskState.CANCELLED, reason=reason,
                                             sector_code=code)
                if sector is not None and (
                        sector.state is SectorState.ASSIGNED
                        or (sector.state is SectorState.BLOCKED
                            and (sector.blocked_reason or "").startswith(SECTOR_BLOCK_PREFIX))):
                    await self._search.release(session, sector, reason)
                await self._decide(session, mission.id, DecisionKind.TASK_CANCELLED,
                                   Outcome.APPLIED, f"{reason}; open work cancelled",
                                   sector_code=code, task_id=t.id)

            if await self._run_step(session, mission.id, "cancelling open work", cancel,
                                    summary, sector_code=code, task_id=task_id):
                summary.cancelled += 1
        await self._sync_fleet_pointers(session, mission.id)
        return summary

    # ------------------------------------------- D4: failure handling
    async def _recover_lost_owners(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Decision 2 (release on confirmation): committed work whose aircraft is
        confirmed out of service leaves it now. Remaining work is computed from
        the last trusted progress; the leg in progress is re-flown."""
        if self._availability is None:
            return
        for task in await self._open_tasks(session, mission.id):
            if task.state not in TASK_COMMITTED_STATES or task.assigned_drone_uuid is None:
                continue
            drone_id = self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
            if drone_id is None:
                continue
            try:
                state = self._availability(drone_id)
            except Exception:  # unknown aircraft: no claim either way
                continue
            if str(state) not in OUT_OF_SERVICE:
                continue
            info = dict((task.evidence or {}).get("delivery") or {})
            if info.get("release_commanded_at"):
                # F3: the kit may already be on the ground. The work is never
                # handed to another aircraft as if nothing had been dropped.
                if (info.get("release") or {}).get("state") == ReleaseState.UNCERTAIN:
                    await self._end_unknown_release(session, mission, task.id, summary)
                continue
            await self._release_work(session, mission, task.id, drone_id,
                                     f"confirmed {state}", alive=False, summary=summary)

    async def _release_work(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID, drone_id: str,
        trigger: str, *, alive: bool, summary: OrchestrationSummary,
        evidence: dict[str, Any] | None = None,
    ) -> bool:
        """Take ``task_id`` off ``drone_id`` in one savepoint: task REASSIGNED
        (task service), sector released with its history row closed, and the
        recovery record (who, why, what remains)."""
        task = await self._reload_task(session, task_id)
        sector = await self._reload_sector(session, task.sector_id)
        code = sector.sector_code if sector is not None else None
        owner = task.assigned_drone_uuid
        if task.state not in TASK_COMMITTED_STATES or owner is None:
            return False
        work = await self._remaining(session, sector, alive=alive) if sector else None
        recovery = {
            "drone_id": drone_id, "drone_uuid": str(owner), "trigger": trigger[:200],
            "released_at": self._clock().isoformat(), "alive": alive,
            "task_state": str(task.state),
            "progress": sector.progress if sector is not None else None,
            "progress_observed_at": sector.progress_observed_at.isoformat()
            if sector is not None and sector.progress_observed_at else None,
            **(work or {}), **(evidence or {}),
        }

        async def body() -> None:
            if (task.evidence or {}).get("dispatch"):
                await self._tasks.annotate(session, task, "dispatch", None,
                                           reason=f"{drone_id} released the work")
            if sector is None:
                # No sector to carry it (a re-look): the airspace hold reads it here.
                await self._tasks.annotate(session, task, "recovery", recovery,
                                           reason=f"{drone_id} released the work")
            if task.task_type is TaskType.DELIVER_SURVIVOR_KIT:
                info = dict((task.evidence or {}).get("delivery") or {})
                await self._tasks.annotate(
                    session, task, "delivery",
                    {**info, "drone_uuid": str(owner), "outcome": "AIRCRAFT_LOST",
                     "ended_at": self._clock().isoformat()},
                    reason=f"{drone_id} released the delivery; its kit was not released")
            await self._tasks.transition(
                session, task, TaskState.REASSIGNED, sector_code=code, drone_id=drone_id,
                reason=f"{drone_id} {trigger}: work released for a new owner; history kept",
                evidence={"recovery": recovery})
            if sector is not None and sector.assigned_drone_uuid == owner and sector.state in (
                    SectorState.ASSIGNED, SectorState.IN_PROGRESS):
                released = list(dict.fromkeys(
                    [*(sector.attributes or {}).get("released_by", []), str(owner)]))
                await self._search.set_attributes(
                    session, sector, {"recovery": recovery, "released_by": released},
                    remove=("plan_segment",),
                    reason=f"{code}: work released from {drone_id} ({trigger})")
                await self._search.release(session, sector, f"lost: {drone_id} {trigger}")
            remain = (f"{work['remaining_waypoints']} of {work['total_waypoints']} waypoints "
                      "remain" if work else "remaining work unknown")
            await self._decide(
                session, mission.id, DecisionKind.AIRCRAFT_UNAVAILABLE, Outcome.APPLIED,
                f"{drone_id} {trigger}: {code or task.task_type} released for reassignment; "
                + remain, drone_id=drone_id, sector_code=code, task_id=task.id,
                evidence={"code": "TASK_RELEASED", "recovery": recovery})

        if not await self._run_step(session, mission.id, f"releasing {code or task_id}", body,
                                    summary, sector_code=code, task_id=task_id):
            return False
        summary.released.append(code or str(task_id))
        return True

    async def _remaining(
        self, session: AsyncSession, sector: SearchSector, *, alive: bool,
    ) -> dict[str, Any] | None:
        rows = await self._waypoints(session, sector.id)
        if not rows:
            return None
        work = remaining_work(SectorWork(
            sector_id=str(sector.id), sector_code=sector.sector_code,
            mission_id=str(sector.mission_id), drone_id="",
            waypoints=[WaypointWork(i, *_latlon(w), w.relative_altitude_m, w.speed_mps,
                                    w.acceptance_radius_m) for i, w in enumerate(rows)],
            progress=sector.progress if sector.progress_observed_at else None,
            progress_observed_at=sector.progress_observed_at, boundary=[],
            completed=sector.state is SectorState.COMPLETED), alive=alive)
        return {"total_waypoints": work.total_waypoints,
                "passed_waypoints": work.confirmed_waypoints,
                "resume_index": work.resume_index,
                "remaining_waypoints": len(work.remaining),
                "uncertain_leg": list(work.uncertain_leg) if work.uncertain_leg else None,
                "progress_trusted": work.progress_trusted, "notes": list(work.notes)}

    async def _airspace_clear(
        self, session: AsyncSession, mission: Mission, task: MissionTask,
        sector: SearchSector | None, summary: OrchestrationSummary,
    ) -> bool:
        """Released work is re-allocated only on evidence that the aircraft it
        left is no longer flying it (no altitude separation is configured).
        The clearance is recorded on the sector (on the task for a re-look,
        which has none); until then the task waits, recorded once per entry
        into the wait.

        R-3 (W-4): the recorded clearance is not permanent. It stands while
        nothing newer is known, but once the aircraft has been heard from
        after it and no longer shows clear, the clearance is withdrawn
        (recorded) and the work waits again."""
        holder = ((sector.attributes or {}) if sector is not None
                  else (task.evidence or {}))
        recovery = holder.get("recovery") or {}
        lost = recovery.get("drone_id")
        if not lost:
            return True
        latched = recovery.get("airspace_clear")
        code = (sector.sector_code if sector is not None
                else _delivery_label(task, None)
                if task.task_type is TaskType.DELIVER_SURVIVOR_KIT else _relook_label(task))
        status, reason, observed = "UNKNOWN", "no airspace evidence source is configured", None
        if self._airspace is not None:
            try:
                check = self._airspace(lost)
                status, reason = str(check.status), str(check.reason)
                observed = getattr(check, "observed", None)
            except Exception as exc:  # unknown is not clear
                status, reason = "UNKNOWN", f"airspace check failed: {exc}"
        if latched:
            if status == "PASS" or not _heard_since(observed, latched.get("at")):
                return True  # nothing newer contradicts the recorded clearance
            if not await self._withdraw_clearance(session, mission, task, sector, recovery,
                                                  lost, code, reason, summary):
                return False
            recovery = {k: v for k, v in recovery.items() if k != "airspace_clear"}
        if status == "PASS":
            cleared = {**recovery, "airspace_clear": {"at": self._clock().isoformat(),
                                                       "reason": reason}}

            async def record() -> None:
                if sector is None:
                    await self._tasks.annotate(
                        session, task, "recovery", cleared,
                        reason=f"{code}: airspace of {lost} clear ({reason})")
                else:
                    await self._search.set_attributes(
                        session, sector, {"recovery": cleared},
                        reason=f"{code}: airspace of {lost} clear ({reason})")
                await self._decide(session, mission.id, DecisionKind.RECOVERY_INITIATED,
                                   Outcome.APPLIED,
                                   f"{code}: {reason}; released work may be reassigned",
                                   drone_id=lost, sector_code=code, task_id=task.id,
                                   evidence={"code": "AIRSPACE_CLEAR"})

            return await self._run_step(session, mission.id, f"clearing airspace {code}",
                                        record, summary, sector_code=code, task_id=task.id,
                                        recover=False)
        summary.waiting.append(code)
        await self._decide_once(
            session, mission.id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
            f"{code} waits: {reason}", code="AIRSPACE_NOT_CLEAR", task_id=task.id,
            since=task.state_changed_at, drone_id=lost, sector_code=code,
            evidence={"airspace_status": status})
        if recovery.get("returning") and self._in_contact(lost):
            return False  # F5: seen on its way home; an ordinary wait, not an incident
        await self._recovery_once(
            session, mission.id, task.id, "AIRSPACE_NOT_CLEAR",
            f"{code} is not reassigned until {lost} is shown clear of the area ({reason}); "
            "Abort/Recall if it does not clear", summary, sector_code=code, drone_id=lost)
        return False

    def _in_contact(self, drone_id: str) -> bool:
        try:
            return bool(self._fleet.state(drone_id).is_connected)
        except Exception:
            return False

    async def _withdraw_clearance(
        self, session: AsyncSession, mission: Mission, task: MissionTask,
        sector: SearchSector | None, recovery: dict[str, Any], lost: str, code: str,
        reason: str, summary: OrchestrationSummary,
    ) -> bool:
        """The aircraft was heard from after its airspace was recorded clear
        and no longer shows clear: the clearance is void (history kept)."""
        withdrawn = {k: v for k, v in recovery.items() if k != "airspace_clear"}
        withdrawn["clearance_withdrawn"] = {"at": self._clock().isoformat(), "reason": reason,
                                            "was": recovery.get("airspace_clear")}

        async def record() -> None:
            note = f"{code}: clearance of {lost}'s airspace withdrawn ({reason})"
            if sector is None:
                await self._tasks.annotate(session, task, "recovery", withdrawn, reason=note)
            else:
                await self._search.set_attributes(session, sector, {"recovery": withdrawn},
                                                  reason=note)
            await self._decide(session, mission.id, DecisionKind.ALLOCATION_BLOCKED,
                               Outcome.BLOCKED,
                               f"{code}: {lost} was heard from after its airspace was "
                               f"recorded clear and no longer shows clear ({reason}); the "
                               "work waits again",
                               drone_id=lost, sector_code=code, task_id=task.id,
                               evidence={"code": "AIRSPACE_CLEARANCE_WITHDRAWN"})

        return await self._run_step(session, mission.id, f"withdrawing clearance {code}",
                                    record, summary, sector_code=code, task_id=task.id,
                                    recover=False)

    async def _watch_endurance(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Decision 4: hand off only on a calibrated prediction that the owner
        cannot finish above reserve. UNKNOWN (uncalibrated, no data) does
        nothing; the tracker's critical threshold still applies. No command is
        sent: the aircraft returns on its own battery failsafe or a Recall, and
        its work waits for its airspace to clear."""
        if self._endurance is None:
            return
        for task in await self._open_tasks(session, mission.id):
            if (task.task_type is not TaskType.SEARCH_SECTOR
                    or task.state is not TaskState.IN_PROGRESS
                    or task.assigned_drone_uuid is None):
                continue
            drone_id = self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
            sector = await self._reload_sector(session, task.sector_id)
            if drone_id is None or sector is None:
                continue
            pct, route = await self._endurance_inputs(session, drone_id, sector)
            verdict = self._endurance(pct, route)
            if verdict.status != "FAIL":
                continue
            owner = task.assigned_drone_uuid
            evidence = {"battery_pct": pct, "remaining_route_m": route}
            if not await self._release_work(
                    session, mission, task.id, drone_id, f"{BATTERY_TRIGGER}: {verdict.message}",
                    alive=True, summary=summary, evidence=evidence):
                continue
            # D-5: an aircraft that cannot finish its own work keeps none of
            # the work queued behind it.
            for queued in await self._open_tasks(session, mission.id):
                if queued.state is TaskState.QUEUED and queued.assigned_drone_uuid == owner:
                    await self._release_work(
                        session, mission, queued.id, drone_id,
                        f"{BATTERY_TRIGGER}: queued behind work it cannot finish "
                        f"({verdict.message})", alive=True, summary=summary, evidence=evidence)

    async def _endurance_inputs(
        self, session: AsyncSession, drone_id: str, sector: SearchSector,
    ) -> tuple[float | None, float | None]:
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return None, None
        battery = state.battery.value
        status = str(self._fleet.policy.status("battery", state.battery))
        pct = battery.remaining_percent if battery is not None and status == "FRESH" else None
        position, home = state.position.value, state.home.value
        rows = await self._waypoints(session, sector.id)
        if position is None or home is None or not rows:
            return pct, None
        points = [_latlon(w) for w in rows]
        passed = 0
        if sector.progress_observed_at is not None:
            passed = max(0, min(len(points), math.floor(sector.progress * len(points) + 1e-6)))
        path = [(position.latitude, position.longitude), *points[passed:],
                (home.latitude, home.longitude)]
        return pct, sum(haversine_m(a[0], a[1], b[0], b[1])
                        for a, b in zip(path, path[1:], strict=False))

    async def _promote_queued(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Queued follow-on work becomes the aircraft's active task (D-4).

        Only once the owner holds no other task, and then on evidence:

        * plan not yet sent (REQUIRED): promoted to ASSIGNED; the dispatch then
          sends it as the aircraft's whole plan;
        * combined plan VERIFIED: promoted *and started* only when telemetry
          received after the acknowledgement shows the aircraft inside this
          sector's segment. If the active task ended any other way (released,
          blocked) the aircraft may still be flying the earlier segment: the
          work stays QUEUED until it gets there;
        * being sent, or an outcome needing recovery: stays QUEUED."""
        tasks = await self._open_tasks(session, mission.id)
        held = {t.assigned_drone_uuid for t in tasks if t.state in TASK_HOLDING_STATES}
        queued = sorted((t for t in tasks if t.state is TaskState.QUEUED),
                        key=lambda t: (t.state_changed_at or datetime.min.replace(tzinfo=UTC),
                                       str(t.id)))
        for task in queued:
            owner = task.assigned_drone_uuid
            if owner is None or owner in held:
                continue
            drone_id = self._fleet.drone_id_for_uuid(owner)
            if drone_id is not None and task.task_type is TaskType.VERIFY_DETECTION:
                if await self._promote_relook(session, mission, task, drone_id, summary):
                    held.add(owner)
                continue
            sector = await self._reload_sector(session, task.sector_id)
            if drone_id is None or sector is None:
                continue
            dispatch = (task.evidence or {}).get("dispatch") or {}
            flying = False
            if dispatch.get("state") == DispatchState.VERIFIED:
                segment = (sector.attributes or {}).get("plan_segment") or {}
                progress = self._plan_progress(drone_id, dispatch)
                if not (progress is not None and sector.state is SectorState.ASSIGNED
                        and segment.get("drone_id") == drone_id
                        and segment.get("plan_total") == dispatch.get("plan_total")
                        and progress.current >= int(segment.get("start", 0))):
                    continue  # still flying the earlier part of its plan, or not seen
                flying = True
            elif dispatch.get("state") not in (None, DispatchState.REQUIRED):
                continue
            code = sector.sector_code
            task_id = task.id

            async def promote(t: MissionTask = task, s: SearchSector = sector,
                              d: str = drone_id, fly: bool = flying,
                              c: str = code) -> None:
                await self._tasks.transition(
                    session, t, TaskState.ASSIGNED, drone_uuid=t.assigned_drone_uuid,
                    drone_id=d, sector_code=c,
                    reason=("aircraft reached this sector in its verified plan" if fly else
                            "no other task held; queued work promoted, to be dispatched"))
                if fly:
                    await self._search.mark_started(session, s, d)
                    await self._tasks.transition(
                        session, t, TaskState.IN_PROGRESS, drone_id=d, sector_code=c,
                        reason="telemetry shows the aircraft inside this sector's segment")
                    await self._decide(session, mission.id, DecisionKind.TASK_STARTED,
                                       Outcome.APPLIED, f"{c}: follow-on work started",
                                       drone_id=d, sector_code=c, task_id=t.id)

            if await self._run_step(session, mission.id, f"promoting {code}", promote,
                                    summary, sector_code=code, task_id=task_id):
                held.add(owner)
                summary.promoted.append(code)

    async def _watch_lost_aircraft(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """A released aircraft seen airborne in PLAN mode while its former work
        is committed to another aircraft, and before any new plan of its own
        was verified, may be flying its old plan over that work: raised once
        per task, nothing commanded."""
        tasks = await self._open_tasks(session, mission.id)
        sectors = await self._sectors(session, mission.id)
        for task in tasks:
            sector = sectors.get(task.sector_id) if task.sector_id else None
            delivery = task.task_type is TaskType.DELIVER_SURVIVOR_KIT
            if (sector is None and not delivery) or task.state not in TASK_COMMITTED_STATES:
                continue
            holder = (sector.attributes if sector is not None else task.evidence) or {}
            lost = (holder.get("recovery") or {}).get("drone_id")
            if not lost:
                continue
            code = sector.sector_code if sector is not None else _delivery_label(task, None)
            try:
                state = self._fleet.state(lost)
            except Exception:
                continue
            lost_uuid = self._fleet.drone_uuid(lost)
            if lost_uuid == task.assigned_drone_uuid:
                continue  # its own work again (F5)
            new_plan = any(t.assigned_drone_uuid == lost_uuid
                           and _dispatch_state(t) == DispatchState.VERIFIED for t in tasks)
            if (state.is_connected and state.in_air.value is True and not new_plan
                    and meaning(state.flight_mode.value) is ModeMeaning.PLAN):
                await self._recovery_once(
                    session, mission.id, task.id, "LOST_AIRCRAFT_ON_OLD_PLAN",
                    f"CONFLICT: {lost} is back and flying a plan ({state.flight_mode.value}) "
                    f"while {code} is committed to another aircraft; two "
                    "aircraft may be over the same area at the same altitude -- hold or "
                    "return one now", summary,
                    sector_code=sector.sector_code if sector is not None else None,
                    drone_id=lost)

    # ------------------------------------------- D4: gated in-flight dispatch
    async def dispatch_pending(self, mission_id: uuid.UUID) -> list[str]:
        """Send work committed while the mission flies (marker REQUIRED).

        Per aircraft, one plan: the rest of its active sector (resuming at its
        current target), then each committed follow-on sector from its resume
        point. Sent only through ``MissionManager.dispatch_task_plan``: the
        execution gate first, then the durable journal. A refusal before
        anything flew blocks the work (retried, bounded); an incomplete or
        uncertain outcome needs Abort/Recall. Returns the aircraft attempted.
        """
        if self._missions is None:
            return []
        attempted: list[str] = []
        async with self._lock(mission_id):
            try:
                async with self._session_factory() as session:
                    if session is None:
                        return []
                    await self._bound_lock_waits(session)
                    mission = (await session.execute(
                        select(Mission).where(Mission.id == mission_id)
                        .with_for_update(skip_locked=True)
                        .execution_options(populate_existing=True))).scalars().first()
                    if (mission is None or mission.state not in DISPATCH_MISSION_STATES
                            or await self._execution_active(session, mission_id)):
                        return []
                    # F3 first: an aircraft holding over a survivor cannot wait
                    # for another aircraft's upload and takeoff.
                    await self._release_pending(session, mission)
                    mission = (await session.execute(
                        select(Mission).where(Mission.id == mission_id)
                        .execution_options(populate_existing=True))).scalars().one()
                    if mission.state not in DISPATCH_MISSION_STATES:
                        return []
                    tasks = await self._open_tasks(session, mission_id)
                    owners = sorted({t.assigned_drone_uuid for t in tasks
                                     if t.state in TASK_COMMITTED_STATES
                                     and t.assigned_drone_uuid is not None
                                     and _dispatch_state(t) == DispatchState.REQUIRED},
                                    key=str)
                    for owner in owners:
                        drone_id = self._fleet.drone_id_for_uuid(owner)
                        if drone_id is None:
                            continue
                        attempted.append(drone_id)
                        await self._dispatch_one(session, mission, owner, drone_id)
                        mission = (await session.execute(
                            select(Mission).where(Mission.id == mission_id)
                            .execution_options(populate_existing=True))).scalars().one()
                        if mission.state not in DISPATCH_MISSION_STATES:
                            break
            except DBAPIError as exc:
                logger.warning("orchestrator_dispatch_rolled_back", mission_id=str(mission_id),
                               error=str(exc.orig or exc))
        return attempted

    # ------------------------------------------------- F3: the kit release
    async def _release_pending(self, session: AsyncSession, mission: Mission) -> None:
        """Release each kit whose aircraft is holding at its drop point."""
        if self._missions is None or self.deliveries is None:
            return
        waiting = [t.id for t in await self._open_tasks(session, mission.id)
                   if t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                   and t.state is TaskState.IN_PROGRESS
                   and ((t.evidence or {}).get("delivery") or {}).get("at_target_at")
                   and not ((t.evidence or {}).get("delivery") or {}).get(
                       "release_commanded_at")]
        for task_id in waiting:
            await self._release_one(session, mission, task_id)

    async def _release_refusal(
        self, session: AsyncSession, task: MissionTask, window: ReleaseWindow | None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Why this kit must not be released now (None = every condition is
        shown), and what was observed."""
        d = dict((task.evidence or {}).get("dispatch") or {})
        info = dict((task.evidence or {}).get("delivery") or {})
        segment = _segment_for(d, task.id)
        drone_id = d.get("drone_id")
        cfg = self._delivery_flight
        if (task.state is not TaskState.IN_PROGRESS or info.get("release_commanded_at")
                or d.get("state") != DispatchState.VERIFIED or segment is None
                or window is None or not drone_id):
            return "the delivery is not holding at its drop point", {}
        attempts = int((info.get("release") or {}).get("attempt") or 0)
        if attempts >= cfg.release_max_attempts:
            return f"already tried {attempts} times", {}
        progress = self._plan_progress(drone_id, d)
        if progress is None or progress.current != int(segment["drop_index"]):
            return "telemetry does not show the aircraft at the drop item of its plan", {}
        arrived = _parse_time(info.get("at_target_at"))
        held = (self._clock() - arrived).total_seconds() if arrived is not None else None
        if held is None or held > float(segment["hold_s"]) - cfg.release_margin_s:
            return "too little of the hold is left", {"held_s": held}
        record = (await session.execute(
            select(DeliveryTask).where(DeliveryTask.id == task.delivery_task_id)
            .execution_options(populate_existing=True))).scalars().first()
        if record is None or record.state is not DeliveryState.AT_TARGET:
            return ("the delivery record is "
                    + (str(record.state) if record is not None else "missing")), {}
        survivor = await self._reload_survivor(session, task.survivor_id)
        if survivor is None or survivor.state is not SurvivorState.DELIVERY_IN_PROGRESS:
            return "the survivor is no longer waiting for this delivery", {}
        kits = await kit_evidence(session, task.mission_id)
        if (str(kits.approval_id) != info.get("kit_approval_id")
                or task.assigned_drone_uuid not in kits.available):
            return f"no unused kit is recorded aboard {drone_id}", {}
        report = release_report(self._fleet.state(drone_id), self._fleet.policy, window)
        observed = {**report.observed, "held_s": round(held, 1)}
        return ("; ".join(report.failures) or None), observed

    def _release_window(self, task: MissionTask) -> ReleaseWindow | None:
        segment = _segment_for(dict((task.evidence or {}).get("dispatch") or {}), task.id)
        if segment is None:
            return None
        cfg, target = self._delivery_flight, segment.get("target") or {}
        return ReleaseWindow.from_parameters({
            "latitude": target.get("latitude"), "longitude": target.get("longitude"),
            "height_m": segment.get("drop_height_m"), "radius_m": cfg.release_radius_m,
            "height_tolerance_m": cfg.arrival_height_tolerance_m,
            "max_ground_speed_mps": cfg.release_max_ground_speed_mps,
            "max_vertical_speed_mps": cfg.release_max_vertical_speed_mps})

    async def _release_one(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
    ) -> None:
        """One release attempt, on evidence of this moment.

        ``release_commanded_at`` is committed with the journal's intent, before
        the command: from then on the kit counts as used, whatever happens to
        this process. Only a clear "no" (refused, or never sent) takes it back."""
        mission_id = mission.id
        task = await self._reload_task(session, task_id)
        window = self._release_window(task)
        refusal, observed = await self._release_refusal(session, task, window)
        drone_id = ((task.evidence or {}).get("dispatch") or {}).get("drone_id")
        label = _delivery_label(task, None)
        if refusal is None and self.system_principal is None:
            refusal = "no system principal configured"
        if refusal is not None or window is None:
            await self._decide_once(
                session, mission_id, DecisionKind.TASK_BLOCKED, Outcome.BLOCKED,
                f"{label}: kit held aboard {drone_id}: {refusal}"[:250],
                code="DELIVERY_RELEASE_HELD", task_id=task_id, drone_id=drone_id,
                evidence={"reason": refusal, "observed": observed})
            await session.commit()
            return

        async def commit_intent(execution: Any) -> None:
            # Again, under the mission lock: the check above may be seconds old.
            t = await self._reload_task(session, task_id)
            why, seen = await self._release_refusal(session, t, window)
            if why is not None:
                raise ConflictError(why, code="RELEASE_CONDITIONS_CHANGED")
            info = dict((t.evidence or {}).get("delivery") or {})
            now = self._clock().isoformat()
            await self._tasks.annotate(
                session, t, "delivery",
                {**info, "release_commanded_at": now,
                 "release": {"state": str(ReleaseState.SENDING), "at": now,
                             "attempt": int((info.get("release") or {}).get("attempt") or 0) + 1,
                             "execution_id": str(execution.id), "drone_id": drone_id,
                             "drone_uuid": str(t.assigned_drone_uuid),
                             "window": window.as_parameters(), "observed": seen}},
                reason=f"commanding {drone_id} to release the kit")

        async def outcome(step: ExecutionStepState, detail: str | None) -> None:
            # In the journal's final commit. If it fails, the marker stays
            # SENDING and the next pass settles it from the journal.
            failure = await self._savepoint(
                session, lambda: self._settle_release(session, mission_id, task_id, step, detail))
            if failure is not None:
                logger.error("release_outcome_not_recorded", mission_id=str(mission_id),
                             task_id=str(task_id), error=str(failure))

        step = None
        try:
            await self._let_operator_through(session)
            step = await self._missions.release_payload(
                session, mission, self.system_principal, drone_id, window.as_parameters(),
                evidence={"task_ids": [str(task_id)], "observed": observed},
                before_send=commit_intent, on_outcome=outcome)
        except ExecutionStateUncertainError as exc:
            with contextlib.suppress(Exception):
                await session.rollback()
            await self._settle_release(session, mission_id, task_id,
                                       ExecutionStepState.UNCERTAIN, exc.message)
        except GCSError as exc:  # refused before anything was recorded or sent
            with contextlib.suppress(Exception):
                await session.rollback()
            await self._decide_once(
                session, mission_id, DecisionKind.TASK_BLOCKED, Outcome.BLOCKED,
                f"{label}: release not sent to {drone_id}: {exc.code}: {exc.message}"[:250],
                code=f"DELIVERY_RELEASE_{exc.code}"[:64], task_id=task_id, drone_id=drone_id)
        await session.commit()
        if step is ExecutionStepState.ACKNOWLEDGED:
            # The outcome is durable; nothing is locked while waiting.
            await self._position_after(drone_id, self._clock())
            await self._decide_delivery(session, mission, task_id,
                                        OrchestrationSummary(mission_id))
            await session.commit()

    async def _position_after(self, drone_id: str, at: datetime) -> None:
        """Wait briefly for a position received after ``at`` (F4)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._delivery_flight.release_evidence_wait_s
        while loop.time() < deadline:
            sample = PositionSample.latest(self._fleet.state(drone_id))
            if sample is not None and sample.at > at:
                return
            await asyncio.sleep(0.1)

    async def _decide_delivery(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        summary: OrchestrationSummary,
    ) -> None:
        """F4: is an accepted release a delivery? (User decision 2.)

        DELIVERED = the autopilot accepted the release, and a position fresh at
        that moment puts the aircraft within the release radius and drop height.
        What is recorded is where the *aircraft* was, how far that is from the
        survivor's estimated position, and how uncertain that estimate is. Where
        the kit landed is not measured, and no accuracy zone is claimed.
        Without that evidence the delivery FAILED, with the kit used."""
        from geoalchemy2.shape import to_shape

        task = await self._reload_task(session, task_id)
        if task.state in TASK_TERMINAL_STATES:
            return
        release = dict(((task.evidence or {}).get("delivery") or {}).get("release") or {})
        window = ReleaseWindow.from_parameters(release.get("window"))
        if release.get("state") != ReleaseState.ACKNOWLEDGED or window is None:
            return
        accepted_at = _parse_time(release.get("accepted_at"))
        try:
            after = PositionSample.latest(self._fleet.state(release.get("drone_id") or ""))
        except Exception:  # the aircraft is no longer known to the fleet
            after = None
        if after is not None and accepted_at is not None and after.at <= accepted_at:
            after = None
        verdict = delivery_evidence(
            window, accepted_at, PositionSample.from_observed(release.get("observed")), after,
            self._fleet.policy.limits("position")[0])
        evidence: dict[str, Any] = {
            "release_accepted_at": release.get("accepted_at"), "aircraft": verdict.evidence,
            "landing_position": "NOT_MEASURED"}
        survivor = await self._reload_survivor(session, task.survivor_id)
        if survivor is not None and verdict.evidence:
            point = to_shape(survivor.location)
            evidence["survivor_estimate"] = {
                "latitude": float(point.y), "longitude": float(point.x),
                "accuracy_m": survivor.location_accuracy_m,
                "aircraft_distance_m": round(haversine_m(
                    verdict.evidence["latitude"], verdict.evidence["longitude"],
                    float(point.y), float(point.x)), 2)}
        if not verdict.shown or accepted_at is None:
            await self._end_delivery(
                session, mission, task_id, TaskState.FAILED, "RELEASE_NOT_EVIDENCED",
                f"the release was accepted, but {verdict.detail}; the kit is counted as used "
                "and the delivery is not claimed", summary,
                evidence={"delivery_evidence": evidence})
            return
        estimate = evidence.get("survivor_estimate") or {}
        accuracy = estimate.get("accuracy_m")
        await self._end_delivery(
            session, mission, task_id, TaskState.COMPLETED, "DELIVERED",
            f"release accepted with the aircraft {verdict.detail}, "
            f"{estimate.get('aircraft_distance_m')} m from the survivor's estimated position ("
            + (f"itself ±{accuracy:g} m" if accuracy is not None else "accuracy unknown")
            + "); landing position not measured", summary,
            evidence={"delivery_evidence": evidence}, delivered_at=accepted_at)

    async def _settle_release(
        self, session: AsyncSession, mission_id: uuid.UUID, task_id: uuid.UUID,
        step: ExecutionStepState, detail: str | None, *, live: bool = True,
        accepted_at: datetime | None = None,
    ) -> None:
        """Record what became of a commanded release. Idempotent. ``live``: the
        answer has just arrived; otherwise ``accepted_at`` is what the journal
        shows, None when it does not show it."""
        task = await self._reload_task(session, task_id)
        info = dict((task.evidence or {}).get("delivery") or {})
        release = dict(info.get("release") or {})
        if task.state in TASK_TERMINAL_STATES or release.get("state") != ReleaseState.SENDING:
            return
        state = {ExecutionStepState.ACKNOWLEDGED: ReleaseState.ACKNOWLEDGED,
                 ExecutionStepState.REJECTED: ReleaseState.REFUSED,
                 ExecutionStepState.NOT_SENT: ReleaseState.NOT_SENT,
                 }.get(step, ReleaseState.UNCERTAIN)
        drone_id = release.get("drone_id")
        now = self._clock().isoformat()
        release.update(state=str(state), detail=(detail or "")[:250] or None, settled_at=now)
        if state is ReleaseState.ACKNOWLEDGED:
            at = self._clock() if live else accepted_at
            release["accepted_at"] = at.isoformat() if at is not None else None
        aboard = state in (ReleaseState.REFUSED, ReleaseState.NOT_SENT)
        if aboard:
            info.pop("release_commanded_at", None)
        what = {ReleaseState.ACKNOWLEDGED: "accepted the release; delivery not yet evidenced",
                ReleaseState.REFUSED: "refused the release; the kit is still aboard",
                ReleaseState.NOT_SENT: "was not sent the release; the kit is still aboard",
                ReleaseState.UNCERTAIN: "never answered the release; the kit may be gone and "
                                        "it will not be commanded again"}[state]
        reason = f"{_delivery_label(task, None)}: {drone_id} {what}"[:250]
        await self._tasks.annotate(session, task, "delivery", {**info, "release": release},
                                   reason=reason)
        if not aboard and self.deliveries is not None and task.delivery_task_id is not None:
            await self.deliveries.advance_orchestrated(
                session, task.delivery_task_id, DeliveryState.DELIVERY_INITIATED,
                {"release": release})
        ok = state is ReleaseState.ACKNOWLEDGED
        await record_decision(
            self._events, session, mission_id,
            Decision(kind=(DecisionKind.DELIVERY_RELEASE_ACCEPTED if ok else
                           DecisionKind.TASK_BLOCKED if aboard else
                           DecisionKind.MISSION_RECOVERY_REQUIRED),
                     outcome=Outcome.APPLIED if ok else Outcome.BLOCKED, reason=reason,
                     drone_id=drone_id, task_id=task.id, survivor_id=task.survivor_id,
                     evidence={"code": f"DELIVERY_RELEASE_{state}", "release": release}),
            provenance=self._provenance)

    async def _resolve_release(
        self, session: AsyncSession, mission: Mission, task_id: uuid.UUID,
        info: dict[str, Any], summary: OrchestrationSummary,
    ) -> None:
        """A SENDING release with no execution running: settled from the
        journal, never sent again. No clear record = UNCERTAIN."""
        execution_id = _to_uuid((info.get("release") or {}).get("execution_id"))
        step, accepted_at = ExecutionStepState.UNCERTAIN, None
        if self._journal is not None and execution_id is not None:
            rows = await self._journal.steps(session, execution_id)
            if rows:
                step = rows[-1].state
                # Reconciled after a restart: that it was accepted is known, when is not.
                if "reconciled_from_command" not in (rows[-1].result or {}):
                    accepted_at = rows[-1].resolved_at
        await self._run_step(
            session, mission.id, "settling a kit release",
            lambda: self._settle_release(session, mission.id, task_id, step,
                                         "settled from the journal", live=False,
                                         accepted_at=accepted_at),
            summary, task_id=task_id)

    async def _dispatch_one(
        self, session: AsyncSession, mission: Mission, owner: uuid.UUID, drone_id: str,
    ) -> None:
        mission_id = mission.id
        summary = OrchestrationSummary(mission_id)
        try:
            plan = await self._build_plan(session, mission_id, owner, drone_id)
        except _SeparationWait as wait:
            await self._wait_for_separation(session, mission_id, drone_id, wait, summary)
            await session.commit()
            return
        required = plan["required"]
        if plan.get("refused"):
            await self._dispatch_failed(session, mission_id, required, plan["refused"], summary)
            await session.commit()
            return
        if self.system_principal is None:
            # No identity to attribute commands to: refused, nothing recorded or sent.
            await self._dispatch_failed(session, mission_id, required,
                                        "no system principal configured", summary)
            await session.commit()
            return
        evidence = {"task_ids": [str(t) for t in required], "segments": plan["segments"],
                    "launch": plan["launch"]}
        # Durable identity of what is sent; the journal stores the same values.
        marker = {"drone_id": drone_id, "segments": plan["segments"],
                  "plan_total": len(plan["items"]),
                  "plan_fingerprint": plan_fingerprint(plan["items"]),
                  "launch": plan["launch"]}

        async def mark_sending(execution: Any) -> None:
            # Committed with the journal's intent, before the first command.
            for task_id in required:
                task = await self._reload_task(session, task_id)
                await self._tasks.annotate(
                    session, task, "dispatch",
                    {**marker, "state": str(DispatchState.SENDING),
                     "execution_id": str(execution.id),
                     "sending_at": self._clock().isoformat()},
                    reason=f"dispatching the plan to {drone_id}")

        async def mark_acknowledged(execution: Any) -> None:
            # Committed together with the journal's COMPLETED (W-3). The
            # timeout and the "telemetry after" boundary both start here.
            at = self._clock().isoformat()
            for task_id in required:
                task = await self._reload_task(session, task_id)
                previous = dict((task.evidence or {}).get("dispatch") or {})
                await self._tasks.annotate(
                    session, task, "dispatch",
                    {**previous, "state": str(DispatchState.ACKNOWLEDGED),
                     "acknowledged_at": at},
                    reason=f"{drone_id} acknowledged the plan start; not yet seen flying it")

        try:
            await self._let_operator_through(session)
            result = await self._missions.dispatch_task_plan(
                session, mission, self.system_principal, drone_id, plan["items"],
                launch=plan["launch"], evidence=evidence,
                takeoff_altitude_m=plan["takeoff_altitude_m"], before_send=mark_sending,
                on_started=mark_acknowledged, launch_purpose=_launch_purpose(plan["segments"]))
        except LaunchAreaWait as exc:  # nothing recorded or sent: wait, ask again next pass
            with contextlib.suppress(Exception):
                await session.rollback()
            await self._wait_for_launch_area(session, mission_id, drone_id, required,
                                             exc.message, summary)
            await session.commit()
            return
        except ExecutionStateUncertainError as exc:
            with contextlib.suppress(Exception):
                await session.rollback()
            await self._dispatch_outcome(session, mission_id, required, DispatchState.UNCERTAIN,
                                         f"dispatch outcome unknown: {exc.message}", summary,
                                         drone_id)
            await session.commit()
            return
        except GCSError as exc:  # refused before anything was sent (gate, journal)
            with contextlib.suppress(Exception):
                await session.rollback()
            await self._dispatch_failed(session, mission_id, required,
                                        f"{exc.code}: {exc.message}", summary)
            await session.commit()
            return

        phases = [r.requested for r in result.results]
        if result.execution_state == "COMPLETED":
            # ACKNOWLEDGED was committed with the journal; flight is not yet
            # evidenced -- telemetry decides (_verify_dispatches).
            logger.info("orchestrator_dispatch_acknowledged", drone_id=drone_id,
                        mission_id=str(mission_id), tasks=[str(t) for t in required])
        elif result.execution_state == "UNCERTAIN":
            await self._dispatch_outcome(session, mission_id, required, DispatchState.UNCERTAIN,
                                         result.detail or "outcome unknown", summary, drone_id)
        elif phases and phases[-1] in ("UPLOAD_MISSION", "ARM", "DISARM"):
            # Nothing flew: the upload was refused, or arming failed and was undone.
            await self._dispatch_failed(session, mission_id, required,
                                        result.detail or "plan not accepted", summary)
        else:
            await self._dispatch_outcome(session, mission_id, required,
                                         DispatchState.INCOMPLETE,
                                         result.detail or "dispatch incomplete", summary,
                                         drone_id)
        await session.commit()

    async def _build_plan(
        self, session: AsyncSession, mission_id: uuid.UUID, owner: uuid.UUID, drone_id: str,
    ) -> dict[str, Any]:
        tasks = [t for t in await self._open_tasks(session, mission_id)
                 if t.assigned_drone_uuid == owner and t.state in TASK_COMMITTED_STATES]
        required = [t.id for t in tasks if _dispatch_state(t) == DispatchState.REQUIRED]
        out: dict[str, Any] = {"required": required, "items": [], "segments": [],
                               "launch": False}
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return {**out, "refused": f"{drone_id} has no runtime state"}
        in_air = state.in_air.value
        if in_air is None:
            return {**out, "refused": "flight state unknown; not dispatched"}
        held = [t for t in tasks if t.state in TASK_HOLDING_STATES]
        active = held[0] if held and _dispatch_state(held[0]) != DispatchState.REQUIRED else None
        follow = [t for t in tasks if t is not active]
        follow.sort(key=lambda t: (t.state is TaskState.QUEUED,
                                   t.state_changed_at or datetime.min.replace(tzinfo=UTC),
                                   str(t.id)))
        items: list[MissionItemSpec] = []
        segments: list[dict[str, Any]] = []

        async def add(sector: SearchSector, resume: int) -> None:
            rows = await self._waypoints(session, sector.id)
            rest = rows[resume:]
            if not rest:
                return
            segments.append({"sector_id": str(sector.id), "drone_id": drone_id,
                             "start": len(items), "end": len(items) + len(rest),
                             "offset": resume, "total": len(rows)})
            for w in rest:
                lat, lon = _latlon(w)
                items.append(MissionItemSpec(latitude=lat, longitude=lon,
                                             relative_altitude_m=w.relative_altitude_m,
                                             speed_mps=w.speed_mps,
                                             acceptance_radius_m=w.acceptance_radius_m))

        if active is not None and active.task_type is not TaskType.SEARCH_SECTOR:
            return {**out, "refused": f"{drone_id} is flying a {active.task_type}; "
                                      "other work cannot be combined with it"}
        if active is not None:
            sector = await self._reload_sector(session, active.sector_id)
            flying = (in_air is True and meaning(state.flight_mode.value)
                      in (ModeMeaning.PLAN, ModeMeaning.HOLDING))
            if sector is None or sector.state is not SectorState.IN_PROGRESS or not flying:
                return {**out, "refused": f"{drone_id}'s active task is not being flown; "
                                          "follow-on work cannot be combined with it"}
            rows = await self._waypoints(session, sector.id)
            passed = 0
            if sector.progress_observed_at is not None:
                passed = max(0, min(len(rows), math.floor(sector.progress * len(rows) + 1e-6)))
            await add(sector, passed)
        for task in follow:
            if task.task_type is TaskType.DELIVER_SURVIVOR_KIT:
                if items:
                    return {**out, "refused": "a kit delivery is flown on its own"}
                refused = await self._add_delivery(session, mission_id, task, drone_id, state,
                                                   items, segments)
                if refused:
                    return {**out, "refused": refused}
                continue
            if task.task_type is TaskType.VERIFY_DETECTION:
                refused = await self._add_relook(session, mission_id, task, drone_id, state,
                                                 items, segments)
                if refused:
                    return {**out, "refused": refused}
                continue
            if task.task_type is not TaskType.SEARCH_SECTOR:
                return {**out, "refused": f"{task.task_type} work cannot be dispatched here"}
            sector = await self._reload_sector(session, task.sector_id)
            if sector is None:
                return {**out, "refused": "a committed sector no longer exists"}
            rows = await self._waypoints(session, sector.id)
            await add(sector, recovery_resume_index(sector, len(rows)))
        if not items:
            return {**out, "refused": "no remaining waypoints to fly"}
        if not any("kind" in seg for seg in segments):
            # Stage 1A: a scout's new search plan is checked against every
            # other aircraft's flight, as a delivery's is (it was not before).
            await self._search_apart(session, mission_id, drone_id, state, items,
                                     (required or [t.id for t in tasks])[0])
        # A delivery or re-look climbs to its own altitude, not through the
        # search altitude first.
        takeoff = items[0].relative_altitude_m if "kind" in segments[0] else None
        return {**out, "items": items, "segments": segments, "launch": in_air is False,
                "takeoff_altitude_m": takeoff}

    async def _add_delivery(
        self, session: AsyncSession, mission_id: uuid.UUID, task: MissionTask, drone_id: str,
        state: Any, items: list[MissionItemSpec], segments: list[dict[str, Any]],
    ) -> str | None:
        """Append the delivery flight (F2). Returns a refusal.

        Re-checked here, at the moment of dispatch: the survivor still awaits
        this delivery, every point is inside the mission fence, and the live
        delivery safety check (link, telemetry, GPS, health, battery and
        return energy, distance, geofence) passes."""
        from geoalchemy2.shape import to_shape

        survivor = await self._reload_survivor(session, task.survivor_id)
        if survivor is None or survivor.state is not SurvivorState.ASSIGNED:
            return "the survivor is no longer waiting for this delivery"
        if self.deliveries is None or task.delivery_task_id is None:
            return "the delivery has no record to fly against"
        if (((task.evidence or {}).get("delivery") or {}).get("airborne_retry")
                and state.in_air.value is not True):
            return f"{drone_id} came down before it could try again; it is not relaunched"
        mission = await session.get(Mission, mission_id)
        point = to_shape(survivor.location)
        lat, lon = float(point.y), float(point.x)
        plan = delivery_plan(lat, lon, mission.delivery_altitude_m if mission else None,
                             self._delivery_flight, self._delivery_cruise_mps)
        if plan is None:
            return ("the mission's delivery altitude is missing or not above the drop "
                    "height; no altitude is invented")
        refused = await self._fence_refusal(mission_id, [(lat, lon)], plan.transit_altitude_m)
        if refused:
            return refused
        report = self.deliveries.evaluate_safety(state, lat, lon, mission_id,
                                                 own_task_id=task.delivery_task_id)
        if not report.safe:
            return "delivery safety check failed: " + "; ".join(
                f"{c.name} {c.reason or ''}".strip() for c in report.failures)[:200]
        plan, step_first = await self._separated_plan(session, mission, task, survivor,
                                                      drone_id, state, plan)
        if step_first:
            # Straight up or down to the delivery altitude before leaving.
            here = state.position.value
            items.append(replace(plan.items[0], latitude=here.latitude,
                                 longitude=here.longitude))
        segments.append({**plan.segment(len(items)), "task_id": str(task.id),
                         "kind": str(TaskType.DELIVER_SURVIVOR_KIT),
                         "planned_altitude_m": mission.delivery_altitude_m,
                         "survivor_id": str(survivor.id), "drone_id": drone_id,
                         "delivery_task_id": str(task.delivery_task_id),
                         "location_accuracy_m": survivor.location_accuracy_m})
        items.extend(plan.items)
        return None

    async def _separated_plan(
        self, session: AsyncSession, mission: Mission, task: MissionTask, survivor: Survivor,
        drone_id: str, state: Any, plan: DeliveryPlan,
    ) -> tuple[DeliveryPlan, bool]:
        """The delivery at the first altitude where its whole flight -- takeoff,
        legs, descent, return and landing -- stays apart from every other
        aircraft of the mission. True: change altitude before leaving.

        Starts from the reviewed altitude and only goes up, inside the fence.
        Raises ``_SeparationWait`` when no altitude is clear.

        Among the clear ones, the lowest that still leaves every other ready
        delivery an altitude of its own (``_leaves_room``): otherwise the
        aircraft sent first decides, by chance, whether the other can fly at
        the same time. When none does, the lowest clear one: the other waits,
        as before. It never makes an altitude acceptable that was not."""
        cfg = self._delivery_flight
        label = _delivery_label(task, survivor)
        others = await self._other_flights(session, mission, drone_id)
        ready = await self._ready_deliveries(session, mission, drone_id)
        if not others and not ready:
            return plan, False
        position, home = state.position.value, state.home.value
        airborne = state.in_air.value is True
        if position is None or (airborne and home is None):
            raise _SeparationWait(task.id, label, drone_id, "its own position or home is unknown")
        start = (position.latitude, position.longitude)
        back = (home.latitude, home.longitude) if home is not None else start
        height = position.relative_altitude_m if airborne else 0.0
        if height is None:
            raise _SeparationWait(task.id, label, drone_id, "its own height is unknown")
        target = (plan.latitude, plan.longitude)
        blocked: tuple[str, str] | None = None
        fallback: tuple[DeliveryPlan, bool] | None = None
        for altitude in altitude_steps(plan.transit_altitude_m, cfg.vertical_separation_m,
                                       cfg.max_altitude_steps, mission.search_altitude_m):
            if altitude > plan.transit_altitude_m and await self._fence_refusal(
                    mission.id, [target], altitude):
                break  # the fence ends here; the conflict found so far stands
            for step_first in ((False, True) if airborne else (True,)):
                mine = Flight(drone_id, there_and_back(
                    start, height, target, cfg.drop_height_m, altitude, back,
                    return_settings(state.autopilot_config), level_first=step_first), delivery=True)
                found = first_conflict(mine, others, horizontal_m=cfg.horizontal_separation_m,
                                       vertical_m=cfg.vertical_separation_m)
                if found is None:
                    chosen = delivery_plan(plan.latitude, plan.longitude, altitude, cfg,
                                           self._delivery_cruise_mps)
                    assert chosen is not None  # higher than one that was accepted
                    # A launch already ends at the delivery altitude.
                    option = (chosen, step_first and airborne)
                    shut_out = await self._leaves_room(mission, mine, ready)
                    if shut_out is None:
                        if fallback is not None:
                            logger.info("delivery_raised_to_leave_room", drone_id=drone_id,
                                        altitude_m=altitude, task=label)
                        return option
                    fallback = fallback or option
                    blocked = blocked or (shut_out, "it would leave no altitude for its delivery")
                    continue
                blocked = blocked or found
        if fallback is not None:
            # Safe on its own; the other delivery waits until this one is clear.
            logger.info("delivery_sequenced", drone_id=drone_id, task=label,
                        altitude_m=fallback[0].transit_altitude_m, waits=blocked[0] if blocked else None)
            return fallback
        assert blocked is not None
        raise _SeparationWait(task.id, label, *blocked)

    async def _ready_deliveries(
        self, session: AsyncSession, mission: Mission, drone_id: str,
    ) -> list[tuple[str, Any, tuple[float, float]]]:
        """(aircraft, state, survivor) of every other kit delivery committed
        to an aircraft of this mission and not sent yet."""
        from geoalchemy2.shape import to_shape

        out: list[tuple[str, Any, tuple[float, float]]] = []
        for task in await self._open_tasks(session, mission.id):
            if (task.task_type is not TaskType.DELIVER_SURVIVOR_KIT
                    or task.state not in TASK_COMMITTED_STATES
                    or _dispatch_state(task) != DispatchState.REQUIRED
                    or task.assigned_drone_uuid is None):
                continue
            other = self._fleet.drone_id_for_uuid(task.assigned_drone_uuid)
            survivor = await self._reload_survivor(session, task.survivor_id)
            if other is None or other == drone_id or survivor is None:
                continue
            try:
                state = self._fleet.state(other)
            except Exception:
                continue
            point = to_shape(survivor.location)
            out.append((other, state, (float(point.y), float(point.x))))
        return sorted(out, key=lambda r: r[0])

    async def _leaves_room(
        self, mission: Mission, mine: Flight, ready: list[tuple[str, Any, tuple[float, float]]],
    ) -> str | None:
        """The first ready delivery for which ``mine`` leaves no altitude it
        could fly (the same altitudes, fence and separation it will be held to
        when it is planned itself); None when every one has one.

        A preference only: when the time comes, that delivery is planned and
        checked against what is really flying. One whose position, height or
        home is unknown is not planned for here (it will wait anyway)."""
        cfg = self._delivery_flight
        base = mission.delivery_altitude_m
        if base is None or base <= cfg.drop_height_m:
            return None
        for other, state, target in ready:
            position, home = state.position.value, state.home.value
            airborne = state.in_air.value is True
            height = (position.relative_altitude_m if airborne else 0.0) if position else None
            if position is None or height is None or (airborne and home is None):
                continue
            start = (position.latitude, position.longitude)
            back = (home.latitude, home.longitude) if home is not None else start
            room = False
            for altitude in altitude_steps(base, cfg.vertical_separation_m,
                                           cfg.max_altitude_steps, mission.search_altitude_m):
                if await self._fence_refusal(mission.id, [target], altitude):
                    break
                for step_first in ((False, True) if airborne else (True,)):
                    theirs = Flight(other, there_and_back(
                        start, height, target, cfg.drop_height_m, altitude, back,
                        return_settings(state.autopilot_config), level_first=step_first),
                        delivery=True)
                    if conflict(theirs, mine, horizontal_m=cfg.horizontal_separation_m,
                                vertical_m=cfg.vertical_separation_m) is None:
                        room = True
                        break
                if room:
                    break
            if not room:
                return other
        return None

    async def _wait_for_separation(
        self, session: AsyncSession, mission_id: uuid.UUID, drone_id: str,
        wait: _SeparationWait, summary: OrchestrationSummary,
    ) -> None:
        """Not a failure: the work stays with its aircraft and is tried again
        on the next pass. Recorded once per wait."""
        task = await self._reload_task(session, wait.task_id)
        summary.waiting.append(wait.label)
        await self._decide_once(
            session, mission_id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
            f"{wait.label}: {drone_id} waits, because {wait.reason}",
            code="WAITING_FOR_SEPARATION", task_id=task.id, since=task.state_changed_at,
            drone_id=drone_id, evidence={"blocked_by": wait.blocker})
        if not self._in_contact(wait.blocker):
            await self._recovery_once(
                session, mission_id, task.id, "SEPARATION_FROM_LOST_AIRCRAFT",
                f"{wait.label}: {drone_id} is not sent until {wait.blocker}, which is out of "
                "contact, is shown clear; Abort/Recall if it does not clear", summary,
                drone_id=wait.blocker)

    async def _wait_for_launch_area(
        self, session: AsyncSession, mission_id: uuid.UUID, drone_id: str,
        required: list[uuid.UUID], reason: str, summary: OrchestrationSummary,
    ) -> None:
        """Stage 1A: not a failure. The work stays with its aircraft and the
        launch is asked for again on the next pass. Recorded once per wait."""
        if not required:
            return
        task = await self._reload_task(session, required[0])
        label = (_delivery_label(task, None) if task.task_type is TaskType.DELIVER_SURVIVOR_KIT
                 else _relook_label(task) if task.task_type is TaskType.VERIFY_DETECTION
                 else str(task.task_type))
        summary.waiting.append(label)
        await self._decide_once(
            session, mission_id, DecisionKind.ALLOCATION_BLOCKED, Outcome.BLOCKED,
            f"{label}: {drone_id} waits for the launch area: {reason}"[:250],
            code="WAITING_FOR_LAUNCH_AREA", task_id=task.id, since=task.state_changed_at,
            drone_id=drone_id, evidence={"reason": reason[:250]})

    async def _other_flights(
        self, session: AsyncSession, mission: Mission, drone_id: str,
    ) -> list[Flight]:
        """What every other aircraft of the mission may occupy from now on."""
        members = (await session.execute(
            select(MissionDroneAssignment.drone_uuid)
            .where(MissionDroneAssignment.mission_id == mission.id,
                   MissionDroneAssignment.released_at.is_(None)))).scalars().all()
        dispatches = [e for e in (await session.execute(
            select(MissionExecution).where(MissionExecution.mission_id == mission.id)
            .order_by(MissionExecution.created_at.desc()))).scalars() if is_dispatch(e)]
        tasks = await self._open_tasks(session, mission.id)
        flights: list[Flight] = []
        for member in sorted(set(members), key=str):
            other = self._fleet.drone_id_for_uuid(member)
            if other == drone_id:
                continue
            if other is None:
                flights.append(Flight(str(member), unknown="not a known aircraft"))
                continue
            flight = await self._flight_of(
                session, other, [e for e in dispatches
                                 if (e.evidence or {}).get("drone_id") == other],
                [t for t in tasks if t.assigned_drone_uuid == member
                 and t.state in TASK_COMMITTED_STATES])
            if flight is not None:
                flights.append(flight)
        return flights

    async def _flight_of(
        self, session: AsyncSession, drone_id: str, dispatches: list[MissionExecution],
        tasks: list[MissionTask],
    ) -> Flight | None:
        """The space one aircraft may occupy; None when it is shown to occupy
        none (on the ground, or a lost aircraft shown clear of the area)."""
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return Flight(drone_id, unknown="no runtime state")
        sent = dispatches[0].state_changed_at if dispatches else None
        if state.is_connected:
            seen = state.in_air.wall_at
            if (state.in_air.value is False
                    and (sent is None or (seen is not None and seen > sent))):
                return None
        elif self._airspace is not None:
            with contextlib.suppress(Exception):  # unknown is not clear
                if str(self._airspace(drone_id).status) == "PASS":
                    return None
        position, home = state.position.value, state.home.value
        if position is None or position.relative_altitude_m is None or home is None:
            return Flight(drone_id, unknown="its position, height or home is unknown")
        here, height = (position.latitude, position.longitude), position.relative_altitude_m
        base, rtl = (home.latitude, home.longitude), return_settings(state.autopilot_config)
        mode = meaning(state.flight_mode.value)
        if state.is_connected and mode is ModeMeaning.LANDING:
            return Flight(drone_id, (column(here, 0.0, height),))
        if state.is_connected and mode is ModeMeaning.RETURNING:
            return Flight(drone_id, way_home(here, height, height, base, rtl))

        legs: list[Leg] = []
        delivery = False
        # Kit deliveries and re-looks: the plan last sent. One that was not
        # confirmed started may have left the plan before it in place.
        for execution in dispatches:
            for seg in (execution.evidence or {}).get("segments", []):
                if "kind" not in seg:
                    continue  # sectors: from the open tasks below
                target = seg.get("target")
                altitude = seg.get("transit_altitude_m", seg.get("altitude_m"))
                if target is None or altitude is None:
                    return Flight(drone_id, unknown="the plan it flies is not on record")
                delivery = delivery or seg["kind"] == str(TaskType.DELIVER_SURVIVOR_KIT)
                legs += there_and_back(
                    here, height, (target["latitude"], target["longitude"]),
                    seg.get("drop_height_m", altitude), altitude, base, rtl,
                    radius_m=float(seg.get("half_side_m", 0.0)) * math.sqrt(2.0))
            if execution.state is ExecutionState.COMPLETED:
                break
        # Search work: the waypoints still to be flown.
        for task in tasks:
            if task.task_type is not TaskType.SEARCH_SECTOR or task.sector_id is None:
                continue
            sector = await self._reload_sector(session, task.sector_id)
            rows = await self._waypoints(session, task.sector_id)
            passed = (math.floor(sector.progress * len(rows) + 1e-6)
                      if sector is not None and sector.progress_observed_at is not None else 0)
            at, low = here, height
            for w in rows[max(0, min(len(rows), passed)):]:
                to = _latlon(w)
                legs.append(Leg(at, to, min(low, w.relative_altitude_m),
                                max(low, w.relative_altitude_m)))
                at, low = to, w.relative_altitude_m
        if legs:
            return Flight(drone_id, tuple(legs), delivery=delivery)
        if state.is_connected and mode in (ModeMeaning.HOLDING, ModeMeaning.GUIDED):
            # GUIDED: this GCS only ever takes off in it, then the aircraft waits.
            return Flight(drone_id, (column(here, height, height),), holding=True)
        # Flying a plan with nothing left on record, or not known: going home.
        return Flight(drone_id, way_home(here, height, height, base, rtl))

    async def _add_relook(
        self, session: AsyncSession, mission_id: uuid.UUID, task: MissionTask, drone_id: str,
        state: Any, items: list[MissionItemSpec], segments: list[dict[str, Any]],
    ) -> str | None:
        """Append the verification pattern for a re-look (E4). Returns a refusal."""
        from geoalchemy2.shape import to_shape

        survivor = await self._reload_survivor(session, task.survivor_id)
        if survivor is None or survivor.state is not SurvivorState.VALIDATING:
            return "the survivor no longer needs a re-look"
        mission = await session.get(Mission, mission_id)
        point = to_shape(survivor.location)
        geometry = self._relook.geometry
        pattern = verification_pattern(float(point.y), float(point.x),
                                       survivor.location_accuracy_m, self._relook_limit_m,
                                       geometry)
        altitude = pattern_altitude_m(mission.search_altitude_m if mission else None,
                                      pattern.poor_fix, geometry)
        if altitude is None:
            return "the mission has no search altitude; no re-look altitude is invented"
        refused = await self._fence_refusal(mission_id, pattern.points, altitude)
        if refused:
            return refused
        await self._relook_apart(session, mission, task, survivor, drone_id, state, altitude,
                                 pattern.points[0], pattern.half_side_m * math.sqrt(2.0))
        segments.append({"task_id": str(task.id), "kind": str(TaskType.VERIFY_DETECTION),
                         "survivor_id": str(survivor.id), "drone_id": drone_id,
                         "start": len(items), "end": len(items) + len(pattern.points),
                         "offset": 0, "total": len(pattern.points), "altitude_m": altitude,
                         "target": {"latitude": float(point.y), "longitude": float(point.x)},
                         "half_side_m": round(pattern.half_side_m, 1),
                         "poor_fix": pattern.poor_fix})
        for lat, lon in pattern.points:
            items.append(MissionItemSpec(latitude=lat, longitude=lon,
                                         relative_altitude_m=altitude,
                                         speed_mps=pattern.speed_mps,
                                         acceptance_radius_m=pattern.acceptance_radius_m))
        return None

    async def _search_apart(
        self, session: AsyncSession, mission_id: uuid.UUID, drone_id: str, state: Any,
        items: list[MissionItemSpec], task_id: uuid.UUID,
    ) -> None:
        """A scout's new search plan -- its climb from the pad if on the
        ground, then every leg -- must stay apart from what every other
        aircraft may occupy (deliveries' whole flights included, their return
        home too). Otherwise it waits, as a delivery does. Its own return home
        is not compared: every return ends in the same 3.7 m launch area,
        where only the order of landings could keep aircraft apart (Stage 1A:
        a flight-team decision); the launch area keeps launches out of it."""
        mission = await session.get(Mission, mission_id)
        if mission is None:
            return
        others = await self._other_flights(session, mission, drone_id)
        if not others:
            return
        position = state.position.value
        airborne = state.in_air.value is True
        if position is None or (airborne and position.relative_altitude_m is None):
            raise _SeparationWait(task_id, "search plan", drone_id,
                                  "its own position or height is unknown")
        here = (position.latitude, position.longitude)
        height = position.relative_altitude_m if airborne else 0.0
        legs: list[Leg] = []
        first = items[0]
        if not airborne:
            legs.append(column(here, 0.0, first.relative_altitude_m))
            height = first.relative_altitude_m
        at = here
        for item in items:
            to = (item.latitude, item.longitude)
            legs.append(Leg(at, to, min(height, item.relative_altitude_m),
                            max(height, item.relative_altitude_m)))
            at, height = to, item.relative_altitude_m
        cfg = self._delivery_flight
        found = first_conflict(Flight(drone_id, tuple(legs)), others,
                               horizontal_m=cfg.horizontal_separation_m,
                               vertical_m=cfg.vertical_separation_m)
        if found is not None:
            raise _SeparationWait(task_id, "search plan", *found)

    async def _relook_apart(
        self, session: AsyncSession, mission: Mission, task: MissionTask, survivor: Survivor,
        drone_id: str, state: Any, altitude: float, target: tuple[float, float], radius: float,
    ) -> None:
        """A re-look may fly lower than the search and could meet a delivery,
        or cross a scout's remaining search legs at the same altitude. Its
        altitude is chosen for the camera, so it waits instead. Stage 1A: it
        is checked against every other aircraft (it was against deliveries
        only)."""
        deliveries = await self._other_flights(session, mission, drone_id)
        if not deliveries:
            return
        label = _relook_label(task)
        position, home = state.position.value, state.home.value
        airborne = state.in_air.value is True
        if position is None or home is None or (airborne
                                                and position.relative_altitude_m is None):
            raise _SeparationWait(task.id, label, drone_id, "its own position or home is unknown")
        mine = Flight(drone_id, there_and_back(
            (position.latitude, position.longitude),
            position.relative_altitude_m if airborne else 0.0, target, altitude, altitude,
            (home.latitude, home.longitude), return_settings(state.autopilot_config),
            level_first=not airborne, radius_m=radius))
        cfg = self._delivery_flight
        found = first_conflict(mine, deliveries, horizontal_m=cfg.horizontal_separation_m,
                               vertical_m=cfg.vertical_separation_m)
        if found is not None:
            raise _SeparationWait(task.id, label, *found)

    async def _dispatch_failed(
        self, session: AsyncSession, mission_id: uuid.UUID, task_ids: list[uuid.UUID],
        reason: str, summary: OrchestrationSummary,
    ) -> None:
        """Refused before anything flew: block the work (released from the
        aircraft, retried after the cooldown, bounded by the retry limit)."""
        for task_id in task_ids:
            task = await self._reload_task(session, task_id)
            sector = await self._reload_sector(session, task.sector_id)
            code = sector.sector_code if sector is not None else None
            block = f"{DISPATCH_PREFIX}: {reason}"[:250]

            async def body(t: MissionTask = task, s: SearchSector | None = sector,
                           c: str | None = code, b: str = block) -> None:
                previous = dict((t.evidence or {}).get("dispatch") or {})
                await self._tasks.annotate(
                    session, t, "dispatch",
                    {**previous, "state": str(DispatchState.FAILED), "reason": reason[:250],
                     "at": self._clock().isoformat()}, reason=b)
                if t.state in TASK_COMMITTED_STATES:
                    await self._tasks.transition(session, t, TaskState.BLOCKED, reason=b,
                                                 sector_code=c)
                if s is not None and s.state is SectorState.ASSIGNED:
                    await self._search.release(session, s, b)
                if s is not None and s.state is SectorState.UNASSIGNED:
                    await self._search.block(session, s, SECTOR_BLOCK_PREFIX + b)
                await self._decide(session, mission_id, DecisionKind.TASK_BLOCKED,
                                   Outcome.BLOCKED, f"{c}: dispatch not sent: {reason}",
                                   sector_code=c, task_id=t.id,
                                   evidence={"code": DISPATCH_PREFIX})

            if await self._run_step(session, mission_id, f"dispatch refused {code}", body,
                                    summary, sector_code=code, task_id=task_id):
                summary.blocked.append(code or str(task_id))

    async def _dispatch_outcome(
        self, session: AsyncSession, mission_id: uuid.UUID, task_ids: list[uuid.UUID],
        state: DispatchState, detail: str, summary: OrchestrationSummary, drone_id: str,
    ) -> None:
        for task_id in task_ids:
            task = await self._reload_task(session, task_id)
            if task.state in TASK_TERMINAL_STATES:
                continue
            previous = dict((task.evidence or {}).get("dispatch") or {})
            sector = await self._reload_sector(session, task.sector_id)
            code = sector.sector_code if sector is not None else None

            async def body(t: MissionTask = task, p: dict[str, Any] = previous) -> None:
                await self._tasks.annotate(
                    session, t, "dispatch",
                    {**p, "state": str(state), "drone_id": drone_id, "detail": detail[:250],
                     "at": self._clock().isoformat()},
                    reason=f"dispatch {state}: {detail}")

            await self._run_step(session, mission_id, f"dispatch {state} {code}", body,
                                 summary, sector_code=code, task_id=task_id)
            if state in (DispatchState.UNCERTAIN, DispatchState.INCOMPLETE):
                await self._recovery_once(
                    session, mission_id, task_id, f"DISPATCH_{state}",
                    f"{code}: dispatch {state} ({detail}); the aircraft's actual plan is not "
                    "known -- Abort/Recall", summary, sector_code=code, drone_id=drone_id)

    async def _verify_dispatches(
        self, session: AsyncSession, mission: Mission, summary: OrchestrationSummary,
    ) -> None:
        """Durable dispatch verification (D4 remediation D-1, D-2, D-3).

        Uses only persisted facts -- the task's dispatch marker and the journal
        execution it names -- so a restart changes nothing:

        * SENDING (or a legacy SENT) whose execution is no longer active: the
          process stopped between checkpoints; resolved from the journal
          (COMPLETED -> ACKNOWLEDGED at the START step's acknowledgement;
          INTERRUPTED -> FAILED, nothing sent; STOPPED/FAILED -> FAILED or
          INCOMPLETE by the last phase sent; anything else -> UNCERTAIN).
          Nothing is ever re-sent.
        * ACKNOWLEDGED: VERIFIED only when the marker matches the journal
          (COMPLETED, same plan fingerprint and length) and telemetry that
          *arrived after the acknowledgement* shows the aircraft in PLAN mode
          on a plan of that length. An old plan's progress reported during the
          upload is therefore never evidence. TIMED_OUT counts from the
          acknowledgement, never from SENDING (a launch takes minutes).
        """
        for task in await self._open_tasks(session, mission.id):
            d = dict((task.evidence or {}).get("dispatch") or {})
            if d.get("state") in (DispatchState.SENDING, DispatchState.SENT):
                await self._resolve_unfinished_dispatch(session, mission, task, d, summary)
            elif d.get("state") == DispatchState.ACKNOWLEDGED:
                await self._check_acknowledged(session, mission, task, d, summary)

    async def _execution_for(self, session: AsyncSession, d: dict[str, Any]) -> Any | None:
        execution_id = _to_uuid(d.get("execution_id"))
        if self._journal is None or execution_id is None:
            return None
        return await self._journal.get(session, execution_id)

    async def _resolve_unfinished_dispatch(
        self, session: AsyncSession, mission: Mission, task: MissionTask, d: dict[str, Any],
        summary: OrchestrationSummary,
    ) -> None:
        execution = await self._execution_for(session, d)
        if execution is not None and execution.state in EXECUTION_ACTIVE_STATES:
            return  # still between checkpoints; the journal owns it
        drone_id = d.get("drone_id") or ""
        task_id = task.id
        sector = await self._reload_sector(session, task.sector_id)
        code = sector.sector_code if sector is not None else None
        state = execution.state if execution is not None else None
        if state is ExecutionState.COMPLETED:
            steps = await self._journal.steps(session, execution.id)
            start = next((s for s in reversed(steps) if s.phase == "DISPATCH_START"
                          and s.state is ExecutionStepState.ACKNOWLEDGED), None)
            at = (start.resolved_at if start is not None and start.resolved_at
                  else execution.state_changed_at)

            async def acknowledge(t: MissionTask = task, dd: dict[str, Any] = d) -> None:
                await self._tasks.annotate(
                    session, t, "dispatch",
                    {**dd, "state": str(DispatchState.ACKNOWLEDGED),
                     "acknowledged_at": at.isoformat(), "resolved_from": "journal"},
                    reason=f"{drone_id} acknowledged the plan start (from the journal)")

            await self._run_step(session, mission.id, f"dispatch resolved {code}",
                                 acknowledge, summary, sector_code=code, task_id=task_id)
            return
        if state is ExecutionState.INTERRUPTED:
            await self._dispatch_failed(session, mission.id, [task_id],
                                        "interrupted before any command was sent", summary)
            return
        if state in (ExecutionState.STOPPED, ExecutionState.FAILED):
            steps = await self._journal.steps(session, execution.id)
            sent = [s.phase for s in steps if s.state is not ExecutionStepState.NOT_SENT]
            if sent and sent[-1] in ("DISPATCH_UPLOAD", "DISPATCH_ARM", "DISARM"):
                await self._dispatch_failed(session, mission.id, [task_id],
                                            execution.detail or "plan not accepted", summary)
            else:
                await self._dispatch_outcome(session, mission.id, [task_id],
                                             DispatchState.INCOMPLETE,
                                             execution.detail or "dispatch incomplete",
                                             summary, drone_id)
            return
        detail = ("no journal record of the dispatch" if execution is None
                  else f"journal execution is {state}")
        await self._dispatch_outcome(session, mission.id, [task_id], DispatchState.UNCERTAIN,
                                     detail, summary, drone_id)

    async def _check_acknowledged(
        self, session: AsyncSession, mission: Mission, task: MissionTask, d: dict[str, Any],
        summary: OrchestrationSummary,
    ) -> None:
        drone_id = d.get("drone_id") or ""
        task_id = task.id
        sector = await self._reload_sector(session, task.sector_id)
        code = sector.sector_code if sector is not None else None
        if self._journal is not None:
            execution = await self._execution_for(session, d)
            ev = (execution.evidence or {}) if execution is not None else {}
            if (execution is None or execution.state is not ExecutionState.COMPLETED
                    or ev.get("plan_fingerprint") != d.get("plan_fingerprint")
                    or ev.get("plan_total") != d.get("plan_total")):
                await self._dispatch_outcome(
                    session, mission.id, [task_id], DispatchState.UNCERTAIN,
                    "dispatch record does not match the journal's acknowledged plan",
                    summary, drone_id)
                return
        progress = self._plan_progress(drone_id, d)
        if progress is not None:
            async def verify(t: MissionTask = task, s: SearchSector | None = sector,
                             dd: dict[str, Any] = d, drone: str = drone_id) -> None:
                for seg in dd.get("segments", []):
                    if not seg.get("sector_id"):
                        continue  # a re-look segment: no sector to mark
                    target = await self._reload_sector(session, uuid.UUID(seg["sector_id"]))
                    if target is None:
                        continue
                    await self._search.set_attributes(
                        session, target,
                        {"plan_segment": {**seg, "plan_total": dd.get("plan_total")}},
                        reason=f"{target.sector_code}: part of {drone}'s verified plan")
                await self._tasks.annotate(
                    session, t, "dispatch",
                    {**dd, "state": str(DispatchState.VERIFIED),
                     "verified_at": self._clock().isoformat()},
                    reason=f"{drone} seen flying the dispatched plan")
                if (t.state is TaskState.ASSIGNED and s is not None
                        and s.state is SectorState.ASSIGNED):
                    await self._search.mark_started(session, s, drone)
                    await self._tasks.transition(
                        session, t, TaskState.IN_PROGRESS, drone_id=drone,
                        sector_code=s.sector_code,
                        reason="aircraft seen flying the dispatched plan")
                    await self._decide(session, mission.id, DecisionKind.TASK_STARTED,
                                       Outcome.APPLIED,
                                       f"{s.sector_code}: dispatched plan being flown",
                                       drone_id=drone, sector_code=s.sector_code,
                                       task_id=t.id)
                segment = _segment_for(dd, t.id)
                if (t.task_type is TaskType.DELIVER_SURVIVOR_KIT
                        and t.state is TaskState.ASSIGNED and segment is not None
                        and progress.current >= int(segment["start"])):
                    await self._delivery_started(session, mission, t, drone, dd, progress)
                if (t.task_type is TaskType.VERIFY_DETECTION and t.state is TaskState.ASSIGNED
                        and segment is not None and progress.current >= int(segment["start"])):
                    await self._tasks.transition(
                        session, t, TaskState.IN_PROGRESS, drone_id=drone,
                        reason="aircraft seen flying the re-look pattern")
                    await self._decide(session, mission.id, DecisionKind.TASK_STARTED,
                                       Outcome.APPLIED, f"{_relook_label(t)}: re-look started",
                                       drone_id=drone, task_id=t.id)

            if await self._run_step(session, mission.id, f"verifying {code}", verify,
                                    summary, sector_code=code, task_id=task_id):
                summary.verified.append(code or str(task_id))
            return
        acknowledged = _parse_time(d.get("acknowledged_at"))
        if acknowledged is not None and self._clock() - acknowledged <= self._dispatch_timeout:
            return

        async def time_out(t: MissionTask = task, dd: dict[str, Any] = d) -> None:
            await self._tasks.annotate(
                session, t, "dispatch",
                {**dd, "state": str(DispatchState.TIMED_OUT),
                 "at": self._clock().isoformat()},
                reason="acknowledged plan not seen being flown in time")

        await self._run_step(session, mission.id, f"dispatch timeout {code}",
                             time_out, summary, sector_code=code, task_id=task_id)
        await self._recovery_once(
            session, mission.id, task_id, "DISPATCH_NOT_VERIFIED",
            f"{code}: {drone_id} acknowledged the plan but was not seen flying it within "
            f"{self._dispatch_timeout.total_seconds():.0f}s; its actual plan is not "
            "known -- Abort/Recall", summary, sector_code=code, drone_id=drone_id)

    async def _delivery_started(
        self, session: AsyncSession, mission: Mission, task: MissionTask, drone_id: str,
        dispatch: dict[str, Any], progress: Any,
    ) -> None:
        """Telemetry shows the aircraft inside the delivery part of its
        confirmed plan: the task is IN_PROGRESS, the record EN_ROUTE."""
        await self._tasks.transition(
            session, task, TaskState.IN_PROGRESS, drone_id=drone_id,
            reason="aircraft seen flying the delivery plan")
        if self.deliveries is not None and task.delivery_task_id is not None:
            await self.deliveries.advance_orchestrated(
                session, task.delivery_task_id, DeliveryState.EN_ROUTE,
                {"plan_fingerprint": dispatch.get("plan_fingerprint"),
                 "progress_current": progress.current})
        await self._decide(session, mission.id, DecisionKind.TASK_STARTED,
                           Outcome.APPLIED, f"{_delivery_label(task, None)}: on its way",
                           drone_id=drone_id, task_id=task.id)

    def _plan_progress(self, drone_id: str | None, d: dict[str, Any]) -> Any | None:
        """The aircraft's mission progress, only if it is evidence of the plan
        this marker names: received after the acknowledgement (``wall_at``),
        the same plan length, link up, PLAN mode. Otherwise None."""
        acknowledged = _parse_time(d.get("acknowledged_at"))
        if not drone_id or acknowledged is None:
            return None
        try:
            state = self._fleet.state(drone_id)
        except Exception:
            return None
        sample = state.mission_progress
        progress = sample.value
        if (progress is None or sample.wall_at is None or sample.wall_at <= acknowledged
                or progress.total != d.get("plan_total")
                or not 0 <= progress.current <= progress.total
                or not state.is_connected
                or meaning(state.flight_mode.value) is not ModeMeaning.PLAN):
            return None
        return progress

    async def _waypoints(self, session: AsyncSession, sector_id: uuid.UUID) -> list[Waypoint]:
        return list((await session.execute(
            select(Waypoint).where(Waypoint.sector_id == sector_id)
            .order_by(Waypoint.sequence))).scalars().all())

    # ------------------------------------------------------------- helpers
    async def _execution_active(self, session: AsyncSession, mission_id: uuid.UUID) -> bool:
        if self._journal is None:
            return False
        return await self._journal.active(session, mission_id) is not None

    async def _bound_lock_waits(self, session: AsyncSession) -> None:
        """A row held by another workflow must not stall the loop (finding 5):
        a lock wait longer than this fails the step, which is retried next pass."""
        bind = getattr(session, "bind", None)
        if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
            return
        await session.execute(text(f"SET LOCAL lock_timeout = '{self._lock_timeout_ms}ms'"))

    async def _let_operator_through(self, session: AsyncSession) -> None:
        """Before asking the mission manager for its lock: let go of the
        mission's row. An Abort or Recall takes that lock first and the row
        second; holding the row here would leave both waiting for ever, with
        nobody sent home. The manager locks the row again and checks that the
        mission is still searching."""
        await session.commit()
        await self._bound_lock_waits(session)

    async def _open_task_for_sector(
        self, session: AsyncSession, sector_id: uuid.UUID, *, lock: bool = True,
    ) -> MissionTask | None:
        stmt = (select(MissionTask).where(MissionTask.sector_id == sector_id,
                                          MissionTask.state.not_in(TASK_TERMINAL_STATES))
                .execution_options(populate_existing=True))
        if lock:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalars().first()

    async def _run_step(
        self, session: AsyncSession, mission_id: uuid.UUID, label: str,
        body: Callable[[], Awaitable[None]], summary: OrchestrationSummary,
        *, sector_code: str | None = None, task_id: uuid.UUID | None = None,
        recover: bool = True,
    ) -> bool:
        failure = await self._savepoint(session, body)
        if failure is None:
            return True
        await self._step_failed(session, mission_id, label, failure, summary,
                                sector_code=sector_code, task_id=task_id, recover=recover)
        return False

    async def _savepoint(
        self, session: AsyncSession, body: Callable[[], Awaitable[None]],
    ) -> Exception | None:
        """Run one step atomically: task and sector change together or not at all."""
        try:
            async with session.begin_nested():
                await body()
                await session.flush()
        except (GCSError, DBAPIError) as exc:
            return exc
        return None

    async def _step_failed(
        self, session: AsyncSession, mission_id: uuid.UUID, label: str, failure: Exception,
        summary: OrchestrationSummary, *, sector_code: str | None = None,
        task_id: uuid.UUID | None = None, recover: bool = True,
    ) -> None:
        """``recover``: the failure left work in a state only Abort/Recall can
        resolve. Otherwise (an allocation attempt) the task is simply retried
        next pass and the failure is recorded once per task, step and cause
        within a window -- never every pass (finding 6)."""
        message = getattr(failure, "message", None) or str(getattr(failure, "orig", failure))
        code = getattr(failure, "code", None) or type(failure).__name__
        summary.step_failures.append(f"{label}: {code}")
        logger.warning("orchestrator_step_rolled_back", mission_id=str(mission_id),
                       step=label, code=code, error=message)
        if task_id is not None and recover:
            await self._recovery_once(session, mission_id, task_id, str(code),
                                      f"{label} was rolled back: {message}", summary,
                                      sector_code=sector_code)
        elif task_id is not None:
            await self._decide_once(session, mission_id, DecisionKind.ALLOCATION_BLOCKED,
                                    Outcome.FAILED, f"{label} was rolled back: {message}",
                                    code=str(code), task_id=task_id, step=label,
                                    sector_code=sector_code,
                                    since=self._clock() - UNTASKED_FAILURE_WINDOW)
        else:
            # Once per step and cause in a window, not every pass.
            await self._decide_once(session, mission_id, DecisionKind.ALLOCATION_BLOCKED,
                                    Outcome.FAILED, f"{label} was rolled back: {message}",
                                    code=str(code), step=label, sector_code=sector_code,
                                    since=self._clock() - UNTASKED_FAILURE_WINDOW)

    async def _recovery_once(
        self, session: AsyncSession, mission_id: uuid.UUID, task_id: uuid.UUID, code: str,
        reason: str, summary: OrchestrationSummary | None, *, sector_code: str | None = None,
        drone_id: str | None = None,
    ) -> None:
        """Record MISSION_RECOVERY_REQUIRED once per task and cause (survives restarts)."""
        if await self._decide_once(session, mission_id, DecisionKind.MISSION_RECOVERY_REQUIRED,
                                   Outcome.BLOCKED, reason, code=code, task_id=task_id,
                                   sector_code=sector_code, drone_id=drone_id) \
                and summary is not None:
            summary.recovery.append(sector_code or str(task_id))

    async def _decide_once(
        self, session: AsyncSession, mission_id: uuid.UUID, kind: DecisionKind,
        outcome: Outcome, reason: str, *, code: str, task_id: uuid.UUID | None = None,
        step: str | None = None, since: datetime | None = None,
        drone_id: str | None = None, sector_code: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> bool:
        """Write a decision unless the same one (kind, code, task or step) was
        already written -- since ``since`` when given. The check reads the
        persisted log, so it holds across restarts. True when written."""
        decision = MissionEvent.data["decision"]
        conditions = [MissionEvent.mission_id == mission_id,
                      MissionEvent.event_type == DECISION_EVENT,
                      decision["kind"].astext == str(kind),
                      decision["evidence"]["code"].astext == code]
        if task_id is not None:
            conditions.append(decision["task_id"].astext == str(task_id))
        if step is not None:
            conditions.append(decision["evidence"]["step"].astext == step)
        if since is not None:
            conditions.append(MissionEvent.occurred_at >= since)
        existing = (await session.execute(
            select(func.count()).select_from(MissionEvent).where(*conditions))).scalar_one()
        if existing:
            return False
        extra: dict[str, Any] = {"code": code}
        if step is not None:
            extra["step"] = step
        await self._decide(session, mission_id, kind, outcome, reason, drone_id=drone_id,
                           sector_code=sector_code, task_id=task_id,
                           evidence={**(evidence or {}), **extra})
        return True

    async def _sync_fleet_pointers(self, session: AsyncSession, mission_id: uuid.UUID) -> None:
        """Make the in-memory 'which sector is this scout on' match the database.

        ``release`` clears a scout's pointer even when the scout has since been
        given another sector, and a rolled-back step may leave a pointer that
        no longer exists; the database is the truth.
        """
        rows = (await session.execute(select(SearchSector).where(
            SearchSector.mission_id == mission_id,
            SearchSector.state.in_((SectorState.ASSIGNED, SectorState.IN_PROGRESS)),
            SearchSector.assigned_drone_uuid.isnot(None)))).scalars().all()
        # Queued follow-on work is not what the aircraft is flying now.
        queued = set((await session.execute(select(MissionTask.sector_id).where(
            MissionTask.mission_id == mission_id,
            MissionTask.state == TaskState.QUEUED))).scalars().all())
        for sector in sorted(rows, key=lambda s: s.state is SectorState.IN_PROGRESS):
            if sector.id in queued:
                continue
            drone_id = self._fleet.drone_id_for_uuid(sector.assigned_drone_uuid)
            if drone_id and self._fleet.connection_manager.has(drone_id):
                self._fleet.assign_sector(drone_id, str(sector.id), sector.sector_code)

    async def _sectors(
        self, session: AsyncSession, mission_id: uuid.UUID, *, lock: bool = False,
    ) -> dict[uuid.UUID, SearchSector]:
        stmt = (select(SearchSector).where(SearchSector.mission_id == mission_id)
                .order_by(SearchSector.id))
        if lock:
            stmt = stmt.with_for_update()
        stmt = stmt.execution_options(populate_existing=True)
        rows = (await session.execute(stmt)).scalars().all()
        return {s.id: s for s in sorted(rows, key=lambda s: s.sector_code)}

    async def _routed_sector_ids(
        self, session: AsyncSession, mission_id: uuid.UUID,
    ) -> set[uuid.UUID]:
        rows = await session.execute(
            select(Waypoint.sector_id).join(SearchSector, SearchSector.id == Waypoint.sector_id)
            .where(SearchSector.mission_id == mission_id).distinct())
        return {r[0] for r in rows.all()}

    async def _open_tasks(
        self, session: AsyncSession, mission_id: uuid.UUID, *, lock: bool = False,
    ) -> list[MissionTask]:
        stmt = (select(MissionTask).where(MissionTask.mission_id == mission_id,
                                          MissionTask.state.not_in(TASK_TERMINAL_STATES))
                .order_by(MissionTask.id))
        if lock:
            stmt = stmt.with_for_update()
        stmt = stmt.execution_options(populate_existing=True)
        rows = list((await session.execute(stmt)).scalars().all())
        rows.sort(key=task_order_key)
        return rows

    async def _reload_task(self, session: AsyncSession, task_id: uuid.UUID) -> MissionTask:
        return (await session.execute(
            select(MissionTask).where(MissionTask.id == task_id)
            .execution_options(populate_existing=True))).scalars().one()

    async def _reload_sector(
        self, session: AsyncSession, sector_id: uuid.UUID | None,
    ) -> SearchSector | None:
        if sector_id is None:
            return None
        return (await session.execute(
            select(SearchSector).where(SearchSector.id == sector_id)
            .execution_options(populate_existing=True))).scalars().first()

    async def _decide(
        self, session: AsyncSession, mission_id: uuid.UUID, kind: DecisionKind,
        outcome: Outcome, reason: str, *, drone_id: str | None = None,
        sector_code: str | None = None, task_id: uuid.UUID | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        await record_decision(
            self._events, session, mission_id,
            Decision(kind=kind, outcome=outcome, reason=reason, drone_id=drone_id,
                     sector_code=sector_code, task_id=task_id, evidence=evidence or {}),
            provenance=self._provenance)


def _dispatch_state(task: MissionTask) -> str | None:
    return ((task.evidence or {}).get("dispatch") or {}).get("state")


def _delivery_label(task: MissionTask, survivor: Survivor | None) -> str:
    code = survivor.survivor_code if survivor is not None else None
    code = code or ((task.evidence or {}).get("delivery") or {}).get("task_code")
    return f"kit delivery to {code or task.survivor_id}"


def _launch_purpose(segments: list[dict[str, Any]]) -> str:
    """The launch's place in the launch-area queue, from what it flies first."""
    kind = (segments[0].get("kind") if segments else None)
    if kind == str(TaskType.DELIVER_SURVIVOR_KIT):
        return "DELIVERY"
    if kind == str(TaskType.VERIFY_DETECTION):
        return "RELOOK"
    return "SEARCH"


def _relook_label(task: MissionTask) -> str:
    code = ((task.evidence or {}).get("relook") or {}).get("survivor_code")
    return f"re-look {code or task.survivor_id}"


def _segment_for(dispatch: dict[str, Any], task_id: uuid.UUID) -> dict[str, Any] | None:
    return next((s for s in dispatch.get("segments") or []
                 if s.get("task_id") == str(task_id)), None)


def _heard_since(observed: Any, at: str | None) -> bool:
    """Has the aircraft been in contact after ``at`` (an ISO time)? Unknown
    is "no": a recorded clearance is not withdrawn on missing evidence."""
    if not isinstance(observed, dict) or not at:
        return False
    contact = observed.get("last_contact_at")
    if not contact:
        return False
    try:
        return datetime.fromisoformat(contact) > datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False


def _attempts_since_reopen(survivor: Survivor, tasks: list[MissionTask]) -> list[MissionTask]:
    """Re-look tasks that count against this survivor's attempts: all of them,
    or only those created after a new detection reopened it from LOST."""
    reopened = _parse_time((survivor.attributes or {}).get("reopened_at"))
    if reopened is None:
        return list(tasks)
    return [t for t in tasks
            if (created := _parse_time(((t.evidence or {}).get("relook") or {})
                                       .get("created_at"))) is not None
            and created >= reopened]


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _latlon(waypoint: Any) -> tuple[float, float]:
    from geoalchemy2.shape import to_shape

    point = to_shape(waypoint.position)
    return (float(point.y), float(point.x))


def _is_unique_violation(exc: Exception) -> bool:
    orig = getattr(exc, "orig", None)
    return type(exc).__name__ == "IntegrityError" or "UniqueViolation" in type(orig).__name__


def _to_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


__all__ = [
    "ALLOCATION_PREFIX",
    "BATTERY_TRIGGER",
    "DISPATCH_PREFIX",
    "DispatchState",
    "EnduranceVerdict",
    "predict_endurance",
    "STRUCTURAL_CODES",
    "WAIT_CODE",
    "AllocationAssessment",
    "AllocationVerdict",
    "FollowKind",
    "FollowStep",
    "MissionOrchestrator",
    "OrchestrationSummary",
    "OwnershipOutcome",
    "assess_allocation",
    "follow_sector",
]

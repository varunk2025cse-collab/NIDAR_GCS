"""Canonical state vocabularies for the whole backend.

Every state machine in the system draws its states from here so that the
database, the REST API and the WebSocket contract cannot drift apart.
"""

from __future__ import annotations

from enum import StrEnum


# ---------------------------------------------------------------------------
# Connection / telemetry
# ---------------------------------------------------------------------------
class ConnectionState(StrEnum):
    """Lifecycle of the link to one physical aircraft.

    CONNECTED is only ever entered after real MAVLink traffic has been
    observed and the identity has been verified -- never because a socket
    exists.
    """

    DISCOVERING = "DISCOVERING"
    CONNECTING = "CONNECTING"
    IDENTIFYING = "IDENTIFYING"
    CONNECTED = "CONNECTED"
    DEGRADED = "DEGRADED"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"


class TelemetryStatus(StrEnum):
    """Freshness of a single telemetry field."""

    FRESH = "FRESH"
    STALE = "STALE"
    NO_DATA = "NO_DATA"


# ---------------------------------------------------------------------------
# Mission
# ---------------------------------------------------------------------------
class MissionState(StrEnum):
    DRAFT = "DRAFT"
    READY = "READY"
    PRECHECK = "PRECHECK"
    ARMING = "ARMING"
    TAKEOFF = "TAKEOFF"
    SEARCHING = "SEARCHING"
    SURVIVOR_RESPONSE = "SURVIVOR_RESPONSE"
    DELIVERY = "DELIVERY"
    RTL = "RTL"
    COMPLETED = "COMPLETED"

    PAUSED = "PAUSED"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"
    PARTIAL_ABORT_FAILURE = "PARTIAL_ABORT_FAILURE"
    FAILED = "FAILED"
    EMERGENCY = "EMERGENCY"


MISSION_TERMINAL_STATES: frozenset[MissionState] = frozenset(
    {
        MissionState.COMPLETED,
        MissionState.ABORTED,
        MissionState.PARTIAL_ABORT_FAILURE,
        MissionState.FAILED,
    }
)

MISSION_ACTIVE_STATES: frozenset[MissionState] = frozenset(
    {
        MissionState.ARMING,
        MissionState.TAKEOFF,
        MissionState.SEARCHING,
        MissionState.SURVIVOR_RESPONSE,
        MissionState.DELIVERY,
        MissionState.RTL,
        MissionState.PAUSED,
        MissionState.EMERGENCY,
    }
)

#: Allowed mission transitions. Anything not listed is rejected.
MISSION_TRANSITIONS: dict[MissionState, frozenset[MissionState]] = {
    MissionState.DRAFT: frozenset({MissionState.READY, MissionState.FAILED}),
    MissionState.READY: frozenset({MissionState.DRAFT, MissionState.PRECHECK, MissionState.FAILED}),
    MissionState.PRECHECK: frozenset(
        {MissionState.READY, MissionState.ARMING, MissionState.FAILED, MissionState.ABORTING}
    ),
    MissionState.ARMING: frozenset(
        {
            MissionState.TAKEOFF,
            MissionState.ABORTING,
            MissionState.FAILED,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.TAKEOFF: frozenset(
        {
            MissionState.SEARCHING,
            MissionState.RTL,
            MissionState.ABORTING,
            MissionState.FAILED,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.SEARCHING: frozenset(
        {
            MissionState.SURVIVOR_RESPONSE,
            MissionState.DELIVERY,
            MissionState.PAUSED,
            MissionState.RTL,
            MissionState.ABORTING,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.SURVIVOR_RESPONSE: frozenset(
        {
            MissionState.SEARCHING,
            MissionState.DELIVERY,
            MissionState.PAUSED,
            MissionState.RTL,
            MissionState.ABORTING,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.DELIVERY: frozenset(
        {
            MissionState.SEARCHING,
            MissionState.SURVIVOR_RESPONSE,
            MissionState.PAUSED,
            MissionState.RTL,
            MissionState.ABORTING,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.PAUSED: frozenset(
        {
            MissionState.SEARCHING,
            MissionState.SURVIVOR_RESPONSE,
            MissionState.DELIVERY,
            MissionState.RTL,
            MissionState.ABORTING,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.RTL: frozenset(
        {
            MissionState.COMPLETED,
            MissionState.ABORTING,
            MissionState.FAILED,
            MissionState.EMERGENCY,
        }
    ),
    MissionState.EMERGENCY: frozenset(
        {MissionState.ABORTING, MissionState.RTL, MissionState.FAILED}
    ),
    MissionState.ABORTING: frozenset(
        {MissionState.ABORTED, MissionState.PARTIAL_ABORT_FAILURE, MissionState.FAILED}
    ),
    MissionState.COMPLETED: frozenset(),
    MissionState.ABORTED: frozenset(),
    MissionState.PARTIAL_ABORT_FAILURE: frozenset(),
    MissionState.FAILED: frozenset(),
}


# ---------------------------------------------------------------------------
# Search sectors
# ---------------------------------------------------------------------------
class SectorState(StrEnum):
    UNASSIGNED = "UNASSIGNED"
    ASSIGNED = "ASSIGNED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"
    ABORTED = "ABORTED"


SECTOR_TRANSITIONS: dict[SectorState, frozenset[SectorState]] = {
    SectorState.UNASSIGNED: frozenset({SectorState.ASSIGNED, SectorState.BLOCKED}),
    SectorState.ASSIGNED: frozenset(
        {
            SectorState.IN_PROGRESS,
            SectorState.UNASSIGNED,
            SectorState.BLOCKED,
            SectorState.ABORTED,
        }
    ),
    SectorState.IN_PROGRESS: frozenset(
        {
            SectorState.COMPLETED,
            SectorState.BLOCKED,
            SectorState.ABORTED,
            SectorState.UNASSIGNED,
        }
    ),
    SectorState.BLOCKED: frozenset({SectorState.UNASSIGNED, SectorState.ABORTED}),
    SectorState.COMPLETED: frozenset(),
    SectorState.ABORTED: frozenset({SectorState.UNASSIGNED}),
}


# ---------------------------------------------------------------------------
# Mission tasks (Stage D orchestrator)
#
# A task is one unit of work the orchestrator hands to an aircraft. Tasks sit
# *under* the mission state machine: they never change the mission state
# themselves, the orchestrator asks MissionManager.transition for that.
# ---------------------------------------------------------------------------
class TaskType(StrEnum):
    SEARCH_SECTOR = "SEARCH_SECTOR"
    VERIFY_DETECTION = "VERIFY_DETECTION"
    DELIVER_SURVIVOR_KIT = "DELIVER_SURVIVOR_KIT"
    RECOVER_AIRCRAFT = "RECOVER_AIRCRAFT"
    REASSIGN_TASK = "REASSIGN_TASK"


class TaskState(StrEnum):
    PENDING = "PENDING"
    ELIGIBILITY_CHECK = "ELIGIBILITY_CHECK"
    ASSIGNED = "ASSIGNED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    # The previous owner was removed; the work is kept and waits for a new one.
    REASSIGNED = "REASSIGNED"
    # Stage D4: committed through D2 as an aircraft's follow-on work, flown
    # after its active task in one combined plan. Not "held": the aircraft
    # holds at most one ASSIGNED/IN_PROGRESS task; QUEUED becomes ASSIGNED
    # only when the active task has ended.
    QUEUED = "QUEUED"


TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING: frozenset(
        {TaskState.ELIGIBILITY_CHECK, TaskState.BLOCKED, TaskState.CANCELLED}
    ),
    TaskState.ELIGIBILITY_CHECK: frozenset(
        {TaskState.ASSIGNED, TaskState.QUEUED, TaskState.PENDING, TaskState.BLOCKED,
         TaskState.CANCELLED}
    ),
    TaskState.QUEUED: frozenset(
        {TaskState.ASSIGNED, TaskState.REASSIGNED, TaskState.BLOCKED, TaskState.CANCELLED}
    ),
    TaskState.ASSIGNED: frozenset(
        {
            TaskState.IN_PROGRESS,
            TaskState.REASSIGNED,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.IN_PROGRESS: frozenset(
        {
            TaskState.COMPLETED,
            TaskState.REASSIGNED,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.REASSIGNED: frozenset(
        {
            TaskState.ELIGIBILITY_CHECK,
            TaskState.ASSIGNED,
            TaskState.QUEUED,
            TaskState.BLOCKED,
            TaskState.CANCELLED,
        }
    ),
    # Leaving BLOCKED or FAILED back to PENDING is a retry (counted, bounded).
    TaskState.BLOCKED: frozenset({TaskState.PENDING, TaskState.FAILED, TaskState.CANCELLED}),
    TaskState.FAILED: frozenset({TaskState.PENDING, TaskState.CANCELLED}),
    TaskState.COMPLETED: frozenset(),
    TaskState.CANCELLED: frozenset(),
}

class ExecutionState(StrEnum):
    """One authorised mission-start attempt (durable execution journal)."""

    PREPARED = "PREPARED"        # intent persisted, nothing sent yet
    DISPATCHING = "DISPATCHING"  # commands are being sent
    COMPLETED = "COMPLETED"      # every required acknowledgement persisted
    STOPPED = "STOPPED"          # stopped by a refusal; outcome fully known
    FAILED = "FAILED"            # a required step failed; outcome fully known
    UNCERTAIN = "UNCERTAIN"      # some outcome unknown: reconciliation required
    INTERRUPTED = "INTERRUPTED"  # process stopped mid-execution; never resumed


EXECUTION_ACTIVE_STATES: frozenset[ExecutionState] = frozenset(
    {ExecutionState.PREPARED, ExecutionState.DISPATCHING}
)


class ExecutionStepState(StrEnum):
    """One external command of an execution (outbox row)."""

    DISPATCHING = "DISPATCHING"    # intent persisted before the command is sent
    ACKNOWLEDGED = "ACKNOWLEDGED"  # the aircraft accepted / confirmed it
    REJECTED = "REJECTED"          # the aircraft refused it
    NOT_SENT = "NOT_SENT"          # refused before transmission (gate, preconditions)
    UNCERTAIN = "UNCERTAIN"        # may or may not have taken effect


TASK_TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.CANCELLED}
)
#: States in which an aircraft holds the task.
TASK_HOLDING_STATES: frozenset[TaskState] = frozenset(
    {TaskState.ASSIGNED, TaskState.IN_PROGRESS}
)
#: States in which an aircraft is committed to a task: held, or queued as its
#: follow-on work (Stage D4).
TASK_COMMITTED_STATES: frozenset[TaskState] = TASK_HOLDING_STATES | {TaskState.QUEUED}
#: Transitions that are a retry of earlier work.
TASK_RETRY_TRANSITIONS: frozenset[tuple[TaskState, TaskState]] = frozenset(
    {(TaskState.BLOCKED, TaskState.PENDING), (TaskState.FAILED, TaskState.PENDING)}
)

#: Sector coverage states that agree with each SEARCH_SECTOR task state.
#: SearchSector.state keeps meaning *coverage*; the task state means the
#: assignment lifecycle. A cancelled task leaves an untouched sector
#: UNASSIGNED (SECTOR_TRANSITIONS has no UNASSIGNED -> ABORTED).
SECTOR_STATES_FOR_TASK: dict[TaskState, frozenset[SectorState]] = {
    TaskState.PENDING: frozenset({SectorState.UNASSIGNED}),
    TaskState.ELIGIBILITY_CHECK: frozenset({SectorState.UNASSIGNED}),
    TaskState.REASSIGNED: frozenset({SectorState.UNASSIGNED}),
    TaskState.ASSIGNED: frozenset({SectorState.ASSIGNED}),
    TaskState.QUEUED: frozenset({SectorState.ASSIGNED}),
    TaskState.IN_PROGRESS: frozenset({SectorState.IN_PROGRESS}),
    TaskState.COMPLETED: frozenset({SectorState.COMPLETED}),
    TaskState.BLOCKED: frozenset({SectorState.BLOCKED}),
    TaskState.FAILED: frozenset({SectorState.BLOCKED}),
    TaskState.CANCELLED: frozenset({SectorState.ABORTED, SectorState.UNASSIGNED}),
}


# ---------------------------------------------------------------------------
# Survivors
# ---------------------------------------------------------------------------
class SurvivorState(StrEnum):
    DETECTED = "DETECTED"
    VALIDATING = "VALIDATING"
    CONFIRMED = "CONFIRMED"
    PENDING_DELIVERY = "PENDING_DELIVERY"
    ASSIGNED = "ASSIGNED"
    DELIVERY_IN_PROGRESS = "DELIVERY_IN_PROGRESS"
    DELIVERED = "DELIVERED"

    DUPLICATE = "DUPLICATE"
    REJECTED = "REJECTED"
    LOST = "LOST"
    CANCELLED = "CANCELLED"


SURVIVOR_TRANSITIONS: dict[SurvivorState, frozenset[SurvivorState]] = {
    SurvivorState.DETECTED: frozenset(
        {
            SurvivorState.VALIDATING,
            SurvivorState.CONFIRMED,
            SurvivorState.DUPLICATE,
            SurvivorState.REJECTED,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.VALIDATING: frozenset(
        {
            SurvivorState.CONFIRMED,
            SurvivorState.DUPLICATE,
            SurvivorState.REJECTED,
            SurvivorState.LOST,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.CONFIRMED: frozenset(
        {
            SurvivorState.PENDING_DELIVERY,
            SurvivorState.DUPLICATE,
            SurvivorState.LOST,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.PENDING_DELIVERY: frozenset(
        {
            SurvivorState.ASSIGNED,
            SurvivorState.CONFIRMED,
            SurvivorState.LOST,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.ASSIGNED: frozenset(
        {
            SurvivorState.DELIVERY_IN_PROGRESS,
            SurvivorState.PENDING_DELIVERY,
            SurvivorState.LOST,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.DELIVERY_IN_PROGRESS: frozenset(
        {
            SurvivorState.DELIVERED,
            SurvivorState.PENDING_DELIVERY,
            SurvivorState.LOST,
            SurvivorState.CANCELLED,
        }
    ),
    SurvivorState.DELIVERED: frozenset(),
    SurvivorState.DUPLICATE: frozenset({SurvivorState.DETECTED}),
    SurvivorState.REJECTED: frozenset({SurvivorState.DETECTED}),
    SurvivorState.LOST: frozenset({SurvivorState.DETECTED, SurvivorState.CONFIRMED}),
    SurvivorState.CANCELLED: frozenset(),
}


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
class DeliveryState(StrEnum):
    PENDING = "PENDING"
    ASSIGNED = "ASSIGNED"
    ROUTE_PLANNED = "ROUTE_PLANNED"
    EN_ROUTE = "EN_ROUTE"
    AT_TARGET = "AT_TARGET"
    DELIVERY_INITIATED = "DELIVERY_INITIATED"
    DELIVERED = "DELIVERED"
    RETURNING = "RETURNING"

    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


DELIVERY_TRANSITIONS: dict[DeliveryState, frozenset[DeliveryState]] = {
    DeliveryState.PENDING: frozenset(
        {DeliveryState.ASSIGNED, DeliveryState.CANCELLED, DeliveryState.FAILED}
    ),
    DeliveryState.ASSIGNED: frozenset(
        {DeliveryState.ROUTE_PLANNED, DeliveryState.CANCELLED, DeliveryState.FAILED}
    ),
    DeliveryState.ROUTE_PLANNED: frozenset(
        {DeliveryState.EN_ROUTE, DeliveryState.CANCELLED, DeliveryState.FAILED}
    ),
    DeliveryState.EN_ROUTE: frozenset(
        {DeliveryState.AT_TARGET, DeliveryState.CANCELLED, DeliveryState.FAILED}
    ),
    DeliveryState.AT_TARGET: frozenset(
        {DeliveryState.DELIVERY_INITIATED, DeliveryState.CANCELLED, DeliveryState.FAILED}
    ),
    DeliveryState.DELIVERY_INITIATED: frozenset(
        {DeliveryState.DELIVERED, DeliveryState.FAILED, DeliveryState.CANCELLED}
    ),
    DeliveryState.DELIVERED: frozenset({DeliveryState.RETURNING}),
    DeliveryState.RETURNING: frozenset({DeliveryState.FAILED}),
    DeliveryState.FAILED: frozenset(),
    DeliveryState.CANCELLED: frozenset(),
}

DELIVERY_ACTIVE_STATES: frozenset[DeliveryState] = frozenset(
    {
        DeliveryState.ASSIGNED,
        DeliveryState.ROUTE_PLANNED,
        DeliveryState.EN_ROUTE,
        DeliveryState.AT_TARGET,
        DeliveryState.DELIVERY_INITIATED,
        DeliveryState.RETURNING,
    }
)


class DeliveryConfirmationSource(StrEnum):
    PAYLOAD_MECHANISM = "PAYLOAD_MECHANISM"
    COMPANION_COMPUTER = "COMPANION_COMPUTER"
    OPERATOR = "OPERATOR"
    SENSOR = "SENSOR"
    #: Stage F4: the autopilot accepted the release, and fresh telemetry showed
    #: the aircraft at the drop point. Nothing sensed the kit itself.
    RELEASE_TELEMETRY = "RELEASE_TELEMETRY"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
class CommandType(StrEnum):
    ARM = "ARM"
    DISARM = "DISARM"
    TAKEOFF = "TAKEOFF"
    LAND = "LAND"
    RTL = "RTL"
    HOLD = "HOLD"
    PAUSE_MISSION = "PAUSE_MISSION"
    RESUME_MISSION = "RESUME_MISSION"
    UPLOAD_MISSION = "UPLOAD_MISSION"
    START_MISSION = "START_MISSION"
    CLEAR_MISSION = "CLEAR_MISSION"
    GOTO = "GOTO"
    UPLOAD_GEOFENCE = "UPLOAD_GEOFENCE"
    CLEAR_GEOFENCE = "CLEAR_GEOFENCE"
    RELEASE_PAYLOAD = "RELEASE_PAYLOAD"


class CommandState(StrEnum):
    """Lifecycle of a single command aimed at a physical aircraft.

    ``SENT_TO_AUTOPILOT`` means the bytes left the GCS transport. It never
    means the aircraft did anything. Only ``COMPLETED`` -- which requires an
    observed state change -- means the aircraft acted.

    ``SENT_TO_AUTOPILOT`` was stored as ``SENT_TO_PX4`` before 2026-11-25.
    Historical rows keep that text; it is read back as ``SENT_TO_AUTOPILOT``
    (see :data:`LEGACY_COMMAND_STATE_NAMES` and ``CommandStateColumn``), and
    ``CommandState("SENT_TO_PX4")`` still resolves.
    """

    REQUESTED = "COMMAND_REQUESTED"
    SENT_TO_MAVSDK = "SENT_TO_MAVSDK"
    SENT_TO_AUTOPILOT = "SENT_TO_AUTOPILOT"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    STATE_CHANGED = "STATE_CHANGED"
    COMPLETED = "COMPLETED"

    TIMEOUT = "TIMEOUT"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


#: Stored names from earlier releases -> current member names.
LEGACY_COMMAND_STATE_NAMES: dict[str, str] = {"SENT_TO_PX4": "SENT_TO_AUTOPILOT"}


def _command_state_missing(cls: type[CommandState], value: object) -> CommandState | None:
    if isinstance(value, str) and value in LEGACY_COMMAND_STATE_NAMES:
        return cls[LEGACY_COMMAND_STATE_NAMES[value]]
    return None


CommandState._missing_ = classmethod(_command_state_missing)  # type: ignore[assignment,method-assign]


COMMAND_TERMINAL_STATES: frozenset[CommandState] = frozenset(
    {
        CommandState.COMPLETED,
        CommandState.TIMEOUT,
        CommandState.REJECTED,
        CommandState.FAILED,
        CommandState.UNKNOWN,
    }
)


# ---------------------------------------------------------------------------
# Alerts / health
# ---------------------------------------------------------------------------
class AlertSeverity(StrEnum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"
    EMERGENCY = "EMERGENCY"


class AlertCategory(StrEnum):
    BATTERY = "BATTERY"
    GPS = "GPS"
    CONNECTION = "CONNECTION"
    TELEMETRY_FRESHNESS = "TELEMETRY_FRESHNESS"
    GEOFENCE = "GEOFENCE"
    MISSION_TIMEOUT = "MISSION_TIMEOUT"
    FLIGHT_MODE = "FLIGHT_MODE"
    HEALTH = "HEALTH"
    MISSION_DEVIATION = "MISSION_DEVIATION"
    DELIVERY = "DELIVERY"
    SURVIVOR = "SURVIVOR"
    SYSTEM = "SYSTEM"
    COMMAND = "COMMAND"


class ComponentStatus(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class OperatorRole(StrEnum):
    ADMIN = "ADMIN"
    OPERATOR = "OPERATOR"
    VIEWER = "VIEWER"


class DetectionSource(StrEnum):
    ONBOARD_AI = "ONBOARD_AI"
    OPERATOR = "OPERATOR"
    EXTERNAL = "EXTERNAL"


class GeofenceType(StrEnum):
    INCLUSION = "INCLUSION"
    EXCLUSION = "EXCLUSION"


class GeofenceStatus(StrEnum):
    INSIDE = "INSIDE"
    NEAR_BOUNDARY = "NEAR_BOUNDARY"
    BREACHED = "BREACHED"
    UNKNOWN = "UNKNOWN"


class CheckStatus(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"

"""Aircraft eligibility for orchestrator tasks (Stage D, phase D2).

Answers one question: **may this aircraft perform this task, right now?**
It does not choose between aircraft (app/services/assignment.py does), it
never changes a task's state (app/services/task_service.py does) and it never
reaches an aircraft.

The evaluation is a pure function of three frozen inputs:

* :class:`TaskFacts`     -- the task as stored (type, state, mission, target);
* :class:`AircraftFacts` -- decision-time evidence about one aircraft, read
  from the authoritative sources by app/services/eligibility_facts.py;
* :class:`EligibilityPolicy` -- thresholds taken from existing configuration
  (``settings.safety`` and the energy model); nothing is invented here.

Identical inputs give an identical result, so every decision can be replayed.

Evidence rules
--------------
* Missing or stale evidence is UNKNOWN, and UNKNOWN blocks. A missing battery
  is never 100 %, a missing position is never zero distance, an unverified
  identity is never verified.
* Each check produces a :class:`Reason` with a stable code. FAIL and UNKNOWN
  reasons are blockers; PASS and INFO are not.
* Capability comes from configuration (the approved D0 decision): the
  configured role and payload capacity, labelled with their source, plus an
  enabled imaging camera configured for that aircraft. Names and callsigns
  are never read.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.core.config import DroneRole
from app.core.enums import (
    TASK_HOLDING_STATES,
    TASK_TERMINAL_STATES,
    AlertSeverity,
    ConnectionState,
    GeofenceStatus,
    TaskState,
    TaskType,
    TelemetryStatus,
)

POLICY_VERSION = "D4-eligibility-1"

#: Reassignment-tracker states (app/services/scout_availability.py) in which
#: an aircraft takes no new work. SUSPECTED_FAILURE is not confirmed, so it is
#: UNKNOWN rather than FAIL; both block.
AVAILABILITY_OUT_OF_SERVICE = frozenset({"UNAVAILABLE", "REASSIGNMENT_PENDING", "REASSIGNED"})
AVAILABILITY_UNSETTLED = frozenset({"SUSPECTED_FAILURE", "DEGRADED", "RECOVERED"})


class CommitmentStatus(StrEnum):
    """How an aircraft's open commitments relate to the evaluated task."""

    FREE = "FREE"                    # no other open task
    FOLLOW_ON = "FOLLOW_ON"          # may take it as queued follow-on work (D4)
    QUEUE_FULL = "QUEUE_FULL"        # follow-on allowed, but its queue is full
    COMMITTED = "COMMITTED"          # holds other work; no follow-on possible
    OTHER_MISSION = "OTHER_MISSION"  # holds work in another mission


# ---------------------------------------------------------------------------
# vocabulary
# ---------------------------------------------------------------------------
class Capability(StrEnum):
    SEARCH = "SEARCH"
    DELIVERY = "DELIVERY"


class LogicalRole(StrEnum):
    """Current, capability-derived suitability. Never stored, never by name."""

    SEARCH = "SEARCH"
    DELIVERY = "DELIVERY"
    SEARCH_AND_DELIVERY = "SEARCH_AND_DELIVERY"
    NONE = "NONE"


class ReasonStatus(StrEnum):
    PASS = "PASS"
    INFO = "INFO"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


BLOCKING = frozenset({ReasonStatus.FAIL, ReasonStatus.UNKNOWN})

#: Cameras that can see a person. DEPTH/OTHER are not search sensors.
IMAGING_KINDS = frozenset({"VISIBLE", "THERMAL"})

#: Which capability each task type needs. RECOVER_AIRCRAFT needs none (the
#: aircraft recovers itself); REASSIGN_TASK is orchestrator bookkeeping and is
#: never held by an aircraft -- the replacement is chosen for the parent task.
REQUIRED_CAPABILITY: dict[TaskType, Capability | None] = {
    TaskType.SEARCH_SECTOR: Capability.SEARCH,
    TaskType.VERIFY_DETECTION: Capability.SEARCH,
    TaskType.DELIVER_SURVIVOR_KIT: Capability.DELIVERY,
    TaskType.RECOVER_AIRCRAFT: None,
    TaskType.REASSIGN_TASK: None,
}
AIRCRAFT_ASSIGNABLE = frozenset(t for t in TaskType if t is not TaskType.REASSIGN_TASK)

#: Task states in which an eligibility evaluation means something.
EVALUABLE_STATES = frozenset(TaskState) - TASK_TERMINAL_STATES


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    status: ReasonStatus
    message: str
    check: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "status": str(self.status), "message": self.message,
                "check": self.check}


# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CameraFact:
    kind: str
    enabled: bool
    detector: bool  # the onboard detector draws on this feed (ai_overlay)


@dataclass(frozen=True, slots=True)
class CommitmentFact:
    """An open task this aircraft holds or has queued (from ``mission_tasks``)."""

    task_id: uuid.UUID
    mission_id: uuid.UUID
    task_type: TaskType
    state: TaskState


@dataclass(frozen=True, slots=True)
class AircraftFacts:
    drone_id: str
    #: Registry id resolved from configuration (FleetManager.drone_uuid).
    drone_uuid: uuid.UUID | None
    #: ``drones.id`` of the row whose drone_id matches; must equal drone_uuid.
    record_uuid: uuid.UUID | None
    configured: bool
    enabled: bool | None
    declared_role: DroneRole
    payload_capacity_g: int | None
    cameras: tuple[CameraFact, ...]
    #: Active ``mission_drones`` membership in the evaluated mission.
    member_of_mission: bool
    #: Other missions this aircraft is an active member of.
    other_missions: tuple[uuid.UUID, ...]
    connection_state: ConnectionState
    identity_status: str
    identity_verified: bool
    battery_pct: float | None
    battery_status: TelemetryStatus
    battery_age_s: float | None
    position: tuple[float, float] | None
    position_status: TelemetryStatus
    position_age_s: float | None
    home: tuple[float, float] | None
    in_air: bool | None
    in_air_status: TelemetryStatus
    health_ok: bool | None
    health_status: TelemetryStatus
    health_failing: tuple[str, ...]
    geofence_status: GeofenceStatus
    #: (code, severity) of the safety engine's active alerts for this aircraft.
    safety_alerts: tuple[tuple[str, AlertSeverity], ...]
    busy_with_command: str | None
    commitments: tuple[CommitmentFact, ...]
    #: Reassignment-tracker availability; None = no tracker wired (no claim).
    availability: str | None = None
    #: Stage D4 follow-on costing: length of the route the aircraft is still
    #: committed to fly (position -> rest of its active sector, then any queued
    #: work), and where that route ends. None = not known (never zero).
    committed_route_m: float | None = None
    committed_end: tuple[float, float] | None = None


@dataclass(frozen=True, slots=True)
class TaskFacts:
    task_id: uuid.UUID
    mission_id: uuid.UUID
    task_type: TaskType
    state: TaskState
    assigned_drone_uuid: uuid.UUID | None = None
    subject_drone_uuid: uuid.UUID | None = None
    #: Where the aircraft must go first (route start, survivor location).
    target: tuple[float, float] | None = None
    #: Where the work ends, for the return leg (last waypoint; = target if a point).
    work_end: tuple[float, float] | None = None
    #: Length of the work itself (a sector's route), metres.
    work_distance_m: float | None = None
    #: Mass of the survivor kit (Stage F). None = compatibility cannot be checked.
    payload_mass_g: int | None = None
    #: Evidence that a kit is loaded on this aircraft (Stage F). No source exists
    #: in this build, so delivery is honestly blocked until one does.
    payload_loaded_by_drone: tuple[uuid.UUID, ...] = ()
    #: Stage D4: the mission is in flight, so an aircraft flying its own task
    #: may take this one as queued follow-on work.
    allow_follow_on: bool = False
    #: Aircraft that lost or handed off this work: never silently given back.
    released_by: tuple[uuid.UUID, ...] = ()
    #: Slowest planned speed on the work's route; None = unknown.
    work_speed_mps: float | None = None
    #: Mission time still available (max duration - elapsed); None = unknown.
    mission_time_left_s: float | None = None


@dataclass(frozen=True, slots=True)
class EligibilityPolicy:
    """Existing thresholds (``settings.safety`` + energy model), not new ones."""

    battery_critical_pct: float
    battery_min_for_takeoff_pct: float
    battery_min_for_delivery_pct: float
    battery_reserve_pct: float
    allow_uncalibrated_delivery: bool
    energy_calibrated: bool
    energy_pct_per_km: float
    energy_environmental_factor: float
    energy_safety_margin_factor: float
    energy_reserve_pct: float
    energy_takeoff_landing_pct: float
    energy_payload_factor: float = 1.0
    energy_hover_pct: float = 0.0
    #: Follow-on tasks an aircraft may have queued behind its active task.
    max_queued_per_aircraft: int = 1
    version: str = POLICY_VERSION

    @classmethod
    def from_settings(cls, settings: Any, energy: Any) -> EligibilityPolicy:
        s = settings.safety
        return cls(
            battery_critical_pct=s.battery_critical_pct,
            battery_min_for_takeoff_pct=s.battery_min_for_takeoff_pct,
            battery_min_for_delivery_pct=s.battery_min_for_delivery_pct,
            battery_reserve_pct=s.battery_reserve_pct,
            allow_uncalibrated_delivery=s.allow_uncalibrated_delivery,
            energy_calibrated=bool(energy.is_calibrated),
            energy_pct_per_km=energy.battery_pct_per_km,
            energy_environmental_factor=energy.environmental_factor,
            energy_safety_margin_factor=energy.safety_margin_factor,
            energy_reserve_pct=energy.reserve_pct,
            energy_takeoff_landing_pct=energy.takeoff_landing_overhead_pct,
            energy_payload_factor=energy.payload_factor,
            energy_hover_pct=(energy.hover_time_s / 60.0) * energy.battery_pct_per_minute_hover,
        )

    @property
    def reserve_pct(self) -> float:
        return max(self.battery_reserve_pct, self.energy_reserve_pct)


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class AircraftEligibility:
    eligible: bool
    aircraft_id: str
    drone_uuid: uuid.UUID | None
    mission_id: uuid.UUID
    task_id: uuid.UUID
    task_type: TaskType
    reasons: tuple[Reason, ...]
    blockers: tuple[str, ...]
    capabilities: dict[str, str]
    role: LogicalRole
    evidence: dict[str, Any]
    evaluated_at: datetime
    policy_version: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "aircraft_id": self.aircraft_id,
            "drone_uuid": str(self.drone_uuid) if self.drone_uuid else None,
            "mission_id": str(self.mission_id),
            "task_id": str(self.task_id),
            "task_type": str(self.task_type),
            "reasons": [r.as_dict() for r in self.reasons],
            "blockers": list(self.blockers),
            "capabilities": dict(self.capabilities),
            "role": str(self.role),
            "evidence": self.evidence,
            "evaluated_at": self.evaluated_at.isoformat(),
            "policy_version": self.policy_version,
        }


# ---------------------------------------------------------------------------
# capability and role
# ---------------------------------------------------------------------------
def derive_capabilities(a: AircraftFacts) -> dict[Capability, str]:
    """Capabilities with the configuration source that supports each one.

    SEARCH  -- an enabled imaging camera configured for this aircraft, and
               either the onboard detector uses it, or the configured role is
               SCOUT.
    DELIVERY -- a configured payload capacity above zero.
    Name, callsign and drone_id never contribute.
    """
    caps: dict[Capability, str] = {}
    imaging = [c for c in a.cameras if c.enabled and c.kind in IMAGING_KINDS]
    if any(c.detector for c in imaging):
        caps[Capability.SEARCH] = "camera_with_onboard_detector"
    elif imaging and a.declared_role is DroneRole.SCOUT:
        caps[Capability.SEARCH] = "configured_role+imaging_camera"
    if a.payload_capacity_g is not None and a.payload_capacity_g > 0:
        caps[Capability.DELIVERY] = "configured_payload_capacity_g"
    return caps


def derive_role(capabilities: dict[Capability, str] | set[Capability]) -> LogicalRole:
    search = Capability.SEARCH in capabilities
    delivery = Capability.DELIVERY in capabilities
    if search and delivery:
        return LogicalRole.SEARCH_AND_DELIVERY
    if search:
        return LogicalRole.SEARCH
    if delivery:
        return LogicalRole.DELIVERY
    return LogicalRole.NONE


# ---------------------------------------------------------------------------
# geometry helper (no zero for missing: callers pass only known points)
# ---------------------------------------------------------------------------
def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between (lat, lon) points, metres."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6_371_000.0 * math.asin(min(1.0, math.sqrt(h)))


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------
class _Checks:
    def __init__(self) -> None:
        self.reasons: list[Reason] = []

    def add(self, check: str, code: str, status: ReasonStatus, message: str) -> None:
        self.reasons.append(Reason(code=code, status=status, message=message, check=check))

    def blocked(self) -> bool:
        return any(r.status in BLOCKING for r in self.reasons)


def evaluate_eligibility(
    task: TaskFacts,
    aircraft: AircraftFacts,
    policy: EligibilityPolicy,
    *,
    mission_id: uuid.UUID,
    evaluated_at: datetime,
) -> AircraftEligibility:
    c = _Checks()
    caps = derive_capabilities(aircraft)
    role = derive_role(caps)
    recovery = task.task_type is TaskType.RECOVER_AIRCRAFT

    status = commitment_status(task, aircraft, policy)
    follow_on = status is CommitmentStatus.FOLLOW_ON

    _check_task(c, task, mission_id)
    _check_identity(c, aircraft)
    _check_membership(c, aircraft)
    _check_link(c, aircraft)
    if recovery:
        _check_recovery_subject(c, task, aircraft)
    else:
        _check_availability(c, aircraft)
        _check_released(c, task, aircraft)
        _check_capability(c, task, aircraft, caps)
        _check_telemetry(c, aircraft)
        _check_health(c, aircraft)
        _check_safety(c, aircraft)
        _check_battery(c, task, aircraft, policy, follow_on=follow_on)
        if follow_on:
            _check_queue_time(c, task, aircraft)
    _check_commitments(c, task, aircraft, status)

    blockers = tuple(dict.fromkeys(r.code for r in c.reasons if r.status in BLOCKING))
    evidence = {
        "connection_state": str(aircraft.connection_state),
        "identity_status": aircraft.identity_status,
        "member_of_mission": aircraft.member_of_mission,
        "battery_pct": aircraft.battery_pct,
        "battery_status": str(aircraft.battery_status),
        "battery_age_s": aircraft.battery_age_s,
        "position_status": str(aircraft.position_status),
        "position_age_s": aircraft.position_age_s,
        "in_air": aircraft.in_air,
        "geofence_status": str(aircraft.geofence_status),
        "energy_model_calibrated": policy.energy_calibrated,
        "open_commitments": [str(x.task_id) for x in aircraft.commitments],
        "commitment_status": str(status),
        "availability": aircraft.availability,
        "committed_route_m": (round(aircraft.committed_route_m, 1)
                              if aircraft.committed_route_m is not None else None),
    }
    return AircraftEligibility(
        eligible=not blockers,
        aircraft_id=aircraft.drone_id,
        drone_uuid=aircraft.drone_uuid,
        mission_id=mission_id,
        task_id=task.task_id,
        task_type=task.task_type,
        reasons=tuple(c.reasons),
        blockers=blockers,
        capabilities={str(k): v for k, v in sorted(caps.items())},
        role=role,
        evidence=evidence,
        evaluated_at=evaluated_at,
        policy_version=policy.version,
    )


def _check_task(c: _Checks, task: TaskFacts, mission_id: uuid.UUID) -> None:
    if task.mission_id != mission_id:
        c.add("task", "TASK_MISSION_MISMATCH", ReasonStatus.FAIL,
              "The task belongs to another mission")
    if task.state not in EVALUABLE_STATES:
        c.add("task", "TASK_CLOSED", ReasonStatus.FAIL, f"The task is {task.state}")
    if task.task_type is TaskType.SEARCH_SECTOR and task.target is None:
        c.add("task", "SEARCH_ROUTE_MISSING", ReasonStatus.FAIL,
              "The sector has no generated route, so there is no valid search to fly")
    if task.task_type not in AIRCRAFT_ASSIGNABLE:
        c.add("task", "TASK_NOT_AIRCRAFT_ASSIGNABLE", ReasonStatus.FAIL,
              "REASSIGN_TASK is orchestrator bookkeeping; the replacement is chosen "
              "for the parent task")


def _check_identity(c: _Checks, a: AircraftFacts) -> None:
    if not a.configured or a.drone_uuid is None:
        c.add("identity", "AIRCRAFT_NOT_REGISTERED", ReasonStatus.FAIL,
              "The aircraft is not in the configured fleet registry")
        return
    if a.record_uuid is None or a.record_uuid != a.drone_uuid:
        c.add("identity", "IDENTITY_RECORD_MISMATCH", ReasonStatus.FAIL,
              "The registry id does not match the stored aircraft record")
    if a.enabled is not True:
        c.add("identity", "AIRCRAFT_DISABLED", ReasonStatus.FAIL,
              "The aircraft is disabled in the fleet configuration")
    if a.identity_status == "REJECTED":
        c.add("identity", "IDENTITY_REJECTED", ReasonStatus.FAIL,
              "The vehicle on the link failed identity verification")
    elif not a.identity_verified or a.identity_status != "VERIFIED":
        c.add("identity", "IDENTITY_UNVERIFIED", ReasonStatus.UNKNOWN,
              f"Identity is {a.identity_status}, not VERIFIED")
    else:
        c.add("identity", "IDENTITY_VERIFIED", ReasonStatus.PASS, "Identity verified")


def _check_membership(c: _Checks, a: AircraftFacts) -> None:
    if a.member_of_mission:
        c.add("membership", "MISSION_MEMBER", ReasonStatus.PASS,
              "Active member of this mission")
    elif a.other_missions:
        c.add("membership", "MEMBER_OF_OTHER_MISSION", ReasonStatus.FAIL,
              "The aircraft is assigned to a different mission")
    else:
        c.add("membership", "NOT_MISSION_MEMBER", ReasonStatus.FAIL,
              "The aircraft is not assigned to this mission")


def _check_link(c: _Checks, a: AircraftFacts) -> None:
    state = a.connection_state
    if state is ConnectionState.CONNECTED:
        c.add("link", "LINK_CONNECTED", ReasonStatus.PASS, "Link CONNECTED")
    elif state is ConnectionState.DEGRADED:
        c.add("link", "LINK_DEGRADED", ReasonStatus.UNKNOWN,
              "Link DEGRADED: telemetry has gone quiet")
    elif state in (ConnectionState.DISCONNECTED, ConnectionState.ERROR):
        c.add("link", "LINK_DOWN", ReasonStatus.FAIL, f"Link {state}")
    else:
        c.add("link", "LINK_NOT_ESTABLISHED", ReasonStatus.UNKNOWN,
              f"Link {state}: operational state not yet known")


def _check_recovery_subject(c: _Checks, task: TaskFacts, a: AircraftFacts) -> None:
    if task.subject_drone_uuid is None or task.subject_drone_uuid != a.drone_uuid:
        c.add("task", "NOT_RECOVERY_SUBJECT", ReasonStatus.FAIL,
              "Only the aircraft being recovered can hold its recovery task")
    else:
        c.add("task", "RECOVERY_SUBJECT", ReasonStatus.PASS,
              "This is the aircraft to recover")
    if a.busy_with_command:
        c.add("readiness", "COMMAND_IN_PROGRESS", ReasonStatus.FAIL,
              f"A {a.busy_with_command} command is still in progress")


def _check_capability(
    c: _Checks, task: TaskFacts, a: AircraftFacts, caps: dict[Capability, str],
) -> None:
    need = REQUIRED_CAPABILITY.get(task.task_type)
    if need is None:
        return
    if need in caps:
        c.add("capability", f"CAPABILITY_{need}", ReasonStatus.PASS,
              f"{need} capability from {caps[need]}")
    elif need is Capability.SEARCH:
        has_camera = any(x.enabled and x.kind in IMAGING_KINDS for x in a.cameras)
        if not has_camera:
            c.add("capability", "SEARCH_SENSOR_NOT_CONFIGURED", ReasonStatus.FAIL,
                  "No enabled imaging camera is configured for this aircraft")
        else:
            c.add("capability", "SEARCH_CAPABILITY_MISSING", ReasonStatus.FAIL,
                  "A camera is configured but neither the onboard detector nor the "
                  "configured role establishes search capability")
    elif a.payload_capacity_g is None:
        c.add("capability", "PAYLOAD_CAPACITY_UNKNOWN", ReasonStatus.UNKNOWN,
              "No payload capacity is configured for this aircraft")
    else:
        c.add("capability", "DELIVERY_CAPABILITY_MISSING", ReasonStatus.FAIL,
              "Configured payload capacity is zero")

    if need is Capability.DELIVERY:
        if task.payload_mass_g is None:
            c.add("capability", "PAYLOAD_COMPATIBILITY_UNKNOWN", ReasonStatus.UNKNOWN,
                  "The kit mass is not known, so compatibility cannot be checked")
        elif a.payload_capacity_g is not None and task.payload_mass_g > a.payload_capacity_g:
            c.add("capability", "PAYLOAD_TOO_HEAVY", ReasonStatus.FAIL,
                  f"Kit {task.payload_mass_g} g exceeds capacity {a.payload_capacity_g} g")
        if a.drone_uuid not in task.payload_loaded_by_drone:
            c.add("capability", "PAYLOAD_LOADED_UNKNOWN", ReasonStatus.UNKNOWN,
                  "No evidence that a survivor kit is loaded on this aircraft")


def _telemetry(c: _Checks, name: str, status: TelemetryStatus, age: float | None) -> None:
    upper = name.upper()
    if status is TelemetryStatus.FRESH:
        c.add("telemetry", f"{upper}_FRESH", ReasonStatus.PASS, f"{name} fresh")
    elif status is TelemetryStatus.STALE:
        c.add("telemetry", f"{upper}_STALE", ReasonStatus.UNKNOWN,
              f"{name} is stale ({age:.1f} s old)" if age is not None else f"{name} is stale")
    else:
        c.add("telemetry", f"{upper}_UNKNOWN", ReasonStatus.UNKNOWN,
              f"No current {name} evidence")


def _check_telemetry(c: _Checks, a: AircraftFacts) -> None:
    _telemetry(c, "battery", a.battery_status if a.battery_pct is not None
               else TelemetryStatus.NO_DATA, a.battery_age_s)
    _telemetry(c, "position", a.position_status if a.position is not None
               else TelemetryStatus.NO_DATA, a.position_age_s)
    if a.in_air is None or a.in_air_status is TelemetryStatus.NO_DATA:
        c.add("telemetry", "FLIGHT_STATE_UNKNOWN", ReasonStatus.UNKNOWN,
              "Not known whether the aircraft is on the ground or flying")
    if a.busy_with_command:
        c.add("readiness", "COMMAND_IN_PROGRESS", ReasonStatus.FAIL,
              f"A {a.busy_with_command} command is still in progress")


def _check_health(c: _Checks, a: AircraftFacts) -> None:
    if a.health_ok is None or a.health_status is TelemetryStatus.NO_DATA:
        c.add("readiness", "HEALTH_UNKNOWN", ReasonStatus.UNKNOWN,
              "No current autopilot health report")
        return
    failing = [f for f in a.health_failing if not (f == "armable" and a.in_air is False)]
    if failing:
        c.add("readiness", "HEALTH_FAULT", ReasonStatus.FAIL,
              f"Autopilot health checks failing: {', '.join(failing)}")
    else:
        c.add("readiness", "HEALTH_OK", ReasonStatus.PASS, "Autopilot health checks pass")


def _check_safety(c: _Checks, a: AircraftFacts) -> None:
    severe = sorted(code for code, sev in a.safety_alerts
                    if sev in (AlertSeverity.CRITICAL, AlertSeverity.EMERGENCY))
    if severe:
        c.add("safety", "SAFETY_RESTRICTION_ACTIVE", ReasonStatus.FAIL,
              f"Active safety alerts: {', '.join(severe)}")
    if a.geofence_status is GeofenceStatus.BREACHED:
        c.add("safety", "GEOFENCE_BREACHED", ReasonStatus.FAIL,
              "The aircraft is outside the geofence")
    elif a.geofence_status is GeofenceStatus.UNKNOWN and a.in_air is True:
        c.add("safety", "GEOFENCE_STATUS_UNKNOWN", ReasonStatus.UNKNOWN,
              "A flying aircraft with unknown geofence status gets no new work")


def _check_availability(c: _Checks, a: AircraftFacts) -> None:
    s = a.availability
    if s is None:
        return  # no tracker wired: no claim either way
    if s in AVAILABILITY_OUT_OF_SERVICE:
        c.add("availability", "AIRCRAFT_OUT_OF_SERVICE", ReasonStatus.FAIL,
              f"The aircraft is {s}: confirmed out of service")
    elif s == "RECOVERED":
        c.add("availability", "AIRCRAFT_RECOVERING", ReasonStatus.UNKNOWN,
              "The aircraft is back after a confirmed loss and must stay healthy for the "
              "configured stable period before it takes new work")
    elif s in AVAILABILITY_UNSETTLED:
        c.add("availability", f"AIRCRAFT_{s}", ReasonStatus.UNKNOWN,
              f"The aircraft is {s}; it takes no new work until that clears")
    else:
        c.add("availability", "AIRCRAFT_AVAILABLE", ReasonStatus.PASS,
              f"Availability {s}")


def _check_released(c: _Checks, task: TaskFacts, a: AircraftFacts) -> None:
    if a.drone_uuid is not None and a.drone_uuid in task.released_by:
        c.add("commitments", "PREVIOUS_OWNER_RELEASED", ReasonStatus.FAIL,
              "This aircraft lost or handed off this work; it is never silently given back")


def commitment_status(
    task: TaskFacts, a: AircraftFacts, p: EligibilityPolicy,
) -> CommitmentStatus:
    """Free, follow-on, queue full, committed, or committed elsewhere.

    Follow-on (D4) needs: a mission in flight (``task.allow_follow_on``), a
    search task, exactly one held search task in the same mission, and room
    in the aircraft's queue.
    """
    others = [x for x in a.commitments if x.task_id != task.task_id]
    if not others:
        return CommitmentStatus.FREE
    if any(x.mission_id != task.mission_id for x in others):
        return CommitmentStatus.OTHER_MISSION
    held = [x for x in others if x.state in TASK_HOLDING_STATES]
    queued = [x for x in others if x.state is TaskState.QUEUED]
    if (not task.allow_follow_on or task.task_type is not TaskType.SEARCH_SECTOR
            or len(held) != 1 or held[0].task_type is not TaskType.SEARCH_SECTOR):
        return CommitmentStatus.COMMITTED
    if len(queued) >= p.max_queued_per_aircraft:
        return CommitmentStatus.QUEUE_FULL
    return CommitmentStatus.FOLLOW_ON


def queue_route_m(task: TaskFacts, a: AircraftFacts) -> float | None:
    """Whole-queue route for follow-on work: what the aircraft is still
    committed to, transit to this task, the task, and the return home.
    None when any part is unknown -- never a partial sum."""
    if (a.committed_route_m is None or a.committed_end is None or task.target is None
            or a.home is None or task.work_distance_m is None):
        return None
    end = task.work_end or task.target
    return (a.committed_route_m + distance_m(a.committed_end, task.target)
            + task.work_distance_m + distance_m(end, a.home))


def _check_queue_time(c: _Checks, task: TaskFacts, a: AircraftFacts) -> None:
    route = queue_route_m(task, a)
    if route is None or task.work_speed_mps is None or task.work_speed_mps <= 0:
        c.add("mission_time", "MISSION_TIME_UNKNOWN", ReasonStatus.UNKNOWN,
              "The time to fly the whole queue cannot be estimated (route or planned speed "
              "unknown)")
        return
    if task.mission_time_left_s is None:
        c.add("mission_time", "MISSION_TIME_UNKNOWN", ReasonStatus.UNKNOWN,
              "Mission start time or maximum duration unknown")
        return
    need = route / task.work_speed_mps
    msg = (f"{need:.0f} s needed for the whole queue ({route / 1000:.2f} km incl. return); "
           f"{task.mission_time_left_s:.0f} s of mission time left")
    if need <= task.mission_time_left_s:
        c.add("mission_time", "MISSION_TIME_SUFFICIENT", ReasonStatus.PASS, msg)
    else:
        c.add("mission_time", "MISSION_TIME_INSUFFICIENT", ReasonStatus.FAIL, msg)


def _check_battery(
    c: _Checks, task: TaskFacts, a: AircraftFacts, p: EligibilityPolicy,
    *, follow_on: bool = False,
) -> None:
    if a.battery_pct is None or a.battery_status is not TelemetryStatus.FRESH:
        return  # already UNKNOWN/STALE above; never assume a value
    pct = a.battery_pct
    if pct <= p.battery_critical_pct:
        c.add("battery", "BATTERY_CRITICAL", ReasonStatus.FAIL,
              f"Battery {pct:.0f}% at or below critical {p.battery_critical_pct:.0f}%")
        return
    delivery = task.task_type is TaskType.DELIVER_SURVIVOR_KIT
    minimum = p.battery_min_for_delivery_pct if delivery else p.battery_min_for_takeoff_pct

    if follow_on:
        # Queued work is flown after the active task without landing: only a
        # costed estimate of the whole queue may accept it.
        if not p.energy_calibrated:
            c.add("battery", "ENERGY_MODEL_UNCALIBRATED", ReasonStatus.UNKNOWN,
                  "Queued follow-on work needs a costed energy estimate of the whole queue; "
                  "the energy model is uncalibrated")
            return
        route = queue_route_m(task, a)
        if route is None:
            c.add("battery", "QUEUE_ENERGY_UNKNOWN", ReasonStatus.UNKNOWN,
                  "Cannot cost the whole queue: the committed route, task route or home is "
                  "unknown")
            return
        need = (route / 1000.0 * p.energy_pct_per_km * p.energy_environmental_factor
                * p.energy_safety_margin_factor)
        left = pct - need
        msg = (f"{need:.1f}% needed for the whole queue ({route / 1000:.2f} km incl. "
               f"return); {left:.1f}% would remain (reserve {p.reserve_pct:.0f}%)")
        if left >= p.reserve_pct:
            c.add("battery", "BATTERY_SUFFICIENT_FOR_QUEUE", ReasonStatus.PASS, msg)
        else:
            c.add("battery", "BATTERY_INSUFFICIENT_FOR_QUEUE", ReasonStatus.FAIL, msg)
        return

    if not p.energy_calibrated:
        if delivery and not p.allow_uncalibrated_delivery:
            c.add("battery", "ENERGY_MODEL_UNCALIBRATED", ReasonStatus.UNKNOWN,
                  "Delivery energy cannot be costed: the energy model is uncalibrated")
            return
        if a.in_air is True:
            c.add("battery", "ENERGY_MODEL_UNCALIBRATED", ReasonStatus.UNKNOWN,
                  "A flying aircraft takes new work only on a costed energy estimate; "
                  "the energy model is uncalibrated")
            return
        if a.in_air is None:
            return  # FLIGHT_STATE_UNKNOWN already blocks
        if pct < minimum:
            c.add("battery", "BATTERY_BELOW_TASK_MINIMUM", ReasonStatus.FAIL,
                  f"Battery {pct:.0f}% below the configured minimum {minimum:.0f}%")
        else:
            c.add("battery", "BATTERY_THRESHOLD_MET", ReasonStatus.PASS,
                  f"Battery {pct:.0f}% meets the configured minimum {minimum:.0f}%")
            c.add("battery", "ENERGY_NOT_COSTED", ReasonStatus.INFO,
                  "Energy model uncalibrated: only the configured start threshold was "
                  "checked, the task's energy was not costed")
        return

    # Calibrated model: cost transit + work + return, then keep the reserve.
    if a.in_air is False and pct < minimum:
        c.add("battery", "BATTERY_BELOW_TASK_MINIMUM", ReasonStatus.FAIL,
              f"Battery {pct:.0f}% below the configured minimum {minimum:.0f}%")
        return
    if a.position is None or task.target is None or a.home is None:
        missing = [n for n, v in (("aircraft position", a.position),
                                  ("task location", task.target), ("home", a.home))
                   if v is None]
        c.add("battery", "ENERGY_COST_UNKNOWN", ReasonStatus.UNKNOWN,
              f"Cannot cost the task: {', '.join(missing)} unknown")
        return
    if task.task_type is TaskType.SEARCH_SECTOR and task.work_distance_m is None:
        c.add("battery", "ENERGY_COST_UNKNOWN", ReasonStatus.UNKNOWN,
              "Cannot cost the task: the sector has no route length")
        return
    end = task.work_end or task.target
    outbound = distance_m(a.position, task.target)
    back = distance_m(end, a.home)
    work = task.work_distance_m or 0.0
    total_m = outbound + work + back
    if delivery:
        # Same structure as EnergyModelConfig.estimate: outbound flown loaded,
        # hover over the survivor, return empty -- here to the actual home.
        raw = ((outbound * p.energy_payload_factor + back) / 1000.0 * p.energy_pct_per_km
               + p.energy_hover_pct)
    else:
        raw = total_m / 1000.0 * p.energy_pct_per_km
    if a.in_air is False:
        raw += p.energy_takeoff_landing_pct
    need = raw * p.energy_environmental_factor * p.energy_safety_margin_factor
    left = pct - need
    msg = (f"{need:.1f}% needed for {total_m / 1000:.2f} km incl. return; "
           f"{left:.1f}% would remain (reserve {p.reserve_pct:.0f}%)")
    if left >= p.reserve_pct:
        c.add("battery", "BATTERY_SUFFICIENT_FOR_TASK", ReasonStatus.PASS, msg)
    else:
        c.add("battery", "BATTERY_INSUFFICIENT_FOR_TASK", ReasonStatus.FAIL, msg)


def _check_commitments(
    c: _Checks, task: TaskFacts, a: AircraftFacts, status: CommitmentStatus,
) -> None:
    others = [x for x in a.commitments if x.task_id != task.task_id]
    if status is CommitmentStatus.OTHER_MISSION:
        c.add("commitments", "COMMITTED_TO_OTHER_MISSION", ReasonStatus.FAIL,
              "The aircraft holds a task in another mission")
    elif status is CommitmentStatus.COMMITTED:
        kinds = sorted({f"{x.task_type} {x.state}" for x in others})
        c.add("commitments", "AIRCRAFT_COMMITTED", ReasonStatus.FAIL,
              f"The aircraft already has open work ({', '.join(kinds)}); "
              "an aircraft holds one task at a time")
    elif status is CommitmentStatus.QUEUE_FULL:
        c.add("commitments", "TASK_QUEUE_FULL", ReasonStatus.FAIL,
              "The aircraft already has the maximum follow-on work queued")
    elif status is CommitmentStatus.FOLLOW_ON:
        c.add("commitments", "FOLLOW_ON_QUEUE", ReasonStatus.INFO,
              "Queued after the aircraft's active task, flown as one combined plan")
    if task.assigned_drone_uuid is not None and task.assigned_drone_uuid == a.drone_uuid:
        c.add("commitments", "CURRENT_OWNER", ReasonStatus.INFO,
              "The aircraft already owns this task")


def summarise_blockers(results: list[AircraftEligibility]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in results:
        for code in r.blockers:
            counts[code] = counts.get(code, 0) + 1
    return dict(sorted(counts.items()))

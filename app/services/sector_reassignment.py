"""Automatic sector reassignment when a scout becomes unavailable.

Sequence (docs/AUTOMATIC_SECTOR_REASSIGNMENT.md):

 1. :class:`~app.services.scout_availability.ScoutTracker` confirms a scout
    UNAVAILABLE (debounced, evidence recorded).
 2. Its sector progress is frozen at the last value observed from telemetry.
 3. :func:`remaining_work` computes what is left -- from the last *confirmed*
    waypoint, re-flying the leg in progress (its coverage is uncertain).
    Disconnecting never counts as completing.
 4. Each other *scout* is assessed (:func:`assess`): link, identity, freshness,
    availability, airborne in its mission, command-link support, battery vs
    the configured reserve and the calibrated energy model, geofence, mission
    time, overlap. D3 (delivery) is never a candidate.
 5. A proposal is recorded with its evidence. Any FAIL or BLOCKED check ->
    BLOCKED, operator alerted, work preserved. Otherwise PROPOSED.
 6. Approval, by policy (``reassignment.mode``):
    * ``autonomous`` (default) -- the system approves a proposal whose every
      check is PASS. A WARN never auto-approves and never waits for an
      operator either: the proposal is BLOCKED by policy, work preserved.
    * ``autonomous_sitl`` -- as before: only with a SITL replacement.
    * ``propose`` -- every proposal waits for an operator.
    Approval never bypasses the execution gate: execution starts with
    ``require_execution_authorization``; a refusal fails the proposal and
    leaves ownership unchanged.
 7. Execution: the replacement's own remaining waypoints + the taken-over
    waypoints are uploaded (read back by the adapter), then started.
 8. Handover only when the replacement's telemetry shows it flying the new
    plan; then sector ownership moves. A changed database row is never
    reported as success on its own.

Never sends anything to a real aircraft: the command service's link gates
refuse missions on every real (telemetry-only) aircraft, and a proposal for
one is BLOCKED at the COMMAND_LINK check before it can be approved.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from app.core.config import DroneRole, Settings
from app.core.energy import EnergyModelConfig
from app.core.enums import CommandState, CommandType
from app.core.exceptions import (
    ConflictError,
    GCSError,
    HandoverRefusedError,
    PersistenceError,
)
from app.core.geo import haversine_m
from app.core.logging import get_logger
from app.core.security import TokenPrincipal
from app.drone.command_policy import SITL_SCOPE, command_blocks
from app.drone.flight_modes import ModeMeaning, meaning
from app.drone.types import MissionItemSpec
from app.realtime.event_bus import EventBus, EventType
from app.services.scout_availability import Availability, ScoutEvidence, ScoutTracker

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# value types
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class WaypointWork:
    index: int
    latitude: float
    longitude: float
    relative_altitude_m: float
    speed_mps: float | None = None
    acceptance_radius_m: float | None = None


@dataclass(slots=True)
class SectorWork:
    """A sector as the store knows it (no ORM objects cross this boundary)."""

    sector_id: str
    sector_code: str
    mission_id: str
    drone_id: str
    waypoints: list[WaypointWork]
    progress: float | None                 # last value observed from telemetry
    progress_observed_at: datetime | None
    boundary: list[tuple[float, float]] = field(default_factory=list)  # (lat, lon)
    completed: bool = False


@dataclass(slots=True)
class RemainingWork:
    sector_id: str
    sector_code: str
    total_waypoints: int
    confirmed_waypoints: int               # passed, per telemetry
    resume_index: int                      # first waypoint in the new plan
    remaining: list[WaypointWork]
    uncertain_leg: tuple[int, int] | None  # (from, to) waypoint indices re-flown
    progress_trusted: bool
    completed_length_m: float
    remaining_length_m: float
    notes: list[str]

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["remaining"] = [asdict(w) for w in self.remaining]
        return d


class CheckStatus(StrEnum):
    PASS = "PASS"
    WARN = "WARN"        # acceptable, but an operator must approve
    FAIL = "FAIL"        # unsafe or infeasible
    BLOCKED = "BLOCKED"  # an essential value is missing


@dataclass(slots=True)
class Check:
    code: str
    status: CheckStatus
    reason: str
    observed: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "status": str(self.status), "reason": self.reason,
                "observed": self.observed}


class ProposalState(StrEnum):
    BLOCKED = "BLOCKED"                    # infeasible now; work preserved
    PROPOSED = "PROPOSED"                  # awaiting operator approval
    APPROVED = "APPROVED"
    EXECUTING = "EXECUTING"
    AWAITING_HANDOVER = "AWAITING_HANDOVER"  # started; waiting for telemetry evidence
    HANDOVER_CONFIRMED = "HANDOVER_CONFIRMED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    INTERRUPTED = "INTERRUPTED"            # GCS restarted mid-execution: re-evaluate
    SUPERSEDED = "SUPERSEDED"


OPEN_STATES = {ProposalState.BLOCKED, ProposalState.PROPOSED, ProposalState.APPROVED,
               ProposalState.EXECUTING, ProposalState.AWAITING_HANDOVER}


@dataclass(slots=True)
class Proposal:
    id: str
    mission_id: str
    failed_drone_id: str
    trigger: str
    state: ProposalState
    created_at: datetime
    replacement_drone_id: str | None = None
    sectors: list[dict[str, Any]] = field(default_factory=list)    # RemainingWork dicts
    own_remaining: dict[str, Any] | None = None
    plan: list[dict[str, Any]] = field(default_factory=list)       # WaypointWork dicts
    #: [{"sector_id", "start", "end", "offset", "total"}] -- plan index ranges per sector
    segments: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    candidates: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    added_distance_m: float | None = None
    added_time_s: float | None = None
    decision: str = "PENDING"              # OPERATOR | AUTONOMOUS_SITL | PENDING
    decided_by: str | None = None
    decided_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    detail: str | None = None
    audit: list[dict[str, Any]] = field(default_factory=list)

    def log(self, action: str, **data: Any) -> None:
        self.audit.append({"at": datetime.now(UTC).isoformat(), "action": action, **data})

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in ("created_at", "decided_at", "started_at", "completed_at"):
            d[key] = d[key].isoformat() if d[key] else None
        d["state"] = str(self.state)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Proposal:
        d = dict(d)
        for key in ("created_at", "decided_at", "started_at", "completed_at"):
            d[key] = datetime.fromisoformat(d[key]) if d.get(key) else None
        d["state"] = ProposalState(d["state"])
        return cls(**d)


# ---------------------------------------------------------------------------
# pure functions
# ---------------------------------------------------------------------------
def _path_length(points: list[WaypointWork]) -> float:
    return sum(haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
               for a, b in zip(points, points[1:], strict=False))


def remaining_work(sector: SectorWork, *, alive: bool = False) -> RemainingWork:
    """What is left of ``sector``, from the last trustworthy progress.

    ``progress`` is the fraction of waypoints passed as last reported by the
    aircraft (MISSION_CURRENT). For a *failed* scout the leg it was flying when
    contact was lost is re-flown: the GCS cannot know how much of it was
    searched. For a live scout (``alive``) the plan resumes at its current
    target. No telemetry-observed progress -> everything is remaining.
    """
    wps = sector.waypoints
    total = len(wps)
    notes: list[str] = []
    if sector.completed:
        return RemainingWork(sector.sector_id, sector.sector_code, total, total, total, [],
                             None, True, _path_length(wps), 0.0, ["sector already complete"])
    trusted = sector.progress is not None and sector.progress_observed_at is not None
    passed = 0
    if trusted:
        passed = max(0, min(total, math.floor((sector.progress or 0.0) * total + 1e-6)))
    else:
        notes.append("no progress was ever observed from telemetry: the whole sector remains")
    if passed >= total:
        return RemainingWork(sector.sector_id, sector.sector_code, total, total, total, [],
                             None, trusted, _path_length(wps), 0.0,
                             [*notes, "all waypoints reported passed"])
    if alive or passed == 0:
        resume, uncertain = passed, None
    else:
        resume = passed - 1
        uncertain = (passed - 1, passed)
        notes.append(f"leg {passed - 1}->{passed} was in progress when contact was lost; "
                     "its coverage is uncertain and it is searched again")
    remaining = wps[resume:]
    return RemainingWork(sector.sector_id, sector.sector_code, total, passed, resume, remaining,
                         uncertain, trusted, _path_length(wps[: max(passed, 1)]),
                         _path_length(remaining), notes)


def _inside(lat: float, lon: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(ring)
    for i in range(n):
        y1, x1 = ring[i]
        y2, x2 = ring[(i + 1) % n]
        if (y1 > lat) != (y2 > lat):
            x = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
            if lon < x:
                inside = not inside
    return inside


@dataclass(slots=True)
class CandidateContext:
    """Everything :func:`assess` needs about one candidate replacement."""

    drone_id: str
    role: DroneRole
    availability: Availability
    connected: bool
    identity_verified: bool
    contact_age_s: float | None
    in_air: bool | None
    flight_mode: str | None
    battery_pct: float | None
    position: tuple[float, float] | None
    home: tuple[float, float] | None
    blocked_commands: dict[str, str]
    command_scope: str | None
    own_remaining: RemainingWork | None
    own_boundary: list[tuple[float, float]]


@dataclass(slots=True)
class MissionLimits:
    elapsed_s: float | None
    max_duration_s: float | None
    #: callable(lat, lon) -> True inside every mission fence, False outside,
    #: None when the mission has no fence loaded.
    inside_fence: Callable[[float, float], bool | None]
    #: Mission state; reassignment is executed only while SEARCHING. None = not
    #: checked (pure-function callers).
    mission_state: str | None = None


#: FS_GCS_ENABLE actions that take the aircraft out of the search area
#: (RTL, SmartRTL->RTL, SmartRTL->Land, Land, DO_LAND_START->RTL, Brake->Land).
_FS_GCS_LEAVES_AREA = {1, 3, 4, 5, 6, 7}


@dataclass(frozen=True, slots=True)
class ClearanceTiming:
    """How long an *expected* exit takes (remediation R-3, warning W-4).

    Deliberately slow: the time an expectation needs is the earliest moment it
    may be relied on, so every figure errs towards waiting longer. Taken from
    ``ReassignmentConfig``; the defaults are below ArduPilot's own defaults
    (LAND_SPEED 0.5 m/s at the end of a descent, WPNAV_SPEED 5 m/s, FS_GCS_TIMEOUT 5 s).
    """

    descent_mps: float = 0.5
    return_mps: float = 3.0
    margin_s: float = 30.0
    fs_gcs_timeout_s: float = 5.0


@dataclass(slots=True)
class FailedScout:
    """What is known about the lost scout -- is its airspace actually clear?"""

    drone_id: str
    trigger: str
    in_air: bool | None
    flight_mode: str | None
    fs_gcs_enable: float | None
    fs_gcs_status: str | None
    gcs_heartbeat_sent: bool
    #: Seconds since the last evidence seen while in contact; None = unknown.
    contact_age_s: float | None = None
    #: Altitude above home at that contact; None = unknown.
    altitude_m: float | None = None
    #: Distance from that position to its home; None = unknown.
    distance_home_m: float | None = None
    #: FS_GCS_TIMEOUT read from the aircraft, when it was read.
    fs_gcs_timeout_s: float | None = None
    timing: ClearanceTiming = field(default_factory=ClearanceTiming)


def _descent_s(f: FailedScout) -> float | None:
    if f.altitude_m is None:
        return None
    return max(0.0, f.altitude_m) / f.timing.descent_mps


def _return_s(f: FailedScout) -> float | None:
    descent = _descent_s(f)
    if f.distance_home_m is None or descent is None:
        return None
    return max(0.0, f.distance_home_m) / f.timing.return_mps + descent


def failed_scout_clear(f: FailedScout) -> Check:
    """Is there evidence the lost scout is no longer flying its plan over the area?

    The GCS has no altitude-separation values (none are invented), so sending
    a replacement over an area the lost scout may still be searching is a
    same-altitude conflict.

    Observed on the ground clears at once. LANDING, RETURNING or a GCS
    failsafe that will act are only *expectations* (W-4): each clears once
    the time it needs -- from the last contact, at deliberately slow rates,
    plus a margin -- has passed. Anything unknown (no contact time, altitude
    or distance home) never clears by time; an operator must.
    """
    m = meaning(f.flight_mode)
    if f.in_air is False:
        return Check("FAILED_SCOUT_CLEAR", CheckStatus.PASS,
                     f"{f.drone_id} was last seen on the ground")
    expectation: str | None = None
    needed: float | None = None
    if m is ModeMeaning.LANDING:
        expectation, needed = f"landing ({f.flight_mode})", _descent_s(f)
    elif m is ModeMeaning.RETURNING:
        expectation, needed = f"returning ({f.flight_mode})", _return_s(f)
    else:
        link_lost = f.trigger.startswith("no telemetry")
        if (link_lost and f.gcs_heartbeat_sent and f.fs_gcs_enable is not None
                and round(f.fs_gcs_enable) in _FS_GCS_LEAVES_AREA
                and f.fs_gcs_status == "NOT_VALIDATED"):
            # RTL or a landing; the slower of the two is assumed.
            fly = _return_s(f)
            timeout = (f.fs_gcs_timeout_s if f.fs_gcs_timeout_s is not None
                       else f.timing.fs_gcs_timeout_s)
            expectation = (f"handled by its GCS failsafe (FS_GCS_ENABLE="
                           f"{round(f.fs_gcs_enable)}), which watches this GCS")
            needed = None if fly is None else timeout + fly
    observed = {"in_air": f.in_air, "mode": f.flight_mode, "fs_gcs_enable": f.fs_gcs_enable,
                "fs_gcs_status": f.fs_gcs_status, "gcs_heartbeat_sent": f.gcs_heartbeat_sent,
                "contact_age_s": f.contact_age_s, "altitude_m": f.altitude_m,
                "distance_home_m": f.distance_home_m}
    if expectation is not None:
        if needed is None or f.contact_age_s is None:
            missing = [k for k, v in (("last contact time", f.contact_age_s),
                                      ("altitude", f.altitude_m),
                                      ("distance home", f.distance_home_m)) if v is None]
            return Check("FAILED_SCOUT_CLEAR", CheckStatus.WARN,
                         f"{f.drone_id} was last seen {expectation}, but its exit cannot be "
                         f"timed ({', '.join(missing) or 'unknown'} not known); an operator "
                         "must confirm the airspace is clear", observed)
        needed += f.timing.margin_s
        observed["needed_s"] = round(needed, 1)
        if f.contact_age_s >= needed:
            return Check("FAILED_SCOUT_CLEAR", CheckStatus.PASS,
                         f"{f.drone_id} was last seen {expectation} {f.contact_age_s:.0f} s ago; "
                         f"at slow rates it needs {needed:.0f} s to leave, so it is expected "
                         "clear (an expectation, not an observation)", observed)
        return Check("FAILED_SCOUT_CLEAR", CheckStatus.WARN,
                     f"{f.drone_id} was last seen {expectation} {f.contact_age_s:.0f} s ago; "
                     f"it may still be over the area for up to {needed - f.contact_age_s:.0f} s "
                     "more (no altitude separation is configured)", observed)
    return Check("FAILED_SCOUT_CLEAR", CheckStatus.WARN,
                 f"{f.drone_id} was last seen airborne in {f.flight_mode or 'an unknown mode'} "
                 "and nothing shows it has left; it may still be flying its plan over this "
                 "area. No altitude separation is configured -- an operator must confirm the "
                 "airspace is clear", observed)


def assess(
    c: CandidateContext, takeover: list[RemainingWork], limits: MissionLimits,
    settings: Settings, energy: EnergyModelConfig, failed: FailedScout | None = None,
) -> tuple[list[Check], float, float | None]:
    """Feasibility of ``c`` taking over ``takeover``. Returns (checks, added m, added s)."""
    checks: list[Check] = []
    add = checks.append
    fresh = settings.safety.command_requires_telemetry_age_s

    if limits.mission_state is not None:
        searching = limits.mission_state == "SEARCHING"
        add(Check("MISSION_PHASE", CheckStatus.PASS if searching else CheckStatus.FAIL,
                  "mission is searching" if searching else
                  f"mission is {limits.mission_state}; work is reassigned only while SEARCHING "
                  "(starting a plan now would undo a pause, return or abort)",
                  limits.mission_state))
    if failed is not None:
        add(failed_scout_clear(failed))

    if c.role is not DroneRole.SCOUT:
        add(Check("ROLE", CheckStatus.FAIL, f"{c.drone_id} is {c.role}; only scouts search",
                  str(c.role)))
    add(Check("AVAILABILITY",
              CheckStatus.PASS if c.availability is Availability.AVAILABLE else CheckStatus.FAIL,
              f"{c.drone_id} is {c.availability}", str(c.availability)))
    link_ok = c.connected and c.contact_age_s is not None and c.contact_age_s <= fresh
    add(Check("LINK", CheckStatus.PASS if link_ok else CheckStatus.FAIL,
              "link up, telemetry fresh" if link_ok
              else f"link down or telemetry older than {fresh}s", c.contact_age_s))
    add(Check("IDENTITY", CheckStatus.PASS if c.identity_verified else CheckStatus.FAIL,
              "identity verified" if c.identity_verified else "identity not verified"))
    flying = c.in_air is True and meaning(c.flight_mode) in (ModeMeaning.PLAN,
                                                            ModeMeaning.HOLDING)
    add(Check("MISSION_STATE", CheckStatus.PASS if flying else CheckStatus.FAIL,
              "airborne in its search" if flying
              else f"not airborne in a search (in_air={c.in_air}, mode={c.flight_mode})",
              c.flight_mode))
    needed = [x for x in ("UPLOAD_MISSION", "START_MISSION") if x in c.blocked_commands]
    add(Check("COMMAND_LINK", CheckStatus.FAIL if needed else CheckStatus.PASS,
              c.blocked_commands[needed[0]] if needed else "mission upload and start supported",
              c.command_scope))

    # distance and time ------------------------------------------------------
    own = c.own_remaining.remaining if c.own_remaining else []
    take = [w for r in takeover for w in r.remaining]
    path: list[tuple[float, float]] = []
    if c.position:
        path.append(c.position)
    path += [(w.latitude, w.longitude) for w in own + take]
    if c.home:
        path.append(c.home)
    total_m = sum(haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(path, path[1:],
                                                                     strict=False))
    own_path = ([c.position] if c.position else []) + [(w.latitude, w.longitude) for w in own]
    if c.home:
        own_path.append(c.home)
    own_m = sum(haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(own_path, own_path[1:],
                                                                     strict=False))
    added_m = max(0.0, total_m - own_m)
    speeds = [w.speed_mps for w in own + take if w.speed_mps]
    added_s: float | None = None
    if not speeds:
        add(Check("MISSION_TIME", CheckStatus.BLOCKED,
                  "no planned speed on the waypoints; cannot estimate time"))
    else:
        speed = min(speeds)
        added_s = added_m / speed
        total_s = total_m / speed
        if limits.elapsed_s is None or limits.max_duration_s is None:
            add(Check("MISSION_TIME", CheckStatus.BLOCKED,
                      "mission start time or maximum duration unknown"))
        else:
            left = limits.max_duration_s - limits.elapsed_s
            ok = total_s <= left
            add(Check("MISSION_TIME", CheckStatus.PASS if ok else CheckStatus.FAIL,
                      f"{total_s:.0f}s of flying needed, {left:.0f}s of mission time left",
                      {"needed_s": round(total_s), "left_s": round(left)}))

    # battery / energy ----------------------------------------------------------
    reserve = settings.safety.battery_reserve_pct
    if c.battery_pct is None:
        add(Check("BATTERY", CheckStatus.BLOCKED,
                  "no valid battery data from the replacement; energy cannot be judged"))
    elif not energy.calibration.calibrated:
        status = CheckStatus.WARN if c.battery_pct > reserve else CheckStatus.FAIL
        add(Check("BATTERY", status,
                  f"battery {c.battery_pct:.0f}% vs reserve {reserve:.0f}%; energy model "
                  "UNCALIBRATED, so the extra work cannot be costed -- operator decision",
                  c.battery_pct))
    else:
        km = total_m / 1000.0
        need = (km * energy.battery_pct_per_km * energy.environmental_factor
                * energy.safety_margin_factor)
        left = c.battery_pct - need
        ok = left >= max(reserve, energy.reserve_pct)
        add(Check("BATTERY", CheckStatus.PASS if ok else CheckStatus.FAIL,
                  f"{need:.0f}% needed for {km:.2f} km incl. return; {left:.0f}% would remain "
                  f"(reserve {max(reserve, energy.reserve_pct):.0f}%)",
                  {"battery_pct": c.battery_pct, "needed_pct": round(need, 1)}))

    # geofence --------------------------------------------------------------------
    verdicts = [limits.inside_fence(w.latitude, w.longitude) for w in take]
    if not take:
        add(Check("GEOFENCE", CheckStatus.PASS, "no waypoints to take over"))
    elif any(v is None for v in verdicts):
        add(Check("GEOFENCE", CheckStatus.BLOCKED, "no mission geofence loaded"))
    elif all(verdicts):
        add(Check("GEOFENCE", CheckStatus.PASS, "every taken-over waypoint is inside the fence"))
    else:
        add(Check("GEOFENCE", CheckStatus.FAIL,
                  f"{verdicts.count(False)} taken-over waypoint(s) outside the fence"))

    # overlap ---------------------------------------------------------------------
    if c.own_boundary and take:
        inside = sum(_inside(w.latitude, w.longitude, c.own_boundary) for w in take)
        add(Check("OVERLAP", CheckStatus.WARN if inside else CheckStatus.PASS,
                  f"{inside}/{len(take)} taken-over waypoints lie inside {c.drone_id}'s own "
                  "sector" if inside else "no overlap with the replacement's own sector",
                  inside))
    return checks, added_m, added_s


def worst(checks: list[Check]) -> CheckStatus:
    order = [CheckStatus.PASS, CheckStatus.WARN, CheckStatus.BLOCKED, CheckStatus.FAIL]
    return max((c.status for c in checks), key=order.index, default=CheckStatus.PASS)


# ---------------------------------------------------------------------------
# persistence boundary
# ---------------------------------------------------------------------------
class ReassignmentStore(Protocol):
    async def unfinished_sectors(self, drone_id: str) -> list[SectorWork]: ...
    async def mission_timing(self, mission_id: str) -> tuple[datetime | None, float | None]: ...
    async def mission_state(self, mission_id: str) -> str | None: ...
    async def save(self, proposal: Proposal) -> None: ...
    async def load_open(self) -> list[Proposal]: ...
    async def handover(self, proposal: Proposal) -> None: ...
    #: drone_ids of the mission's active members. ``None`` only from in-memory
    #: test stores that model no membership; the database store always answers.
    async def mission_member_ids(self, mission_id: str) -> set[str] | None: ...


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------
class SectorReassignmentService:
    def __init__(self, fleet: Any, commands: Any, geofence: Any, store: ReassignmentStore,
                 bus: EventBus, settings: Settings, energy: EnergyModelConfig) -> None:
        self._fleet = fleet
        self._commands = commands
        self._geofence = geofence
        self._store = store
        self._bus = bus
        self._settings = settings
        self._cfg = settings.reassignment
        self._energy = energy
        self.trackers: dict[str, ScoutTracker] = {}
        self.proposals: dict[str, Proposal] = {}
        self._marked: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.system_principal: TokenPrincipal | None = None
        self._started_mono: dict[str, float] = {}
        self._conflicts_raised: set[str] = set()
        #: Last ArduPilot safety-config read per scout (kept across link loss).
        self._last_config: dict[str, dict[str, Any]] = {}
        self._clearance_timing = ClearanceTiming(
            descent_mps=self._cfg.clearance_descent_mps,
            return_mps=self._cfg.clearance_return_mps,
            margin_s=self._cfg.clearance_margin_s,
            fs_gcs_timeout_s=self._cfg.clearance_fs_gcs_timeout_s)
        #: D2 check of the replacement before anything is uploaded:
        #: ``(mission_id, sector_ids, drone_id) -> outcome`` with ``accepted``,
        #: ``code`` and ``message``. Unset means execution is refused (fail closed).
        self.handover_check: Callable[..., Any] | None = None

    # -- lifecycle --------------------------------------------------------------
    async def start(self) -> None:
        await self._restore_availability()
        for proposal in await self._store.load_open():
            if proposal.state in (ProposalState.EXECUTING, ProposalState.AWAITING_HANDOVER,
                                  ProposalState.APPROVED):
                # Never resume a half-done mission change blindly after a restart.
                proposal.state = ProposalState.INTERRUPTED
                proposal.detail = ("GCS restarted during execution; the replacement's actual "
                                   "plan must be checked and the reassignment re-evaluated")
                proposal.log("INTERRUPTED_BY_RESTART")
                await self._persist(proposal)
                self._emit(proposal, proposal.detail)
            self.proposals[proposal.id] = proposal
        if self._cfg.enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="sector-reassignment")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:  # never let the monitor die silently
                logger.error("reassignment_tick_failed", error=str(exc), exc_info=True)
            await asyncio.sleep(self._cfg.interval_s)

    # -- evidence ----------------------------------------------------------------
    def _scouts(self) -> list[Any]:
        return [s for s in self._fleet.states.values() if s.role is DroneRole.SCOUT]

    def _tracked(self) -> list[Any]:
        """Aircraft whose availability is followed: scouts, and delivery
        aircraft (F5), whose loss or return the orchestrator must see too.
        Only a scout is ever a candidate for, or the subject of, a sector
        reassignment."""
        return [s for s in self._fleet.states.values()
                if s.role in (DroneRole.SCOUT, DroneRole.DELIVERY)]

    async def _evidence(self, state: Any) -> ScoutEvidence:
        battery = state.battery.value
        status = self._fleet.policy.status("battery", state.battery)
        pct = (battery.remaining_percent
               if battery is not None and str(status) != "NO_DATA" else None)
        work = await self._store.unfinished_sectors(state.drone_id)
        position = state.position.value
        home = state.home.value if hasattr(state, "home") else None
        return ScoutEvidence(
            autopilot_healthy=self._autopilot_healthy(state),
            drone_id=state.drone_id,
            connected=state.is_connected,
            degraded_link=str(state.connection_state) == "DEGRADED",
            contact_age_s=state.contact_age_s(),
            identity_verified=state.identity_verified,
            in_air=state.in_air.value,
            flight_mode=state.flight_mode.value,
            commanded_mode=state.commanded_mode,
            battery_pct=pct,
            battery_critical_pct=self._settings.safety.battery_critical_pct,
            has_unfinished_work=any(not s.completed for s in work),
            operator_marked_unavailable=self._marked.get(state.drone_id),
            altitude_m=position.relative_altitude_m if position else None,
            latitude=position.latitude if position else None,
            longitude=position.longitude if position else None,
            home_latitude=home.latitude if home else None,
            home_longitude=home.longitude if home else None,
        )

    async def _restore_availability(self) -> None:
        """M-1: trackers live in memory; resume each from its last recorded
        transition so a restart never hands a lost scout back as AVAILABLE."""
        history = getattr(self._store, "last_availability", None)
        if history is None:
            return
        records = await history()
        if not records:
            if records is None:
                logger.warning("availability_not_restored",
                               reason="history unavailable; trackers start fresh")
            return
        for drone_id, (recorded, at) in records.items():
            try:
                state = Availability(recorded)
            except ValueError:
                continue
            transition = self.tracker(drone_id).restore(state, at)
            if transition is not None:
                logger.warning("scout_availability_restored", drone_id=drone_id,
                               to=str(transition.to_state), recorded=recorded)
                self._bus.emit(EventType.SCOUT_AVAILABILITY_CHANGED, drone_id=drone_id,
                               mission_id=None,
                               payload={**transition.as_dict(),
                                        "message": f"{drone_id} {transition.to_state}: "
                                                   f"{transition.reason}"})

    def _autopilot_healthy(self, state: Any) -> bool | None:
        """M-6 (W-9): the autopilot's own report, not just the link. None when
        there is no fresh report. ``armable`` is not required: ArduPilot
        reports it false in flight."""
        health = getattr(state, "health", None)
        if health is None:
            return None
        try:
            if str(self._fleet.policy.status("health", health)) != "FRESH":
                return None
        except Exception:
            return None
        r = health.value
        if r is None:
            return None
        return bool(r.gyrometer_calibration_ok and r.accelerometer_calibration_ok
                    and r.magnetometer_calibration_ok and r.local_position_ok
                    and r.global_position_ok and r.home_position_ok)

    def tracker(self, drone_id: str) -> ScoutTracker:
        return self.trackers.setdefault(drone_id, ScoutTracker(drone_id, self._cfg))

    async def tick(self) -> None:
        async with self._lock:
            for state in self._tracked():
                if state.autopilot_config:
                    self._last_config[state.drone_id] = state.autopilot_config
                tracker = self.tracker(state.drone_id)
                transition = tracker.update(await self._evidence(state))
                if transition is not None:
                    self._bus.emit(EventType.SCOUT_AVAILABILITY_CHANGED, drone_id=state.drone_id,
                                   mission_id=state.mission_id,
                                   payload={**transition.as_dict(),
                                            "message": f"{state.drone_id} {transition.to_state}: "
                                                       f"{transition.reason}"})
                    logger.warning("scout_availability_changed", drone_id=state.drone_id,
                                   **{"from": str(transition.from_state),
                                      "to": str(transition.to_state)},
                                   reason=transition.reason)
                    if (transition.to_state is Availability.UNAVAILABLE
                            and state.role is DroneRole.SCOUT):
                        await self._propose(state.drone_id, transition.reason)
            await self._recheck_airspace_waits()
            await self._check_handovers()
            await self._check_conflicts()

    # -- operator inputs ---------------------------------------------------------
    def mark_unavailable(self, drone_id: str, reason: str) -> None:
        self._marked[drone_id.upper()] = reason

    def accept_recovery(self, drone_id: str, operator: str) -> dict[str, Any]:
        drone_id = drone_id.upper()
        self._marked.pop(drone_id, None)
        tracker = self.tracker(drone_id)
        try:
            tracker.accept_recovery(operator)
        except ValueError as exc:
            raise ConflictError(str(exc)) from exc
        return tracker.as_dict()

    # -- proposal ------------------------------------------------------------------
    def airspace_check(self, drone_id: str) -> Check:
        """Stage D4: is there evidence a lost (or handed-off) scout has left
        the area? The orchestrator holds the re-allocation of its work until
        this PASSes. Uses the last evidence seen while in contact."""
        drone_id = drone_id.upper()
        tracker = self.tracker(drone_id)
        check = failed_scout_clear(self._failed_scout(drone_id, tracker.reason))
        # R-3: lets the orchestrator tell a recorded clearance from newer contact.
        at = tracker.last_contact_at
        observed = dict(check.observed) if isinstance(check.observed, dict) else {}
        observed["last_contact_at"] = at.isoformat() if at else None
        return Check(check.code, check.status, check.reason, observed)

    async def _propose(self, failed: str, trigger: str) -> Proposal | None:
        sectors = [s for s in await self._store.unfinished_sectors(failed) if not s.completed]
        if not sectors:
            logger.info("scout_unavailable_without_work", drone_id=failed)
            return None
        orchestrated = getattr(self._store, "orchestrated", None)
        if orchestrated is not None and await orchestrated(sectors[0].mission_id):
            # Stage D4: the orchestrator releases the work on confirmation and
            # re-allocates it through D2 and the gated dispatch. A proposal
            # here would be a second, competing recovery path.
            logger.info("scout_unavailable_recovery_by_orchestrator", drone_id=failed,
                        mission_id=sectors[0].mission_id)
            return None
        existing = next((p for p in self.proposals.values()
                         if p.failed_drone_id == failed and p.state in OPEN_STATES), None)
        if existing is not None:
            return existing
        work = [remaining_work(s) for s in sectors]
        proposal = Proposal(id=uuid.uuid4().hex[:12], mission_id=sectors[0].mission_id,
                            failed_drone_id=failed, trigger=trigger,
                            state=ProposalState.PROPOSED, created_at=datetime.now(UTC),
                            sectors=[w.as_dict() for w in work])
        proposal.log("FAILURE_CONFIRMED", drone_id=failed, reason=trigger,
                     evidence=self.tracker(failed).last_evidence.as_dict()
                     if self.tracker(failed).last_evidence else None)
        proposal.log("PROGRESS_FROZEN", sectors=[
            {"sector": s.sector_code, "progress": s.progress,
             "observed_at": s.progress_observed_at.isoformat() if s.progress_observed_at
             else None} for s in sectors])
        await self._evaluate(proposal, work)
        self.proposals[proposal.id] = proposal
        try:
            await self._store.save(proposal)
        except PersistenceError as exc:
            # Not on record, so not decided: nothing is approved or executed.
            proposal.state = ProposalState.FAILED
            proposal.detail = (f"PERSISTENCE_FAILED: {exc.message}. Nothing was approved "
                               "or sent; unfinished work preserved, ownership unchanged.")
            proposal.log("FAILED", reason="PERSISTENCE_FAILED", error=exc.message)
            self._emit(proposal, f"reassignment {proposal.id} FAILED: proposal not persisted")
            logger.error("reassignment_failed", proposal=proposal.id,
                         reason="PERSISTENCE_FAILED")
            return proposal
        self.tracker(failed).reassignment_pending(proposal.id)
        self._emit(proposal, self._summary(proposal))
        await self._apply_autonomy(proposal)
        return proposal

    async def _apply_autonomy(self, proposal: Proposal) -> None:
        """The configured mode's decision on a freshly assessed proposal."""
        if proposal.state is ProposalState.PROPOSED and self._cfg.mode == "autonomous":
            if all(c["status"] == "PASS" for c in proposal.checks):
                proposal.decision = "AUTONOMOUS_POLICY"
                await self._execute(proposal, self.system_principal,
                                    decided_by="system (autonomous policy)")
            else:
                warned = [c for c in proposal.checks if c["status"] != "PASS"]
                proposal.state = ProposalState.BLOCKED
                proposal.detail = (
                    "autonomous policy approves only when every check passes; "
                    + "; ".join(f"{c['code']}: {c['reason']}" for c in warned)
                    + ". Unfinished work preserved.")
                proposal.log("BLOCKED", reason=proposal.detail, policy="autonomous")
                await self._persist(proposal)
                self._emit(proposal, f"reassignment {proposal.id} BLOCKED by policy")
        elif (proposal.state is ProposalState.PROPOSED and self._cfg.mode == "autonomous_sitl"
                and self._autonomous_allowed(proposal)):
            proposal.decision = "AUTONOMOUS_SITL"
            await self._execute(proposal, self.system_principal, decided_by="system (SITL)")

    @staticmethod
    def _waiting_only_for_timed_airspace(proposal: Proposal) -> bool:
        bad = [c for c in proposal.checks if c["status"] != "PASS"]
        return bool(bad) and all(
            c["code"] == "FAILED_SCOUT_CLEAR" and c["status"] == "WARN"
            and isinstance(c.get("observed"), dict) and "needed_s" in c["observed"]
            for c in bad)

    async def _recheck_airspace_waits(self) -> None:
        """R-3: an expected exit clears with time, so a proposal held only by a
        timed airspace wait is re-assessed in full once that time has passed.
        Propose mode is untouched (the operator decides); anything else that
        does not pass keeps the proposal where it is."""
        if self._cfg.mode == "propose":
            return
        for proposal in list(self.proposals.values()):
            pending = proposal.state is ProposalState.PROPOSED or (
                proposal.state is ProposalState.BLOCKED and proposal.decision == "PENDING"
                and proposal.decided_by is None
                and self._cfg.mode == "autonomous")
            if not pending or not self._waiting_only_for_timed_airspace(proposal):
                continue
            clear = failed_scout_clear(self._failed_scout(proposal.failed_drone_id,
                                                          proposal.trigger))
            if clear.status is not CheckStatus.PASS:
                continue
            sectors = [w for w in await self._store.unfinished_sectors(proposal.failed_drone_id)
                       if not w.completed]
            if not sectors:
                continue
            proposal.log("AIRSPACE_CLEARED_BY_TIME", reason=clear.reason)
            await self._evaluate(proposal, [remaining_work(w) for w in sectors])
            try:
                await self._store.save(proposal)
            except PersistenceError as exc:
                # The re-assessment gates an action: not on record, not acted on.
                logger.error("reassignment_reassessment_not_persisted", proposal=proposal.id,
                             error=exc.message)
                continue
            self._emit(proposal, self._summary(proposal))
            await self._apply_autonomy(proposal)

    def _autonomous_allowed(self, proposal: Proposal) -> bool:
        if proposal.replacement_drone_id is None:
            return False
        state = self._fleet.state(proposal.replacement_drone_id)
        all_pass = all(c["status"] == "PASS" for c in proposal.checks)
        return all_pass and state.command_scope == SITL_SCOPE

    async def _evaluate(self, proposal: Proposal, work: list[RemainingWork]) -> None:
        """Assess every other scout; pick the best feasible one deterministically."""
        started, max_s = await self._store.mission_timing(proposal.mission_id)
        elapsed = (datetime.now(UTC) - started).total_seconds() if started else None

        def inside(lat: float, lon: float) -> bool | None:
            if not self._geofence.has_fences(proposal.mission_id):
                return None
            from app.core.enums import GeofenceStatus

            return (self._geofence.evaluate(proposal.mission_id, lat, lon).status
                    is not GeofenceStatus.BREACHED)

        limits = MissionLimits(elapsed, max_s, inside,
                               mission_state=await self._store.mission_state(proposal.mission_id)
                               or "UNKNOWN")
        failed = self._failed_scout(proposal.failed_drone_id, proposal.trigger)
        results: list[tuple[str, list[Check], float, float | None, RemainingWork | None,
                            list[SectorWork]]] = []
        # Only the mission's own aircraft may take over its work.
        members = await self._store.mission_member_ids(proposal.mission_id)
        for state in self._scouts():
            if state.drone_id == proposal.failed_drone_id:
                continue
            if members is not None and state.drone_id not in members:
                continue
            own_sectors = [s for s in await self._store.unfinished_sectors(state.drone_id)
                           if not s.completed]
            own = remaining_work(own_sectors[0], alive=True) if own_sectors else None
            ctx = self._candidate(state, own, own_sectors[0].boundary if own_sectors else [])
            checks, added_m, added_s = assess(ctx, work, limits, self._settings, self._energy,
                                              failed)
            results.append((state.drone_id, checks, added_m, added_s, own, own_sectors))
            proposal.candidates[state.drone_id] = [c.as_dict() for c in checks]
        order = [CheckStatus.PASS, CheckStatus.WARN, CheckStatus.BLOCKED, CheckStatus.FAIL]
        results.sort(key=lambda r: (order.index(worst(r[1])), r[2], r[0]))
        if not results:
            proposal.state = ProposalState.BLOCKED
            proposal.detail = "no other scout exists to take over; work preserved"
            proposal.log("BLOCKED", reason=proposal.detail)
            return
        drone_id, checks, added_m, added_s, own, own_sectors = results[0]
        verdict = worst(checks)
        proposal.replacement_drone_id = drone_id
        proposal.checks = [c.as_dict() for c in checks]
        proposal.added_distance_m = round(added_m, 1)
        proposal.added_time_s = round(added_s, 1) if added_s is not None else None
        proposal.own_remaining = own.as_dict() if own else None
        plan: list[WaypointWork] = []
        proposal.segments = []
        if own and own_sectors:
            proposal.segments.append({"sector_id": own.sector_id, "drone_id": drone_id,
                                      "start": 0, "end": len(own.remaining),
                                      "offset": own.resume_index, "total": own.total_waypoints})
            plan += own.remaining
        for w in work:
            proposal.segments.append({"sector_id": w.sector_id, "drone_id": drone_id,
                                      "start": len(plan), "end": len(plan) + len(w.remaining),
                                      "offset": w.resume_index, "total": w.total_waypoints})
            plan += w.remaining
        proposal.plan = [asdict(p) for p in plan]
        if verdict in (CheckStatus.FAIL, CheckStatus.BLOCKED):
            proposal.state = ProposalState.BLOCKED
            failing = [c for c in checks if c.status in (CheckStatus.FAIL, CheckStatus.BLOCKED)]
            proposal.detail = (f"no scout can safely take over; best candidate {drone_id}: "
                               + "; ".join(f"{c.code}: {c.reason}" for c in failing)
                               + ". Unfinished work preserved; operator decision required.")
            proposal.log("BLOCKED", reason=proposal.detail)
        else:
            proposal.state = ProposalState.PROPOSED
            proposal.log("PROPOSED", replacement=drone_id, verdict=str(verdict))

    def _failed_scout(self, drone_id: str, trigger: str) -> FailedScout:
        # Last state seen while in contact (the live values are cleared on loss).
        e = self.tracker(drone_id).last_contact_evidence
        state = self._fleet.state(drone_id)
        config = state.autopilot_config or self._last_config.get(drone_id) or {}
        items = {r.get("param"): r for r in config.get("items", [])}
        row = items.get("FS_GCS_ENABLE")
        timeout_row = items.get("FS_GCS_TIMEOUT")
        at = self.tracker(drone_id).last_contact_at
        distance = None
        if e is not None and None not in (e.latitude, e.longitude, e.home_latitude,
                                          e.home_longitude):
            distance = haversine_m(e.latitude, e.longitude,  # type: ignore[arg-type]
                                   e.home_latitude, e.home_longitude)  # type: ignore[arg-type]
        timeout = timeout_row.get("value") if timeout_row else None
        return FailedScout(
            drone_id=drone_id, trigger=trigger,
            in_air=e.in_air if e else None, flight_mode=e.flight_mode if e else None,
            fs_gcs_enable=row.get("value") if row else None,
            fs_gcs_status=row.get("status") if row else None,
            # RescueSwarm sends a GCS heartbeat only on a confirmed SITL link.
            gcs_heartbeat_sent=state.command_scope == SITL_SCOPE,
            contact_age_s=(max(0.0, (datetime.now(UTC) - at).total_seconds())
                           if at is not None else None),
            altitude_m=e.altitude_m if e else None, distance_home_m=distance,
            fs_gcs_timeout_s=float(timeout) if isinstance(timeout, (int, float)) else None,
            timing=self._clearance_timing)

    def _candidate(self, state: Any, own: RemainingWork | None,
                   boundary: list[tuple[float, float]]) -> CandidateContext:
        battery = state.battery.value
        status = self._fleet.policy.status("battery", state.battery)
        position = state.position.value
        home = state.home.value if hasattr(state, "home") else None
        return CandidateContext(
            drone_id=state.drone_id, role=state.role,
            availability=self.tracker(state.drone_id).state,
            connected=state.is_connected, identity_verified=state.identity_verified,
            contact_age_s=state.contact_age_s(), in_air=state.in_air.value,
            flight_mode=state.flight_mode.value,
            battery_pct=(battery.remaining_percent
                         if battery is not None and str(status) != "NO_DATA" else None),
            position=(position.latitude, position.longitude) if position else None,
            home=(home.latitude, home.longitude) if home else None,
            blocked_commands=command_blocks(
                state.drone_id, state.link_supported_commands,
                state.identity.autopilot if state.identity else None, state.command_scope),
            command_scope=state.command_scope, own_remaining=own, own_boundary=boundary)

    # -- decisions -----------------------------------------------------------------
    async def approve(self, proposal_id: str, principal: TokenPrincipal) -> Proposal:
        proposal = self._get(proposal_id)
        if proposal.state is not ProposalState.PROPOSED:
            raise ConflictError(f"Proposal is {proposal.state}; only PROPOSED can be approved")
        # Re-validate now: the situation may have changed since it was proposed.
        sectors = [s for s in await self._store.unfinished_sectors(proposal.failed_drone_id)
                   if not s.completed]
        await self._evaluate(proposal, [remaining_work(s) for s in sectors])
        if proposal.state is not ProposalState.PROPOSED:
            await self._store.save(proposal)  # PersistenceError reaches the operator (503)
            self._emit(proposal, f"approval refused on re-check: {proposal.detail}")
            return proposal
        proposal.decision = "OPERATOR"
        await self._execute(proposal, principal, decided_by=principal.username)
        return proposal

    async def reject(self, proposal_id: str, principal: TokenPrincipal, reason: str) -> Proposal:
        proposal = self._get(proposal_id)
        if proposal.state not in (ProposalState.PROPOSED, ProposalState.BLOCKED,
                                  ProposalState.INTERRUPTED):
            raise ConflictError(f"Proposal is {proposal.state}; it cannot be rejected now")
        before = Proposal.from_dict(proposal.as_dict())
        proposal.state = ProposalState.REJECTED
        proposal.decided_by, proposal.decided_at = principal.username, datetime.now(UTC)
        proposal.detail = f"rejected: {reason}"
        proposal.log("REJECTED", by=principal.username, reason=reason)
        try:
            await self._store.save(proposal)
        except PersistenceError:
            self.proposals[proposal.id] = before  # the rejection is not on record
            raise
        self._emit(proposal, f"reassignment {proposal.id} rejected by {principal.username}")
        return proposal

    async def reevaluate(self, proposal_id: str) -> Proposal:
        """Operator asks for a fresh assessment of a BLOCKED/INTERRUPTED proposal."""
        old = self._get(proposal_id)
        if old.state not in (ProposalState.BLOCKED, ProposalState.INTERRUPTED):
            raise ConflictError(f"Proposal is {old.state}; nothing to re-evaluate")
        previous_state = old.state
        old.state = ProposalState.SUPERSEDED
        old.log("SUPERSEDED")
        try:
            await self._store.save(old)
        except PersistenceError:
            old.state = previous_state
            old.audit.pop()
            raise
        new = await self._propose(old.failed_drone_id, f"re-evaluation of {old.id}")
        if new is None:
            raise ConflictError("No unfinished work remains for this scout")
        return new

    def _get(self, proposal_id: str) -> Proposal:
        try:
            return self.proposals[proposal_id]
        except KeyError:
            from app.core.exceptions import NotFoundError

            raise NotFoundError(f"No reassignment proposal {proposal_id}") from None

    # -- execution -------------------------------------------------------------------
    async def _execute(self, proposal: Proposal, principal: TokenPrincipal | None,
                       decided_by: str) -> None:
        try:
            self._commands.require_execution_authorization(
                CommandType.UPLOAD_MISSION, uuid.UUID(proposal.mission_id)
            )
        except GCSError as exc:
            # Approved, but this station may not move aircraft: the decision is
            # recorded, nothing is sent, ownership stays where it was.
            proposal.decided_by, proposal.decided_at = decided_by, datetime.now(UTC)
            proposal.log("APPROVED", by=decided_by, decision=proposal.decision)
            return await self._fail(proposal, f"execution not authorised: {exc.message}")
        drone = proposal.replacement_drone_id
        if drone is None:
            return await self._fail(proposal, "no replacement aircraft")
        proposal.decided_by, proposal.decided_at = decided_by, datetime.now(UTC)
        proposal.log("APPROVED", by=decided_by, decision=proposal.decision)
        # D2 is the authority on whether the replacement may take this work
        # (the geometric assessment above only judges feasibility). Checked
        # before anything is uploaded; no check configured means no execution.
        if self.handover_check is None:
            return await self._fail(proposal, "no D2 handover check configured; not executed")
        sector_ids = [uuid.UUID(seg["sector_id"]) for seg in proposal.segments] or [
            uuid.UUID(s["sector_id"]) for s in proposal.sectors]
        try:
            verdict = await self.handover_check(uuid.UUID(proposal.mission_id), sector_ids, drone)
        except Exception as exc:  # unknown is not approval
            return await self._fail(proposal, f"D2 handover check failed: {exc}")
        proposal.log("D2_HANDOVER_CHECK", accepted=verdict.accepted, code=verdict.code,
                     message=verdict.message)
        if not verdict.accepted:
            return await self._fail(proposal, f"D2 refused {drone}: {verdict.message}")
        proposal.state = ProposalState.EXECUTING
        try:
            await self._store.save(proposal)
        except PersistenceError as exc:
            # The approval is not on record: nothing may be uploaded.
            proposal.state = ProposalState.FAILED
            proposal.detail = (f"PERSISTENCE_FAILED: {exc.message}. Nothing was uploaded; "
                               "unfinished work preserved, ownership unchanged.")
            proposal.log("FAILED", reason="PERSISTENCE_FAILED", error=exc.message)
            await self._persist(proposal)
            self._emit(proposal, f"reassignment {proposal.id} FAILED: approval not persisted")
            logger.error("reassignment_failed", proposal=proposal.id,
                         reason="PERSISTENCE_FAILED")
            return None
        items = [MissionItemSpec(latitude=w["latitude"], longitude=w["longitude"],
                                 relative_altitude_m=w["relative_altitude_m"],
                                 speed_mps=w.get("speed_mps"),
                                 acceptance_radius_m=w.get("acceptance_radius_m"))
                 for w in proposal.plan]
        mission_uuid = uuid.UUID(proposal.mission_id)
        try:
            upload = await self._commands.execute(
                drone_id=drone, command_type=CommandType.UPLOAD_MISSION, principal=principal,
                mission_id=mission_uuid, parameters={"items": items},
                idempotency_key=f"reassign:{proposal.id}:upload")
        except GCSError as exc:
            return await self._fail(proposal, f"mission upload refused: {exc}")
        proposal.log("UPLOAD", state=str(upload.state), result=upload.result_code,
                     detail=upload.detail)
        if not (upload.acknowledged and upload.state is CommandState.ACKNOWLEDGED):
            return await self._fail(
                proposal, f"mission upload not accepted: {upload.result_code} {upload.detail}")
        try:
            start = await self._commands.execute(
                drone_id=drone, command_type=CommandType.START_MISSION, principal=principal,
                mission_id=mission_uuid, idempotency_key=f"reassign:{proposal.id}:start")
        except GCSError as exc:
            return await self._fail(proposal, f"start refused: {exc}")
        proposal.log("START", state=str(start.state), result=start.result_code)
        if start.state is not CommandState.COMPLETED:
            return await self._fail(proposal, f"start not confirmed: {start.result_code} "
                                              f"{start.detail}")
        proposal.state = ProposalState.AWAITING_HANDOVER
        proposal.started_at = datetime.now(UTC)
        self._started_mono[proposal.id] = time.monotonic()
        if not await self._persist(proposal):
            # The aircraft did start: say so rather than pretend otherwise. The
            # command records (idempotency keys) hold the outcome; the handover
            # check continues from memory and re-saves.
            proposal.log("PERSISTENCE_UNCERTAIN", after="START")
        self._emit(proposal, f"{drone} uploaded and started the takeover plan "
                             f"({len(items)} waypoints); waiting for telemetry evidence")

    async def _check_handovers(self) -> None:
        for proposal in list(self.proposals.values()):
            if proposal.state is not ProposalState.AWAITING_HANDOVER:
                continue
            state = self._fleet.state(proposal.replacement_drone_id)
            progress = state.mission_progress.value
            flying = meaning(state.flight_mode.value) is ModeMeaning.PLAN
            # Only progress reported *after* the new plan was started counts: an
            # older report of a plan with the same length proves nothing.
            since = self._started_mono.get(proposal.id)
            at = state.mission_progress.monotonic_at
            fresh = since is not None and at is not None and at > since
            if (progress is not None and progress.total == len(proposal.plan) and flying
                    and state.is_connected and fresh):
                try:
                    await self._store.handover(proposal)
                except HandoverRefusedError as exc:
                    await self._fail(proposal, f"replacement is flying the takeover plan but "
                                               f"D2 refused the handover ({exc.message}); "
                                               "ownership NOT moved; recovery required")
                    continue
                except PersistenceError as exc:
                    logger.error("reassignment_handover_not_recorded", proposal=proposal.id,
                                 error=exc.message)
                    continue  # nothing moved; retried next tick until the timeout
                proposal.state = ProposalState.HANDOVER_CONFIRMED
                proposal.completed_at = datetime.now(UTC)
                proposal.log("HANDOVER_CONFIRMED", progress=[progress.current, progress.total],
                             flight_mode=state.flight_mode.value)
                self.tracker(proposal.failed_drone_id).reassigned(proposal.id)
                await self._persist(proposal)
                self._emit(proposal, f"{proposal.replacement_drone_id} is flying the takeover "
                                     f"plan (progress {progress.current}/{progress.total}); "
                                     "sector ownership moved")
            elif (proposal.started_at and (datetime.now(UTC) - proposal.started_at)
                  .total_seconds() > self._cfg.handover_timeout_s):
                await self._fail(proposal, "replacement was not observed flying the new plan "
                                           f"within {self._cfg.handover_timeout_s:.0f}s")

    async def _check_conflicts(self) -> None:
        """A lost scout that reappears still flying its plan over reassigned work.

        Raised once per proposal, to the operator; nothing is commanded.
        """
        for p in self.proposals.values():
            if p.state not in (ProposalState.AWAITING_HANDOVER,
                               ProposalState.HANDOVER_CONFIRMED, ProposalState.EXECUTING):
                continue
            if p.id in self._conflicts_raised:
                continue
            s = self._fleet.state(p.failed_drone_id)
            if (s.is_connected and s.in_air.value is True
                    and meaning(s.flight_mode.value) is ModeMeaning.PLAN):
                self._conflicts_raised.add(p.id)
                msg = (f"CONFLICT: {p.failed_drone_id} is back and still flying its plan "
                       f"({s.flight_mode.value}) while its work was handed to "
                       f"{p.replacement_drone_id}. Two scouts may be over the same area at the "
                       "same altitude -- hold or return one of them now.")
                p.log("RECOVERED_SCOUT_STILL_ON_OLD_PLAN", flight_mode=s.flight_mode.value)
                await self._persist(p)
                self._emit(p, msg)
                logger.error("reassignment_airspace_conflict", proposal=p.id,
                             drone_id=p.failed_drone_id)

    async def _fail(self, proposal: Proposal, reason: str) -> None:
        proposal.state = ProposalState.FAILED
        proposal.detail = f"{reason}. Unfinished work preserved; ownership unchanged."
        proposal.log("FAILED", reason=reason)
        await self._persist(proposal)
        self._emit(proposal, f"reassignment {proposal.id} FAILED: {reason}")
        logger.error("reassignment_failed", proposal=proposal.id, reason=reason)

    async def _persist(self, proposal: Proposal) -> bool:
        """Save a record that follows an outcome already decided (a failure, an
        interruption). Its loss is logged, never silent; nothing downstream
        acts on it. Decisions that gate an action use ``store.save`` directly."""
        try:
            await self._store.save(proposal)
        except PersistenceError as exc:
            logger.error("reassignment_record_not_persisted", proposal=proposal.id,
                         state=str(proposal.state), error=exc.message)
            return False
        return True

    # -- reporting ---------------------------------------------------------------------
    def _summary(self, p: Proposal) -> str:
        if p.state is ProposalState.BLOCKED:
            return (f"{p.failed_drone_id} unavailable ({p.trigger}); "
                    f"reassignment BLOCKED: {p.detail}")
        return (f"{p.failed_drone_id} unavailable ({p.trigger}); proposed: "
                f"{p.replacement_drone_id} takes over {len(p.plan)} waypoints "
                f"(+{(p.added_distance_m or 0) / 1000:.2f} km)")

    def _emit(self, p: Proposal, message: str) -> None:
        self._bus.emit(EventType.SECTOR_REASSIGNMENT_UPDATED, drone_id=p.failed_drone_id,
                       mission_id=p.mission_id,
                       payload={"proposal_id": p.id, "state": str(p.state),
                                "replacement": p.replacement_drone_id, "message": message})

    def availability(self) -> list[dict[str, Any]]:
        return [self.tracker(s.drone_id).as_dict() for s in self._scouts()]

    def list_proposals(self, mission_id: str | None = None) -> list[dict[str, Any]]:
        items = [p for p in self.proposals.values()
                 if mission_id is None or p.mission_id == mission_id]
        return [p.as_dict() for p in sorted(items, key=lambda p: p.created_at, reverse=True)]

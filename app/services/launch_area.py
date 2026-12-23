"""Stage 1A: the one shared launch area.

NIDAR 2026-27: every aircraft takes off from and lands in one 12 ft x 12 ft
(3.7 m) square, so pads are 1-2 m apart. Two aircraft climbing out of it
together, or one climbing while another comes down into it, is the collision
this module exists to prevent. Airborne separation (``separation.py``) is not
replaced: it keeps checking every planned flight as before.

What it owns:

* **One reservation.** Only the holder may arm and take off. A reservation is
  granted only when the area is *shown* clear (``assess``), never because a
  timer ran out or a message stopped arriving.
* **Release only on evidence.** The holder's reservation ends when its
  TAKEOFF is verified at the commanded height (the clearance rule the user
  approved on 2026-12-22: "reached its takeoff height"), or when the aircraft
  is seen disarmed on the ground again. A takeoff that was not confirmed
  leaves the area CLEARANCE_PENDING until telemetry shows one of the two.
* **A deterministic queue.** Requests are ordered by purpose (a mission start
  first, then deliveries, re-looks, search), then by when they were first
  made, then by aircraft id only as the last tie-break. No aircraft name
  decides anything.
* **Landing priority.** An aircraft returning or landing (ArduPilot lands by
  itself at the end of every plan) holds the area until it is seen disarmed
  on the ground; no launch is granted meanwhile. The GCS cannot put two
  landings in order -- that needs per-aircraft holding points and heights,
  which the flight team has not approved -- so two at once are reported, not
  sequenced.
* **Unknown is not clear.** An aircraft whose link is down, or whose flight
  state is not current, blocks the area.

Abort and Recall never ask this module for anything.

The horizontal and vertical distances used to decide whether an airborne
aircraft is "above the launch area" are the existing delivery separation
settings. They are UNVALIDATED configuration assumptions (the flight team has
not approved them) and every reason that uses them says so.
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.core.enums import TelemetryStatus
from app.core.geo import haversine_m
from app.core.logging import get_logger
from app.drone.flight_modes import ModeMeaning, meaning

logger = get_logger(__name__)


class AreaState(StrEnum):
    AVAILABLE = "AVAILABLE"
    RESERVED = "RESERVED"
    OCCUPIED = "OCCUPIED"
    CLEARANCE_PENDING = "CLEARANCE_PENDING"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


class Purpose(StrEnum):
    """Why an aircraft wants to take off; the order is the queue priority."""

    START = "START"
    DELIVERY = "DELIVERY"
    RELOOK = "RELOOK"
    SEARCH = "SEARCH"


_PRIORITY = {Purpose.START: 0, Purpose.DELIVERY: 1, Purpose.RELOOK: 2, Purpose.SEARCH: 3}

#: Worst first: the area's state is the worst any aircraft gives it.
_SEVERITY = {AreaState.AVAILABLE: 0, AreaState.RESERVED: 1, AreaState.OCCUPIED: 2,
             AreaState.CLEARANCE_PENDING: 3, AreaState.UNKNOWN: 4, AreaState.BLOCKED: 5}

UNVALIDATED = "unvalidated separation assumption"


@dataclass(frozen=True, slots=True)
class Blocker:
    drone_id: str
    state: AreaState
    reason: str
    observed: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"drone_id": self.drone_id, "state": str(self.state), "reason": self.reason,
                "observed": self.observed}


@dataclass(frozen=True, slots=True)
class Assessment:
    """What the area looks like to one aircraft about to launch."""

    state: AreaState
    blockers: tuple[Blocker, ...] = ()

    @property
    def clear(self) -> bool:
        return self.state is AreaState.AVAILABLE

    @property
    def reason(self) -> str:
        if not self.blockers:
            return "clear"
        return "; ".join(f"{b.drone_id}: {b.reason}" for b in self.blockers)


@dataclass(frozen=True, slots=True)
class Geometry:
    """The distances that decide "above the launch area" (UNVALIDATED)."""

    horizontal_m: float
    vertical_m: float


def _current(policy: Any, stream: str, value: Any) -> bool:
    return policy.status(stream, value) is TelemetryStatus.FRESH


def _observed(state: Any) -> dict[str, Any]:
    pos = state.position.value
    return {
        "connected": bool(getattr(state, "is_connected", False)),
        "armed": state.armed.value, "in_air": state.in_air.value,
        "mode": state.flight_mode.value,
        "relative_altitude_m": (round(pos.relative_altitude_m, 1)
                                if pos is not None and pos.relative_altitude_m is not None
                                else None),
    }


def occupancy(
    drone_id: str, state: Any, policy: Any, pad: tuple[float, float] | None,
    climb_to_m: float | None, geometry: Geometry,
) -> Blocker | None:
    """How one *other* aircraft uses the launch area; None when it does not.

    ``pad``: where the launching aircraft stands (None for the area view,
    where any airborne aircraft near any pad counts). ``climb_to_m``: the
    height the launch climbs to; None (not known) = no height is clear."""
    if state is None:
        return Blocker(drone_id, AreaState.UNKNOWN, "no runtime state for this aircraft")
    seen = _observed(state)
    if not state.is_connected:
        return Blocker(drone_id, AreaState.BLOCKED,
                       "link lost; not shown clear of the launch area", seen)
    if not (_current(policy, "armed", state.armed) and _current(policy, "in_air", state.in_air)):
        return Blocker(drone_id, AreaState.UNKNOWN,
                       "armed or in-air state is not current", seen)
    if state.in_air.value is False:
        if state.armed.value is False:
            return None                              # parked on its pad
        return Blocker(drone_id, AreaState.OCCUPIED, "armed on its pad", seen)
    mode = meaning(state.flight_mode.value) if _current(
        policy, "flight_mode", state.flight_mode) else None
    if mode is None:
        return Blocker(drone_id, AreaState.UNKNOWN, "airborne; flight mode is not current", seen)
    if mode in (ModeMeaning.RETURNING, ModeMeaning.LANDING):
        return Blocker(drone_id, AreaState.CLEARANCE_PENDING,
                       "returning or landing; it has the area until it is seen disarmed "
                       "on the ground", seen)
    pos = state.position.value
    if (pos is None or pos.relative_altitude_m is None
            or not _current(policy, "position", state.position)):
        return Blocker(drone_id, AreaState.UNKNOWN, "airborne; position is not current", seen)
    if pad is None:
        return None
    distance = haversine_m(pad[0], pad[1], pos.latitude, pos.longitude)
    ceiling = math.inf if climb_to_m is None else climb_to_m + geometry.vertical_m
    if distance < geometry.horizontal_m and pos.relative_altitude_m < ceiling:
        return Blocker(
            drone_id, AreaState.OCCUPIED,
            f"airborne {distance:.1f} m from the pad at {pos.relative_altitude_m:.1f} m, "
            f"inside the climb ({geometry.horizontal_m:g} m / {geometry.vertical_m:g} m, "
            f"{UNVALIDATED})", {**seen, "distance_m": round(distance, 1)})
    return None


def _pad(state: Any) -> tuple[float, float] | None:
    """Where an aircraft's pad is: its position while on the ground, else its
    home (both as last reported)."""
    if state is None:
        return None
    pos = state.position.value
    if state.in_air.value is False and pos is not None:
        return (pos.latitude, pos.longitude)
    home = getattr(getattr(state, "home", None), "value", None)
    return (home.latitude, home.longitude) if home is not None else None


def own_readiness(drone_id: str, state: Any, policy: Any) -> Blocker | None:
    """The launching aircraft must itself be known: connected, current,
    disarmed on the ground, with a current position (its pad)."""
    if state is None:
        return Blocker(drone_id, AreaState.UNKNOWN, "no runtime state for this aircraft")
    seen = _observed(state)
    if not state.is_connected:
        return Blocker(drone_id, AreaState.BLOCKED, "its own link is down", seen)
    if not (_current(policy, "armed", state.armed) and _current(policy, "in_air", state.in_air)
            and _current(policy, "position", state.position)
            and state.position.value is not None):
        return Blocker(drone_id, AreaState.UNKNOWN, "its own state or position is not current",
                       seen)
    if state.in_air.value is not False or state.armed.value is not False:
        return Blocker(drone_id, AreaState.OCCUPIED,
                       "it is not disarmed on the ground", seen)
    return None


def assess(
    drone_id: str, members: Iterable[str], state_of: Callable[[str], Any], policy: Any,
    climb_to_m: float | None, geometry: Geometry,
) -> Assessment:
    """The launch area as seen by ``drone_id`` about to climb to ``climb_to_m``."""
    me = state_of(drone_id)
    blockers: list[Blocker] = []
    own = own_readiness(drone_id, me, policy)
    if own is not None:
        blockers.append(own)
    pad = None
    if me is not None and me.position.value is not None:
        pad = (me.position.value.latitude, me.position.value.longitude)
    for other in sorted(set(members) - {drone_id}):
        found = occupancy(other, state_of(other), policy, pad, climb_to_m, geometry)
        if found is not None:
            blockers.append(found)
    if not blockers:
        return Assessment(AreaState.AVAILABLE)
    worst = max(blockers, key=lambda b: _SEVERITY[b.state]).state
    return Assessment(worst, tuple(blockers))


# ---------------------------------------------------------------------------
# the reservation and the queue
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class Reservation:
    drone_id: str
    purpose: Purpose
    mission_id: str | None
    climb_to_m: float | None
    phase: AreaState                   # RESERVED, OCCUPIED or CLEARANCE_PENDING
    granted_at: float
    granted_wall: datetime
    reason: str = ""

    def as_dict(self, now: float) -> dict[str, Any]:
        return {"drone_id": self.drone_id, "purpose": str(self.purpose),
                "mission_id": self.mission_id, "climb_to_m": self.climb_to_m,
                "phase": str(self.phase), "granted_at": self.granted_wall.isoformat(),
                "age_s": round(now - self.granted_at, 1), "reason": self.reason}


@dataclass(slots=True)
class Request:
    drone_id: str
    purpose: Purpose
    mission_id: str | None
    first_at: float
    first_wall: datetime
    last_at: float
    reason: str = ""
    own_problem: bool = False          # it is held up by its own state, not the area

    def key(self) -> tuple[int, float, str]:
        return (_PRIORITY[self.purpose], self.first_at, self.drone_id)

    def as_dict(self, now: float, position: int) -> dict[str, Any]:
        return {"drone_id": self.drone_id, "purpose": str(self.purpose),
                "position": position, "waiting_s": round(now - self.first_at, 1),
                "since": self.first_wall.isoformat(), "reason": self.reason}


@dataclass(frozen=True, slots=True)
class Grant:
    granted: bool
    reason: str
    assessment: Assessment | None = None
    duplicate: bool = False
    waited_s: float = 0.0


class LaunchArea:
    """The single owner of the launch area (one per GCS: there is one area)."""

    def __init__(
        self, fleet: Any, geometry: Geometry, *, events: Any | None = None, bus: Any | None = None,
        request_ttl_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
        history: int = 200,
    ) -> None:
        self._fleet = fleet
        self.geometry = geometry
        self._events = events
        self._bus = bus
        self._ttl = request_ttl_s
        self._clock = clock
        self.holder: Reservation | None = None
        self._waiting: dict[str, Request] = {}
        self.history: deque[dict[str, Any]] = deque(maxlen=history)
        #: Returning/landing aircraft last seen, to report two at once once.
        self._landing: set[str] = set()
        self._last_state: AreaState | None = None
        #: One request at a time: read the holder and set it with nothing between.
        self._lock = asyncio.Lock()
        self._writes: set[asyncio.Task[None]] = set()

    # -- helpers ---------------------------------------------------------
    def _state_of(self, drone_id: str) -> Any:
        try:
            return self._fleet.state(drone_id)
        except Exception:
            return None

    @property
    def _policy(self) -> Any:
        return self._fleet.policy

    def _queue(self) -> list[Request]:
        now = self._clock()
        for drone_id in [d for d, r in self._waiting.items() if now - r.last_at > self._ttl]:
            del self._waiting[drone_id]          # stopped asking: leaves the queue (fairness only)
        return sorted(self._waiting.values(), key=Request.key)

    def _record(self, transition: str, drone_id: str | None, message: str, *,
                mission_id: str | None, severity: str = "INFO", **data: Any) -> None:
        """Kept in memory and logged at once; written to the mission timeline
        in the background. Never awaited on the launch path: a caller may hold
        the mission row locked (dispatch), and the event's own insert waits for
        that lock -- awaiting it here would deadlock (found in LQ testing)."""
        entry = {"at": datetime.now(UTC).isoformat(), "transition": transition,
                 "drone_id": drone_id, "message": message, "mission_id": mission_id, **data}
        self.history.append(entry)
        logger.info("launch_area", **{k: v for k, v in entry.items() if k != "at"})
        if self._bus is not None:
            try:
                from app.realtime.event_bus import EventType
                self._bus.emit(EventType.LAUNCH_AREA_UPDATED, mission_id=mission_id,
                               payload=entry)
            except Exception:  # pragma: no cover - the bus never decides safety
                logger.warning("launch_area_bus_failed")
        if self._events is not None:
            try:
                task = asyncio.get_running_loop().create_task(
                    self._persist(transition, message, severity, mission_id, entry))
            except RuntimeError:     # no running loop: the log keeps it
                return
            self._writes.add(task)
            task.add_done_callback(self._writes.discard)

    async def _persist(self, transition: str, message: str, severity: str,
                       mission_id: str | None, entry: dict[str, Any]) -> None:
        try:
            from app.core.enums import AlertSeverity
            await self._events.record(
                event_type="LAUNCH_AREA", message=f"{transition}: {message}"[:500],
                severity=AlertSeverity(severity),
                mission_id=uuid.UUID(mission_id) if mission_id else None, data=entry)
        except Exception as exc:  # the audit is best effort; the log keeps it
            logger.warning("launch_area_event_not_recorded", error=str(exc))

    # -- the holder --------------------------------------------------------
    async def _refresh_holder(self) -> None:
        """A holder waiting for evidence is released only on that evidence."""
        h = self.holder
        if h is None or h.phase is not AreaState.CLEARANCE_PENDING:
            return
        state = self._state_of(h.drone_id)
        if state is None or not state.is_connected:
            return
        policy = self._policy
        if not (_current(policy, "armed", state.armed)
                and _current(policy, "in_air", state.in_air)):
            return
        if state.in_air.value is False and state.armed.value is False:
            await self._release(h, "seen disarmed on the ground")
            return
        pos = state.position.value
        if h.climb_to_m is None:
            return            # no height to be seen at: only "disarmed on the ground" clears
        tolerance = max(1.0, 0.1 * h.climb_to_m)
        if (state.in_air.value is True and pos is not None and pos.relative_altitude_m is not None
                and _current(policy, "position", state.position)
                and pos.relative_altitude_m >= h.climb_to_m - tolerance):
            await self._release(h, f"seen at {pos.relative_altitude_m:.1f} m, its takeoff height")

    async def _release(self, h: Reservation, evidence: str) -> None:
        if self.holder is not h:
            return
        self.holder = None
        self._record("RELEASED", h.drone_id, f"{h.drone_id} released the launch area: "
                           f"{evidence}", mission_id=h.mission_id,
                           held_s=round(self._clock() - h.granted_at, 1))

    async def _watch_landings(self, members: Iterable[str],
                              mission_id: str | None = None) -> None:
        """A returning or landing aircraft is tracked until it is seen
        disarmed on the ground (LANDING_VERIFIED) or flying on in another
        mode (LANDING_LEFT); touched down but still armed, or not current,
        it stays tracked."""
        landing = set(self._landing)
        verified: list[str] = []
        left: list[str] = []
        for d in members:
            state = self._state_of(d)
            if state is None or not state.is_connected:
                continue
            mode = meaning(state.flight_mode.value)
            if state.in_air.value is True and mode in (ModeMeaning.RETURNING,
                                                       ModeMeaning.LANDING):
                landing.add(d)
            elif d in landing and state.in_air.value is False and state.armed.value is False:
                landing.discard(d)
                verified.append(d)
            elif d in landing and state.in_air.value is True:
                landing.discard(d)
                left.append(d)
        for d in sorted(landing - self._landing):
            self._record("LANDING_REQUEST", d, f"{d} is returning or landing: it has the "
                               "launch area until seen disarmed on the ground",
                               mission_id=mission_id)
        for d in sorted(verified):
            self._record("LANDING_VERIFIED", d, f"{d} seen disarmed on the ground",
                               mission_id=mission_id)
        for d in sorted(left):
            self._record("LANDING_LEFT", d, f"{d} is flying on in another mode; no "
                               "longer landing", mission_id=mission_id, severity="WARNING")
        if len(landing) > 1 and landing != self._landing:
            self._record(
                "LANDING_CONFLICT", None,
                f"{', '.join(sorted(landing))} are returning or landing at the same time; the "
                "GCS cannot put landings in order (per-aircraft holding points and heights are "
                "a flight-team decision)", mission_id=mission_id, severity="WARNING",
                aircraft=sorted(landing))
        self._landing = landing

    # -- the queue ---------------------------------------------------------
    async def request(
        self, drone_id: str, members: Iterable[str], *, purpose: Purpose,
        climb_to_m: float | None, mission_id: str | None = None,
    ) -> Grant:
        """Ask once, without waiting: granted, or why not (and the request
        stays queued while it is repeated)."""
        async with self._lock:
            return await self._request(drone_id, list(members), purpose, climb_to_m,
                                       mission_id)

    async def _request(self, drone_id: str, members: list[str], purpose: Purpose,
                       climb_to_m: float | None, mission_id: str | None) -> Grant:
        now = self._clock()
        await self._refresh_holder()
        await self._watch_landings(members, mission_id)
        h = self.holder
        if h is not None and h.drone_id == drone_id:
            return Grant(False, f"{drone_id} already holds the launch area ({h.phase})",
                         duplicate=True)
        req = self._waiting.get(drone_id)
        if req is None:
            req = Request(drone_id, purpose, mission_id, now, datetime.now(UTC), now)
            self._waiting[drone_id] = req
            self._record("LAUNCH_REQUEST", drone_id, f"{drone_id} asks to take off "
                               f"({purpose})", mission_id=mission_id, purpose=str(purpose))
        req.last_at = now
        if purpose is not req.purpose and _PRIORITY[purpose] < _PRIORITY[req.purpose]:
            req.purpose = purpose
        if h is not None:
            return await self._wait(req, f"{h.drone_id} holds the launch area ({h.phase})")
        found = assess(drone_id, members, self._state_of, self._policy, climb_to_m,
                       self.geometry)
        req.own_problem = any(b.drone_id == drone_id for b in found.blockers)
        ahead = [r for r in self._queue() if r.key() < req.key() and not r.own_problem]
        if ahead:
            return await self._wait(req, f"behind {ahead[0].drone_id} in the launch queue",
                                    found)
        if not found.clear:
            return await self._wait(req, found.reason, found)
        del self._waiting[drone_id]
        self.holder = Reservation(drone_id, purpose, mission_id, climb_to_m,
                                  AreaState.RESERVED, now, datetime.now(UTC),
                                  reason=f"granted for {purpose}")
        waited = round(now - req.first_at, 1)
        self._record("RESERVATION_GRANTED", drone_id,
                           f"{drone_id} holds the launch area (waited {waited:g} s)",
                           mission_id=mission_id, purpose=str(purpose), waited_s=waited)
        return Grant(True, "granted", found, waited_s=waited)

    async def _wait(self, req: Request, reason: str,
                    found: Assessment | None = None) -> Grant:
        if reason != req.reason:
            req.reason = reason
            self._record("LAUNCH_WAITING", req.drone_id, f"{req.drone_id} waits: {reason}",
                               mission_id=req.mission_id, purpose=str(req.purpose),
                               blockers=[b.as_dict() for b in (found.blockers if found else ())])
        return Grant(False, reason, found, waited_s=round(self._clock() - req.first_at, 1))

    def withdraw(self, drone_id: str) -> None:
        """No longer wants to take off (its work went elsewhere)."""
        self._waiting.pop(drone_id, None)

    # -- the launch itself ---------------------------------------------------
    async def taking_off(self, drone_id: str) -> None:
        h = self.holder
        if h is not None and h.drone_id == drone_id:
            h.phase = AreaState.OCCUPIED
            h.reason = "takeoff commanded"
            self._record("TAKEOFF_STARTED", drone_id, f"{drone_id} takeoff commanded",
                               mission_id=h.mission_id)

    async def climbed(self, drone_id: str, observed: dict[str, Any] | None = None) -> None:
        """TAKEOFF verified at the commanded height: the area is clear of it."""
        h = self.holder
        if h is None or h.drone_id != drone_id:
            return
        state = self._state_of(drone_id)
        seen = {**(_observed(state) if state is not None else {}), **(observed or {})}
        self._record("AREA_CLEARED", drone_id,
                           f"{drone_id} verified at its takeoff height",
                           mission_id=h.mission_id, observed=seen)
        await self._release(h, "takeoff verified at the commanded height")

    async def unconfirmed(self, drone_id: str, why: str) -> None:
        """The launch ended without evidence of where the aircraft is: the
        area stays held until telemetry shows it at height or disarmed on
        the ground. Nothing here frees it on time."""
        h = self.holder
        if h is None or h.drone_id != drone_id:
            return
        h.phase = AreaState.CLEARANCE_PENDING
        h.reason = why
        self._record("CLEARANCE_PENDING", drone_id,
                           f"{drone_id}: {why}; the launch area stays held until it is seen "
                           "at its takeoff height or disarmed on the ground",
                           mission_id=h.mission_id, severity="WARNING")
        await self._refresh_holder()

    async def stood_down(self, drone_id: str, why: str) -> None:
        """It did not take off (arming failed, Abort/Recall before takeoff):
        released once it is seen disarmed on the ground."""
        await self.unconfirmed(drone_id, why)

    # -- what the operator sees ----------------------------------------------
    async def view(self, members: Iterable[str], climb_to_m: float | None,
                   mission_id: str | None = None) -> dict[str, Any]:
        members = list(members)
        await self._refresh_holder()
        await self._watch_landings(members, mission_id)
        now = self._clock()
        blockers: list[Blocker] = []
        pads = {d: _pad(self._state_of(d)) for d in members}
        for d in sorted(set(members)):
            if self.holder is not None and d == self.holder.drone_id:
                continue
            state = self._state_of(d)
            found = occupancy(d, state, self._policy, None, climb_to_m, self.geometry)
            for other, pad in sorted(pads.items()):
                if found is not None or other == d or pad is None:
                    continue
                found = occupancy(d, state, self._policy, pad, climb_to_m, self.geometry)
            if found is not None:
                blockers.append(found)
        state = AreaState.AVAILABLE
        if self.holder is not None:
            state = self.holder.phase
        for b in blockers:
            if _SEVERITY[b.state] > _SEVERITY[state]:
                state = b.state
        if state is not self._last_state:
            if self._last_state is not None:
                self._record("AREA_STATE", None, f"launch area {self._last_state} -> "
                                   f"{state}", mission_id=mission_id,
                                   severity="WARNING" if state in (
                                       AreaState.UNKNOWN, AreaState.BLOCKED) else "INFO",
                                   area_state=str(state))
            self._last_state = state
        queue = self._queue()
        return {
            "state": str(state),
            "holder": self.holder.as_dict(now) if self.holder is not None else None,
            "queue": [r.as_dict(now, i + 1) for i, r in enumerate(queue)],
            "blockers": [b.as_dict() for b in blockers],
            "landing": sorted(self._landing),
            "geometry": {"horizontal_m": self.geometry.horizontal_m,
                         "vertical_m": self.geometry.vertical_m, "status": "UNVALIDATED",
                         "note": "existing delivery separation settings; not approved by the "
                                 "flight team"},
            "clearance_rule": "takeoff verified at the commanded height (approved 2026-12-22)",
            "landing_sequencing": "NOT AVAILABLE: needs approved per-aircraft holding points "
                                  "and heights",
            "history": list(self.history)[-50:],
        }

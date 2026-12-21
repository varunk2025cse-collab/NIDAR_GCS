"""Scout availability: is a search aircraft still doing its job?

One :class:`ScoutTracker` per scout. Each tick it is given the evidence the
GCS actually has (link contact age, identity, flight mode vs what the GCS
commanded, in-air state, battery) and moves through:

    AVAILABLE -> DEGRADED -> SUSPECTED_FAILURE -> UNAVAILABLE
        -> REASSIGNMENT_PENDING -> REASSIGNED
    (UNAVAILABLE | REASSIGNMENT_PENDING | REASSIGNED) -> RECOVERED
    RECOVERED -> AVAILABLE  (auto-rejoin after staying healthy for
                             ``recovery_stable_s`` -- Stage D4 -- or an
                             explicit operator decision)

Debounce: link loss is judged by *contact age* (seconds without any
telemetry), never by a missing packet; autopilot failsafe, unexpected landing
and critical battery must persist ``confirm_condition_s``. A scout that comes
back before it is confirmed unavailable simply returns to AVAILABLE -- a
temporary interruption is not a failure. A confirmed-unavailable scout that
comes back is RECOVERED, never silently given its old sector back: auto-rejoin
only makes it eligible for NEW work, and D2 refuses it the work it lost
(PREVIOUS_OWNER_RELEASED).

Pure logic, no I/O: the reassignment service feeds it and acts on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from app.core.config import ReassignmentConfig
from app.drone.flight_modes import ModeMeaning, meaning


class Availability(StrEnum):
    AVAILABLE = "AVAILABLE"
    DEGRADED = "DEGRADED"
    SUSPECTED_FAILURE = "SUSPECTED_FAILURE"
    UNAVAILABLE = "UNAVAILABLE"
    REASSIGNMENT_PENDING = "REASSIGNMENT_PENDING"
    REASSIGNED = "REASSIGNED"
    RECOVERED = "RECOVERED"


_OUT_OF_SERVICE = {Availability.UNAVAILABLE, Availability.REASSIGNMENT_PENDING,
                   Availability.REASSIGNED}


@dataclass(frozen=True, slots=True)
class ScoutEvidence:
    """What the GCS knows about one scout at one instant."""

    drone_id: str
    connected: bool
    degraded_link: bool
    contact_age_s: float | None          # None = never heard from
    identity_verified: bool
    in_air: bool | None
    flight_mode: str | None
    commanded_mode: str | None           # meaning the GCS last commanded
    battery_pct: float | None            # None = no valid battery data
    battery_critical_pct: float
    has_unfinished_work: bool
    operator_marked_unavailable: str | None = None
    #: M-6 (W-9): a fresh autopilot health report shows usable sensors,
    #: position and home. None = no fresh report. Required for auto-rejoin.
    autopilot_healthy: bool | None = None
    #: Pose at this instant (R-3: times an expected exit). None = unknown.
    altitude_m: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    home_latitude: float | None = None
    home_longitude: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass(slots=True)
class Transition:
    at: datetime
    from_state: Availability
    to_state: Availability
    reason: str
    evidence: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"at": self.at.isoformat(), "from": str(self.from_state),
                "to": str(self.to_state), "reason": self.reason, "evidence": self.evidence}


#: Conditions that confirm a failure only after persisting confirm_condition_s.
_CONFIRMING = {"AUTOPILOT_FAILSAFE", "UNEXPECTED_LANDING", "BATTERY_CRITICAL"}


def _condition(e: ScoutEvidence, cfg: ReassignmentConfig,
               seen_airborne: bool = True) -> tuple[str | None, str]:
    """(condition code, human reason) -- the most serious current problem."""
    if e.operator_marked_unavailable:
        return "OPERATOR_MARKED", f"marked unavailable by operator: {e.operator_marked_unavailable}"
    if e.contact_age_s is None:
        return "LINK_LOST", "no telemetry has been received"
    if e.contact_age_s >= cfg.unavailable_after_s:
        return "LINK_LOST", f"no telemetry for {e.contact_age_s:.0f}s"
    if e.contact_age_s >= cfg.suspect_after_s:
        return "LINK_SUSPECT", f"no telemetry for {e.contact_age_s:.1f}s"
    mode_meaning = meaning(e.flight_mode)
    if (e.in_air is not False and mode_meaning in (ModeMeaning.RETURNING, ModeMeaning.LANDING)
            and e.commanded_mode != str(mode_meaning)):
        return "AUTOPILOT_FAILSAFE", f"autopilot switched to {e.flight_mode} without a GCS command"
    if (seen_airborne and e.has_unfinished_work and e.in_air is False
            and e.commanded_mode not in (str(ModeMeaning.LANDING), str(ModeMeaning.RETURNING))):
        return "UNEXPECTED_LANDING", "on the ground with unfinished search work"
    if e.battery_pct is not None and e.battery_pct <= e.battery_critical_pct:
        return "BATTERY_CRITICAL", (f"battery {e.battery_pct:.0f}% at or below the critical "
                                    f"{e.battery_critical_pct:.0f}%")
    if e.degraded_link or not e.connected:
        return "DEGRADED", "link degraded"
    return None, "healthy"


@dataclass
class ScoutTracker:
    drone_id: str
    config: ReassignmentConfig
    state: Availability = Availability.AVAILABLE
    reason: str = "no evidence yet"
    since: datetime = field(default_factory=lambda: datetime.now(UTC))
    history: list[Transition] = field(default_factory=list)
    _condition_since: dict[str, datetime] = field(default_factory=dict)
    _healthy_since: datetime | None = None
    #: M-6: healthy AND the autopilot's own report is good, continuously since.
    _rejoin_ready_since: datetime | None = None
    #: An "unexpected landing" needs the scout to have been airborne first;
    #: a scout still on the ground before launch has not landed.
    _seen_airborne: bool = False
    #: When the tracker last evaluated evidence (the UI flags a stale view).
    evaluated_at: datetime | None = None
    #: The last evidence seen while the link was up. A dropped link clears the
    #: live telemetry (NO DATA), so decisions about a *lost* scout -- was it
    #: airborne, in which mode -- use this, never the cleared values.
    last_contact_evidence: ScoutEvidence | None = None
    #: When that evidence was current (evaluation time less its contact age).
    last_contact_at: datetime | None = None
    last_evidence: ScoutEvidence | None = None

    def _move(self, to: Availability, reason: str, now: datetime,
              evidence: ScoutEvidence | None) -> Transition | None:
        if to is self.state and reason == self.reason:
            return None
        if to is self.state:
            self.reason = reason
            return None
        t = Transition(now, self.state, to, reason, evidence.as_dict() if evidence else {})
        self.state, self.reason, self.since = to, reason, now
        self.history.append(t)
        return t

    def update(self, e: ScoutEvidence, now: datetime | None = None) -> Transition | None:
        now = now or datetime.now(UTC)
        self.last_evidence = e
        self.evaluated_at = now
        in_contact = (e.connected and e.contact_age_s is not None
                      and e.contact_age_s < self.config.suspect_after_s)
        if in_contact:
            self.last_contact_evidence = e
            self.last_contact_at = now - timedelta(seconds=e.contact_age_s or 0.0)
        if e.in_air is True:
            self._seen_airborne = True
        code, reason = _condition(e, self.config, self._seen_airborne)
        # how long has this condition been present?
        for key in list(self._condition_since):
            if key != code:
                del self._condition_since[key]
        if code is not None:
            self._condition_since.setdefault(code, now)
        held = (now - self._condition_since[code]).total_seconds() if code else 0.0

        healthy = code is None and e.connected and e.identity_verified
        if healthy:
            self._healthy_since = self._healthy_since or now
        else:
            self._healthy_since = None
        if healthy and e.autopilot_healthy is True:
            self._rejoin_ready_since = self._rejoin_ready_since or now
        else:
            self._rejoin_ready_since = None

        if self.state in _OUT_OF_SERVICE or self.state is Availability.RECOVERED:
            if self.state is Availability.RECOVERED and code in ("LINK_LOST", "OPERATOR_MARKED"):
                return self._move(Availability.UNAVAILABLE, reason, now, e)
            if (self.state is Availability.RECOVERED and self.config.auto_rejoin and healthy
                    and self._rejoin_ready_since is not None
                    and (now - max(self.since, self._rejoin_ready_since)).total_seconds()
                    >= self.config.recovery_stable_s):
                return self._move(
                    Availability.AVAILABLE,
                    f"auto-rejoin: healthy, with a good autopilot health report, for "
                    f"{self.config.recovery_stable_s:.0f}s after recovery; eligible for new "
                    "work only (previous work not restored)",
                    now, e)
            if (self.state in _OUT_OF_SERVICE and healthy and self._healthy_since
                    and (now - self._healthy_since).total_seconds()
                    >= self.config.recovery_stable_s):
                return self._move(
                    Availability.RECOVERED,
                    "link, identity and telemetry healthy again; previous sector NOT restored "
                    "-- operator decision required", now, e)
            return None

        confirmed = (
            code in ("OPERATOR_MARKED", "LINK_LOST")
            or (code in _CONFIRMING and held >= self.config.confirm_condition_s)
        )
        if confirmed:
            return self._move(Availability.UNAVAILABLE, reason, now, e)
        if code == "LINK_SUSPECT" or code in _CONFIRMING:
            return self._move(Availability.SUSPECTED_FAILURE, reason, now, e)
        if code == "DEGRADED":
            return self._move(Availability.DEGRADED, reason, now, e)
        return self._move(Availability.AVAILABLE, reason, now, e)

    def restore(self, recorded: Availability, at: datetime) -> Transition | None:
        """M-1: after a GCS restart, resume from the last *recorded* state.

        A scout lost (or recovered) before the restart must earn its way back
        exactly as it would have without the restart: out-of-service restores
        as UNAVAILABLE, RECOVERED as RECOVERED, and the healthy-since clock
        starts again from the first fresh evidence. Other states need nothing:
        the next evidence decides them as usual."""
        if recorded in _OUT_OF_SERVICE:
            target = Availability.UNAVAILABLE
        elif recorded is Availability.RECOVERED:
            target = Availability.RECOVERED
        else:
            return None
        self._healthy_since = None
        self._rejoin_ready_since = None
        return self._move(target, f"restored after a GCS restart: last recorded {recorded} at "
                                  f"{at.isoformat()}; must show a stable healthy period again",
                          datetime.now(UTC), None)

    # -- decisions taken elsewhere ------------------------------------------
    def reassignment_pending(self, proposal_id: str) -> Transition | None:
        if self.state is Availability.UNAVAILABLE:
            return self._move(Availability.REASSIGNMENT_PENDING,
                              f"reassignment proposal {proposal_id}", datetime.now(UTC),
                              self.last_evidence)
        return None

    def reassigned(self, proposal_id: str) -> Transition | None:
        if self.state in (Availability.UNAVAILABLE, Availability.REASSIGNMENT_PENDING):
            return self._move(Availability.REASSIGNED,
                              f"work handed over (proposal {proposal_id})", datetime.now(UTC),
                              self.last_evidence)
        return None

    def accept_recovery(self, operator: str) -> Transition | None:
        if self.state is not Availability.RECOVERED:
            raise ValueError(f"{self.drone_id} is {self.state}, not RECOVERED")
        return self._move(Availability.AVAILABLE,
                          f"returned to service by {operator}; no sector restored automatically",
                          datetime.now(UTC), self.last_evidence)

    def as_dict(self) -> dict[str, Any]:
        e = self.last_evidence
        return {
            "drone_id": self.drone_id, "state": str(self.state), "reason": self.reason,
            "since": self.since.isoformat(),
            "evaluated_at": self.evaluated_at.isoformat() if self.evaluated_at else None,
            "evidence": e.as_dict() if e else None,
            "history": [t.as_dict() for t in self.history[-20:]],
        }

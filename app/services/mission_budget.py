"""Stage 2: the mission's time and battery budget, as far as it is known.

Read-only. Nothing here changes a route, a task or a safety limit, and
nothing is made up to fill a gap: every figure says where it comes from --

* ``MEASURED``   seen during this mission (elapsed time, launch-area waits);
* ``CALCULATED`` from the planned geometry and the planned speeds (level
  flight; turns, acceleration and climbs are not included, so it is a lower
  bound);
* ``CONFIGURED`` a value someone set (the rulebook's 5-minute setup, the
  delivery hold, the configured cruise speed) -- not measured on an aircraft;
* ``UNKNOWN``    no supportable figure.

An estimate of when the mission ends is given only when no part it needs is
UNKNOWN. Until then the deadline status is UNKNOWN -- unless even the known
part no longer fits (AT_RISK), or the time is already up (DEADLINE_EXCEEDED).
The 15-minute bonus target is judged the same way and is never claimed
reachable on missing evidence.

Battery: the only energy model is one file for "the delivery airframe", and
it is UNCALIBRATED, so every aircraft shows ``ENDURANCE UNKNOWN``. No minutes
of flight are ever derived from a battery percentage. A model calibrated on
one airframe is not assumed to fit another (UNSUPPORTED_CONFIGURATION).
"""

from __future__ import annotations

import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import DroneRole
from app.core.enums import (
    TASK_COMMITTED_STATES,
    TASK_TERMINAL_STATES,
    SurvivorState,
    TaskType,
    TelemetryStatus,
)
from app.core.geo import haversine_m
from app.models.mission import Mission
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector, Waypoint
from app.models.survivor import Survivor

#: NIDAR 2026-27 rulebook (Ver 2.2): 5 minutes of setup before the start;
#: the fast-completion bonus is for finishing within half the flight time.
RULEBOOK_SETUP_S = 300.0
BONUS_FRACTION = 0.5


class Basis(StrEnum):
    MEASURED = "MEASURED"
    CALCULATED = "CALCULATED"
    CONFIGURED = "CONFIGURED"
    UNKNOWN = "UNKNOWN"


class Deadline(StrEnum):
    ON_TRACK = "ON_TRACK"
    AT_RISK = "AT_RISK"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    UNKNOWN = "UNKNOWN"


class BatteryModel(StrEnum):
    CALIBRATED = "CALIBRATED"
    UNCALIBRATED = "UNCALIBRATED"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    STALE_TELEMETRY = "STALE_TELEMETRY"
    UNSUPPORTED_CONFIGURATION = "UNSUPPORTED_CONFIGURATION"


@dataclass(slots=True)
class Item:
    key: str
    label: str
    basis: Basis
    seconds: float | None
    detail: str
    #: Counts toward "when does the mission end" (setup does not: it is
    #: before the start).
    required: bool = True

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["basis"] = str(self.basis)
        out["seconds"] = None if self.seconds is None else round(self.seconds, 1)
        return out


@dataclass(slots=True)
class Work:
    """One aircraft's remaining work, as far as it is known."""

    seconds: float = 0.0
    unknown: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)
    end: tuple[float, float] | None = None


# ---------------------------------------------------------------------------
# pure rules
# ---------------------------------------------------------------------------
def deadline_state(elapsed_s: float | None, limit_s: float, known_remaining_s: float,
                   complete: bool) -> Deadline:
    """ON_TRACK only on a complete estimate that fits; AT_RISK when even the
    known part does not fit (or a complete one does not); else UNKNOWN."""
    if elapsed_s is None:
        elapsed_s = 0.0
    if elapsed_s > limit_s:
        return Deadline.DEADLINE_EXCEEDED
    if elapsed_s + known_remaining_s > limit_s:
        return Deadline.AT_RISK
    return Deadline.ON_TRACK if complete else Deadline.UNKNOWN


def battery_model_state(role: Any, drone_id: str, telemetry: TelemetryStatus,
                        model: Any | None) -> tuple[BatteryModel, str]:
    if telemetry is not TelemetryStatus.FRESH:
        return BatteryModel.STALE_TELEMETRY, "battery telemetry is not current"
    if model is None:
        return BatteryModel.UNSUPPORTED_CONFIGURATION, "no energy model is loaded"
    if role is not DroneRole.DELIVERY:
        return (BatteryModel.UNSUPPORTED_CONFIGURATION,
                "the only energy model is for the delivery airframe")
    if not model.is_calibrated:
        return BatteryModel.UNCALIBRATED, "the delivery energy model has not been measured"
    airframe = (model.calibration.airframe or "").strip()
    if airframe != drone_id:
        return (BatteryModel.UNSUPPORTED_CONFIGURATION,
                f"calibrated on airframe {airframe or '?'}, not shown to apply to {drone_id}")
    return BatteryModel.CALIBRATED, f"calibrated {model.calibration.calibrated_on}"


def _legs_s(points: list[tuple[float, float]], speeds: list[float | None]) -> float | None:
    total = 0.0
    for a, b, v in zip(points, points[1:], speeds, strict=False):
        if v is None or v <= 0:
            return None
        total += haversine_m(a[0], a[1], b[0], b[1]) / v
    return total


def _fmt(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}:{s:02d}"


# ---------------------------------------------------------------------------
# the budget
# ---------------------------------------------------------------------------
async def mission_budget(
    session: AsyncSession, mission_id: uuid.UUID, *, fleet: Any, members: list[str],
    energy_model: Any | None, settings: Any, launch_history: list[dict[str, Any]],
    kits: Any | None, now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    mission = await session.get(Mission, mission_id)
    if mission is None:
        raise LookupError(str(mission_id))
    limit_s = float(mission.max_duration_s or settings.safety.mission_max_duration_s)
    bonus_s = limit_s * BONUS_FRACTION
    elapsed = ((mission.ended_at or now) - mission.started_at).total_seconds() \
        if mission.started_at else None

    tasks = list((await session.execute(select(MissionTask).where(
        MissionTask.mission_id == mission_id))).scalars())
    sectors = {s.id: s for s in (await session.execute(select(SearchSector).where(
        SearchSector.mission_id == mission_id))).scalars()}
    waypoints: dict[uuid.UUID, list[Waypoint]] = {}
    if sectors:
        for w in (await session.execute(select(Waypoint).where(
                Waypoint.sector_id.in_(list(sectors))).order_by(Waypoint.sequence))).scalars():
            waypoints.setdefault(w.sector_id, []).append(w)
    survivors = list((await session.execute(select(Survivor).where(
        Survivor.mission_id == mission_id))).scalars())

    flight = settings.delivery_flight
    cruise = float(settings.safety.delivery_cruise_speed_mps)
    by_uuid = {}
    for d in members:
        with _quiet():
            by_uuid[fleet.drone_uuid(d)] = d

    # --- each aircraft's remaining work ------------------------------------
    work: dict[str, Work] = {d: Work() for d in members}
    load: dict[str, dict[str, int]] = {d: {"search": 0, "delivery": 0, "relook": 0}
                                       for d in members}
    for t in tasks:
        drone = by_uuid.get(t.assigned_drone_uuid)
        if drone is None or t.state in TASK_TERMINAL_STATES or t.state not in TASK_COMMITTED_STATES:
            continue
        state = _state(fleet, drone)
        w = work[drone]
        here = _here(state, w)
        if t.task_type is TaskType.SEARCH_SECTOR and t.sector_id in sectors:
            load[drone]["search"] += 1
            sector, rows = sectors[t.sector_id], waypoints.get(t.sector_id, [])
            passed = (math.floor(sector.progress * len(rows) + 1e-6)
                      if sector.progress_observed_at is not None else 0)
            rest = rows[max(0, min(len(rows), passed)):]
            pts = [_latlon(r) for r in rest]
            if here is not None:
                pts.insert(0, here)
            took = _legs_s(pts, [r.speed_mps for r in rest])
            if took is None or here is None:
                w.unknown.append(f"{sector.sector_code}: position or planned speed unknown")
            else:
                w.seconds += took
                w.parts.append(f"{sector.sector_code} {_fmt(took)}")
            if pts:
                w.end = pts[-1]
        elif t.task_type is TaskType.DELIVER_SURVIVOR_KIT:
            load[drone]["delivery"] += 1
            target = _survivor_at(survivors, t.survivor_id)
            if here is None or target is None:
                w.unknown.append("delivery: position or survivor unknown")
                continue
            travel = haversine_m(*here, *target) / cruise
            w.seconds += travel + flight.hold_s
            w.parts.append(f"delivery {_fmt(travel)} + hold {_fmt(flight.hold_s)}")
            w.end = target
        elif t.task_type is TaskType.VERIFY_DETECTION:
            load[drone]["relook"] += 1
            w.unknown.append("re-look: pattern time not calculated")

    returns: dict[str, Item] = {}
    for d in members:
        state, w = _state(fleet, d), work[d]
        speed = _return_speed(state)
        home = _home(state)
        start = w.end or _here(state, w)
        if speed is None or home is None or start is None:
            returns[d] = Item("return", "Return", Basis.UNKNOWN, None,
                              "return speed (RTL_SPEED/WPNAV_SPEED) not read" if speed is None
                              else "position or home unknown")
        else:
            returns[d] = Item("return", "Return", Basis.CALCULATED,
                              haversine_m(*start, *home) / speed,
                              f"{haversine_m(*start, *home):.0f} m at {speed:g} m/s (read)")

    # --- the mission's items -----------------------------------------------
    waits = [e for e in launch_history if e.get("transition") == "RESERVATION_GRANTED"
             and e.get("mission_id") == str(mission_id)]
    launch_wait = sum(float(e.get("waited_s") or 0.0) for e in waits)
    waiting_now = [e for e in launch_history if e.get("transition") == "LAUNCH_WAITING"
                   and e.get("mission_id") == str(mission_id)]
    search_rem = max((work[d].seconds for d in members if load[d]["search"]), default=0.0)
    search_unknown = [u for d in members for u in work[d].unknown if "re-look" not in u
                      and "delivery" not in u]
    found = [s for s in survivors if s.state not in (SurvivorState.REJECTED,)]
    waiting = [s for s in survivors if s.state in (SurvivorState.PENDING_DELIVERY,
                                                   SurvivorState.ASSIGNED)]
    delivered = [s for s in survivors if s.state is SurvivorState.DELIVERED]
    delivery_rem = max((work[d].seconds for d in members if load[d]["delivery"]), default=0.0)
    open_search = any(load[d]["search"] for d in members)

    items = [
        Item("setup", "Setup", Basis.CONFIGURED, RULEBOOK_SETUP_S,
             "rulebook: 5 min before the start; not flight time", required=False),
        Item("launch_queue", "Launch queue",
             Basis.MEASURED if waits else Basis.UNKNOWN, launch_wait if waits else None,
             f"waited for the launch area: {len(waits)} launches" if waits
             else "no launch through the area yet; climb time not measured"),
        Item("search", "Search (remaining)",
             Basis.UNKNOWN if search_unknown else Basis.CALCULATED,
             None if search_unknown else search_rem,
             "; ".join(search_unknown) if search_unknown else
             ("planned routes at planned speeds, level flight; turns and climbs not included"
              if open_search else "no search work left")),
        Item("confirmation", "Detection and confirmation", Basis.UNKNOWN, None,
             "depends on what the cameras see; not predictable",
             required=open_search),
        Item("staging", "Delivery staging", Basis.UNKNOWN, None,
             "launch-area and separation waits are not predictable",
             required=bool(waiting) or open_search),
        Item("delivery_travel", "Delivery travel",
             Basis.CALCULATED if any(load[d]["delivery"] for d in members) else Basis.UNKNOWN,
             delivery_rem if any(load[d]["delivery"] for d in members) else None,
             f"at the configured cruise speed {cruise:g} m/s (not measured)"
             if any(load[d]["delivery"] for d in members)
             else "no delivery assigned yet", required=bool(waiting) or open_search),
        Item("drop", "Drop and verification", Basis.CONFIGURED, flight.hold_s,
             "the configured hold over the survivor (at most)",
             required=bool(waiting) or open_search),
        Item("relook", "Re-look", Basis.UNKNOWN, None,
             "only when a sighting needs one; pattern time not calculated",
             required=any(load[d]["relook"] for d in members)),
        Item("return", "Return",
             Basis.CALCULATED if all(r.basis is Basis.CALCULATED for r in returns.values())
             else Basis.UNKNOWN,
             max((r.seconds or 0.0 for r in returns.values()), default=0.0)
             if all(r.basis is Basis.CALCULATED for r in returns.values()) else None,
             "; ".join(f"{d}: {r.detail}" for d, r in returns.items())),
        Item("landing_queue", "Landing queue", Basis.UNKNOWN, None,
             "landings are not sequenced: needs approved holding points and heights"),
        Item("reserve", "Safety reserve", Basis.UNKNOWN, None,
             "no battery reserve or time margin has been approved"),
    ]
    needed = [i for i in items if i.required]
    complete = all(i.basis is not Basis.UNKNOWN for i in needed)
    known = sum(i.seconds or 0.0 for i in needed if i.basis is not Basis.UNKNOWN
                and i.key not in ("launch_queue",))
    missing = [i.label for i in needed if i.basis is Basis.UNKNOWN]
    flying = elapsed is not None and mission.ended_at is None
    estimate_s = (elapsed or 0.0) + known if complete else None

    return {
        "mission_id": str(mission_id),
        "generated_at": now.isoformat(),
        "evidence": "SITL" if _any_sitl(fleet, members) else "LIVE",
        "elapsed_s": None if elapsed is None else round(elapsed, 1),
        "limit_s": limit_s,
        "bonus_target_s": bonus_s,
        "remaining_s": None if elapsed is None else round(limit_s - elapsed, 1),
        "consumed_fraction": None if elapsed is None else round(elapsed / limit_s, 3),
        "known_remaining_s": round(known, 1),
        "estimated_completion_s": None if estimate_s is None else round(estimate_s, 1),
        "estimate_supported": complete,
        "missing": missing,
        "deadline": str(deadline_state(elapsed, limit_s, known, complete)),
        "bonus": str(deadline_state(elapsed, bonus_s, known, complete)),
        "flying": flying,
        "launch_delay_s": round(launch_wait, 1),
        "launch_waiting_events": len(waiting_now),
        "items": [i.as_dict() for i in items],
        "progress": {
            "sectors_total": len(sectors),
            "sectors_completed": sum(1 for s in sectors.values()
                                     if str(s.state) == "COMPLETED"),
            "survivors_found": len(found),
            "deliveries_waiting": len(waiting),
            "delivered": len(delivered),
        },
        "aircraft": [_aircraft(d, fleet, energy_model, load[d], work[d], returns[d], kits,
                               settings) for d in members],
        "kits": _kits(kits, fleet, members, waiting),
    }


def _aircraft(drone: str, fleet: Any, model: Any | None, load: dict[str, int], w: Work,
              ret: Item, kits: Any | None, settings: Any) -> dict[str, Any]:
    state = _state(fleet, drone)
    role = getattr(state, "role", None)
    telemetry = (fleet.policy.status("battery", state.battery) if state is not None
                 else TelemetryStatus.NO_DATA)
    battery = state.battery.value if state is not None else None
    model_state, why = battery_model_state(role, drone, telemetry, model)
    capacity = _capacity(fleet, drone)
    mass = getattr(kits, "mass_g", None)
    uid = _uuid(fleet, drone)
    loaded = bool(kits and uid in getattr(kits, "loaded", ()))
    available = bool(kits and uid in getattr(kits, "available", ()))
    payload = ("NOT A DELIVERY AIRCRAFT" if role is not DroneRole.DELIVERY else
               "CAPACITY UNVERIFIED" if capacity is None else
               "OVER CAPACITY" if mass is not None and mass > capacity else
               "CONFIGURED (not flight-validated)")
    return {
        "drone_id": drone,
        "role": str(role) if role is not None else None,
        "battery_percent": None if battery is None or telemetry is TelemetryStatus.NO_DATA
        else battery.remaining_percent,
        "battery_telemetry": str(telemetry),
        "battery_model": str(model_state),
        "battery_model_reason": why,
        "endurance": "ENDURANCE UNKNOWN",
        "endurance_reason": "no validated endurance model; minutes are never derived "
                            "from a battery percentage",
        "workload": load,
        "task_s": None if w.unknown else round(w.seconds, 1),
        "task_basis": str(Basis.UNKNOWN if w.unknown else
                          Basis.CALCULATED if w.parts else Basis.MEASURED),
        "task_detail": "; ".join(w.unknown or w.parts) or "no work assigned",
        "return": ret.as_dict(),
        "return_feasibility": ("UNKNOWN" if model_state is not BatteryModel.CALIBRATED
                               else "SEE DELIVERY CHECK"),
        "return_feasibility_reason": (why if model_state is not BatteryModel.CALIBRATED else
                                      "the delivery safety check evaluates each sortie"),
        "payload": {"status": payload, "capacity_g": capacity, "kit_mass_g": mass,
                    "kit_loaded": loaded, "kit_available": available,
                    "multi_kit": "BLOCKED BY FLIGHT-TEAM DECISION"
                                 if role is DroneRole.DELIVERY else None},
        "sitl": getattr(state, "command_scope", None) == "SITL",
    }


def _kits(kits: Any | None, fleet: Any, members: list[str],
          waiting: list[Survivor]) -> dict[str, Any]:
    loaded = [d for d in members if kits and _uuid(fleet, d) in getattr(kits, "loaded", ())]
    available = [d for d in members
                 if kits and _uuid(fleet, d) in getattr(kits, "available", ())]
    return {
        "recorded": kits is not None and getattr(kits, "approved_at", None) is not None,
        "kit_mass_g": getattr(kits, "mass_g", None),
        "loaded": loaded,
        "available": available,
        "spent": [d for d in loaded if d not in available],
        "survivors_waiting": len(waiting),
        "shortfall": max(0, len(waiting) - len(available)),
        "per_sortie": 1,
        "multi_drop": "NOT SUPPORTED: one release per sortie; carrying several kits needs "
                      "an approved payload configuration and validated multi-kit release",
        "reload_after_start": "NOT ALLOWED (rulebook)",
    }


# --- small readers -----------------------------------------------------------
class _quiet:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_exc: Any) -> bool:
        return True


def _state(fleet: Any, drone: str) -> Any:
    try:
        return fleet.state(drone)
    except Exception:
        return None


def _uuid(fleet: Any, drone: str) -> Any:
    try:
        return fleet.drone_uuid(drone)
    except Exception:
        return None


def _capacity(fleet: Any, drone: str) -> int | None:
    try:
        config = fleet.drone_config(drone)
    except Exception:
        return None
    return getattr(config, "payload_capacity_g", None)


def _here(state: Any, w: Work) -> tuple[float, float] | None:
    if w.end is not None:
        return w.end
    p = getattr(getattr(state, "position", None), "value", None)
    return (p.latitude, p.longitude) if p is not None else None


def _home(state: Any) -> tuple[float, float] | None:
    h = getattr(getattr(state, "home", None), "value", None)
    return (h.latitude, h.longitude) if h is not None else None


def _latlon(w: Waypoint) -> tuple[float, float]:
    point = to_shape(w.position)
    return (float(point.y), float(point.x))


def _survivor_at(survivors: list[Survivor], sid: Any) -> tuple[float, float] | None:
    for s in survivors:
        if s.id == sid:
            point = to_shape(s.location)
            return (float(point.y), float(point.x))
    return None


def _return_speed(state: Any) -> float | None:
    """RTL_SPEED, or WPNAV_SPEED when RTL_SPEED is 0 -- only as read from
    the autopilot (cm/s). None when not read."""
    items = (getattr(state, "autopilot_config", None) or {}).get("items", [])
    read = {i.get("param"): i.get("value") for i in items}
    rtl, wpnav = read.get("RTL_SPEED"), read.get("WPNAV_SPEED")
    if rtl is not None and float(rtl) > 0:
        return float(rtl) / 100.0
    if rtl is not None and wpnav is not None and float(wpnav) > 0:
        return float(wpnav) / 100.0
    return None


def _any_sitl(fleet: Any, members: list[str]) -> bool:
    return any(getattr(_state(fleet, d), "command_scope", None) == "SITL" for d in members)

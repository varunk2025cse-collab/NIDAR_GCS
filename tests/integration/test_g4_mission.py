# ruff: noqa: F811 -- pytest fixtures are imported and used as parameters.
"""Stage G4 of docs/STAGE_G_SITL_TEST_PLAN.md: whole missions, several aircraft.

Evidence class depends on the run (tests/integration/sitl_stage.py): PROTOCOL
SIMULATOR by default; ARDUPILOT SITL only in an approved run, one test per
fleet, started with the fleet profile and scenario each test names. The
aircraft stand where the SITL launcher puts them in both cases: D1 at its
home, D2 and D3 north of it, 20 m apart (5 m with "pads-5").

Real: the database, services, journal, command verification, pymavlink
adapter and simulators. Not real: the camera. A scout "sees" a survivor when
the GCS shows it within 15 m of one, and the sighting is handed to the GCS as
the companion would hand it over. Preflight is not run (it needs the video
and safety services); every row is SYNTHETIC — INTEGRATION ONLY.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from geoalchemy2.shape import from_shape
from pymavlink.dialects.v20 import ardupilotmega as mav
from shapely.geometry import Point
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import select

import app.drone.pymavlink_adapter as adapter_module
from app.core.config import ReassignmentConfig
from app.core.enums import GeofenceType, MissionState, SurvivorState, TaskType
from app.core.geo import haversine_m
from app.models.mission import Mission, MissionDroneAssignment
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector, Waypoint
from app.services.delivery_kits import validate_kits
from app.services.geofence_service import ActiveFence
from app.services.video_service import CameraDefinition, CameraKind
from tests.integration import sitl_side as side
from tests.integration import sitl_stage as stage
from tests.integration.test_d4_failure_handling import OPERATOR
from tests.integration.test_e4_relook import _state
from tests.integration.test_f1_delivery_allocation import KIT_G, _delivery_tasks
from tests.integration.test_f3_release import _codes
from tests.integration.test_f6_end_to_end import FENCE, _mission_state, _searching, _until
from tests.integration.test_g3_faults import _belong_to, _flight, _outcomes
from tests.integration.test_g3_faults import _fly as _g3_fly
from tests.integration.test_g_sitl_stages import (  # noqa: F401 - fixtures
    connected,
    sent,
    services,
    settings,
)
from tests.integration.test_orchestrator_lifecycle import _decisions, _mission

pytestmark = [pytest.mark.integration, stage.needs_stage("G4")]
calm = stage.needs_scenario("")

GRIPPER, ARM, PLAN = "MAV_CMD_DO_GRIPPER", "MAV_CMD_COMPONENT_ARM_DISARM", "MISSION_COUNT"
REAL = stage.REAL_SITL
MISSION_S = 1200 if REAL else 150        # a whole mission, Start to everyone home
HOME_S = 300 if REAL else 60
#: Two deliveries whose ways cross (metres north and east of D1's pad). A is
#: found first; D2 and D3 are about as far from it (the same 50 m band), so
#: either may be given it. B, found next, is placed where the other one's way
#: to it crosses the first one's: at about (45, 25) if D2 has A, (62, 30) if
#: D3 has it. Each pad is 11.5 m or more from the other's way, each drop
#: point 19 m or more, and A and B 43 m or more apart.
A = (100.0, 80.0)
B_FOR = {"D3": (60.0, 100.0), "D2": (143.0, 86.0)}   # by who flies to B
B = B_FOR["D3"]                                      # for G4.4: no crossing needed
#: The survivor the scouts find, and the sectors they search: each scout's
#: first leg passes 10 m from it.
FOUND = (150.0, 100.0)
SECTORS = {
    "S1": ((90.0, 150.0), [(140, 30), (140, 170), (120, 170), (120, 30), (100, 30), (100, 170)]),
    "S2": ((150.0, 210.0), [(160, 30), (160, 170), (180, 170), (180, 30), (200, 30), (200, 170)]),
}
SEEN_WITHIN_M = 15.0


def _where(north, east, pads=""):
    """(lat, lon) this far from D1's pad."""
    lat, lon, _ = stage.sitl_pads(pads)[1]
    return (lat + north / 111_195,
            lon + east / (111_195 * math.cos(math.radians(lat))))


# -- the test's own tools ---------------------------------------------------
@pytest.fixture
async def g4(engine, settings, sent, wired_database, monkeypatch):
    """``await g4(fleet=..., pads=...)`` -> the fleet connected, the GCS's
    services over it, and (on our simulator) every moment two were up."""
    stage.one_flight_per_fleet()
    if not REAL:                         # the simulated flights are short
        monkeypatch.setattr(adapter_module, "ACK_TIMEOUT_S", 0.4)
        monkeypatch.setattr(adapter_module, "MISSION_STEP_TIMEOUT_S", 0.6)
        settings = settings.model_copy(update={"reassignment": ReassignmentConfig(
            suspect_after_s=2, unavailable_after_s=4, clearance_descent_mps=5,
            clearance_return_mps=20, clearance_margin_s=2)})
    links, jobs, made = contextlib.AsyncExitStack(), [], []

    async def begin(*, fleet, pads="", flight=None):
        sims = None
        if not REAL:
            sims = stage.start_protocol_sims(monkeypatch, fleet=fleet, pads=pads)
            made.append(sims)
            for s in sims.values():
                s.gcs_failsafe, s.speed, s.climb = True, 15.0, 6.0
                s.params["FS_GCS_TIMEOUT"] = 3.0
        linked = await links.enter_async_context(connected(settings, sims, fleet=fleet))
        h = services(engine, linked, monkeypatch, flight or _flight())
        if REAL:
            await _ready_for_start(linked)
        aircraft = {d: side.Simulator(d, sims[d] if sims else None) for d in ("D1", "D2", "D3")}
        for a in aircraft.values():
            a.watch()
        w = SimpleNamespace(h=h, sims=sims, aircraft=aircraft, sent=sent, pads=pads,
                            seen={}, mid=None, started=False)
        if sims:
            jobs.append(asyncio.create_task(_watch(w)))
        return w

    try:
        yield begin
    finally:
        for job in jobs:
            job.cancel()
        await links.aclose()
        for sims in made:
            for s in sims.values():
                assert "PARAM_SET" not in s.received, "the GCS never writes a parameter"
                s.stop()


async def _fly(w, done, timeout_s, *, between=None):
    """The GCS's loops (test_g3_faults._fly), with the search progress loop
    the application also runs: sector coverage from mission telemetry."""
    async def each():
        async with w.h.factory() as s, s.begin():
            await w.h.search.sync_progress(s, w.mid)
        return between is not None and await between()

    await _g3_fly(w, done, timeout_s, between=each)


async def _watch(w):
    """Our simulator: each pair's true positions every 20 ms while both are up."""
    pairs = [("D1", "D2"), ("D1", "D3"), ("D2", "D3")]
    while True:
        for a, b in pairs:
            p, q = w.sims[a], w.sims[b]
            if p.rel_alt > 0.5 and q.rel_alt > 0.5:
                w.seen.setdefault((a, b), []).append(
                    (haversine_m(p.lat, p.lon, q.lat, q.lon), abs(p.rel_alt - q.rel_alt)))
        await asyncio.sleep(0.02)


def _together(w, a, b):
    """(distance across, height between) at each moment both were up: on SITL
    from the simulators' own logs, on ours from their true positions."""
    if REAL:
        return stage.together(stage.simulator_track(a), stage.simulator_track(b))
    return list(w.seen.get((a, b), []))


def _closest(seen):
    across = min([d for d, v in seen if v < 5.0], default=None)
    height = min([v for d, v in seen if d < 10.0], default=None)
    return (f"{len(seen) * (0.1 if REAL else 0.02):.1f} s together; closest across with "
            f"< 5 m of height between: {across and round(across, 1)} m; least height between "
            f"within 10 m across: {height and round(height, 1)} m")


def _count(w, what, drone=None):
    return len([d for d, name, _ in w.sent if name == what and drone in (None, d)])


def _plans_to(w, drone):
    """Plans sent to ``drone``. MISSION_COUNT also opens a fence upload, which
    Start sends every aircraft once before anything else."""
    return _count(w, PLAN, drone) - (1 if w.started else 0)


def _planned(w):
    return list(dict.fromkeys(d for d, name, _ in w.sent if name == PLAN))


async def _confirmed(w, at, scouts=("D1", "D2")):
    """Seen by two (the confirmation rule), at ``at`` (lat, lon)."""
    for drone in scouts:
        sid = await _sighting(w, drone, at)
    assert await _state(w.h, sid) is SurvivorState.PENDING_DELIVERY, "confirmed by two"
    return sid


async def _sighting(w, drone, at):
    async with w.h.factory() as s, s.begin():
        result = await w.h.manager.ingest_detection(
            s, mission_id=w.mid, drone_id=drone,
            external_detection_id=f"SYNTHETIC-{drone}-{uuid.uuid4().hex[:8]}",
            detected_at=datetime.now(UTC), latitude=at[0], longitude=at[1], confidence=0.9,
            estimated_accuracy_m=6.0,
            payload={"event": {"schema_version": "2", "tracking_id": f"{drone}-T{at[0]:.6f}",
                               "track_frames": 4, "track_best_confidence": 0.9,
                               "label": "SYNTHETIC — INTEGRATION ONLY"}})
        return result.survivor.id


def _released(w, drone, at):
    """Each opening of ``drone``'s gripper, by the simulator's own position:
    within 3 m of ``at`` and 10 m (± 2) up."""
    opened = w.aircraft[drone].releases()
    for lat, lon, height in opened:
        off = haversine_m(lat, lon, *at)
        print(f"SIMULATED release by {drone}: {off:.2f} m from its drop point, {height:.2f} m up")
        assert off <= 3.0 and abs(height - 10.0) <= 2.0
    return len(opened)


async def _all_home(w, drones=("D1", "D2", "D3"), timeout_s=HOME_S):
    async def home():
        return not any(w.aircraft[d].armed for d in drones)

    try:
        await _fly(w, home, timeout_s)
    except BaseException:
        print("SIMULATED still armed:", [d for d in drones if w.aircraft[d].armed])
        raise


async def _some_seconds_more(w):
    loop = asyncio.get_running_loop()
    end = loop.time() + (20 if REAL else 3)

    async def over():
        return loop.time() >= end

    await _fly(w, over, 120)


async def _all_delivered(w, sids, timeout_s):
    async def done():
        return all([await _state(w.h, sid) is SurvivorState.DELIVERED for sid in sids])

    await _fly(w, done, timeout_s)


async def _flown_altitudes(w):
    return {w.h.fleet.drone_id_for_uuid(t.assigned_drone_uuid):
            t.evidence["dispatch"]["segments"][0]["transit_altitude_m"]
            for t in await _delivery_tasks(w.h, w.mid) if t.evidence.get("dispatch")}


async def _given(w):
    """Each delivery aircraft and the survivor it was given."""
    return {w.h.fleet.drone_id_for_uuid(t.assigned_drone_uuid): t.survivor_id
            for t in await _delivery_tasks(w.h, w.mid) if t.assigned_drone_uuid}


def _launch_order(w):
    return [d for d, name, _ in w.sent if name == "MAV_CMD_NAV_TAKEOFF"]


# -- a whole search mission ---------------------------------------------------
async def _search_mission(w, kits):
    """Planned and approved, not started: two sectors, every aircraft a member.
    Each scout has a camera, as config/cameras.yaml gives it (SYNTHETIC)."""
    h = w.h
    for d in ("D1", "D2"):
        h.video.by_drone[d] = [CameraDefinition(
            camera_id=f"{d}-cam", drone_id=d, label="SYNTHETIC — INTEGRATION ONLY",
            kind=CameraKind.VISIBLE, ai_overlay=True)]
    async with h.factory() as s, s.begin():
        await h.fleet.sync_registry(s)
        m = await _mission(s, MissionState.READY)
        m.max_duration_s = 3600
        m.search_altitude_m, m.delivery_altitude_m = 30.0, 25.0
        for d in ("D1", "D2", "D3"):
            s.add(MissionDroneAssignment(mission_id=m.id, drone_uuid=h.fleet.drone_uuid(d),
                                         assigned_role=str(h.fleet.state(d).role)))
        for code, ((south, north), route) in SECTORS.items():
            corners = [_where(n, e) for n, e in ((south, 20), (south, 180), (north, 180),
                                                  (north, 20))]
            sector = SearchSector(mission_id=m.id, sector_code=code, priority=0,
                                  boundary=from_shape(ShapelyPolygon(
                                      [(lon, lat) for lat, lon in corners]), srid=4326))
            s.add(sector)
            await s.flush()
            for i, (n, e) in enumerate(route):
                lat, lon = _where(n, e)
                s.add(Waypoint(sector_id=sector.id, sequence=i, relative_altitude_m=30.0,
                               speed_mps=10.0, position=from_shape(Point(lon, lat), srid=4326)))
        await s.flush()
        await h.events.record(
            event_type="MISSION_PLAN_APPROVED", message="SYNTHETIC approval", mission_id=m.id,
            session=s, data={"kits": validate_kits(h.fleet, ["D1", "D2", "D3"], list(kits),
                                                   KIT_G)})
        w.mid = m.id
    h.geofence._fences[str(w.mid)] = [ActiveFence(
        uuid.uuid4(), "SYNTHETIC — INTEGRATION ONLY", GeofenceType.INCLUSION,
        polygon=FENCE, max_altitude_m=120.0)]
    _belong_to(h, w.mid)


async def _ready_for_start(linked) -> None:
    """Real SITL: the operator presses Start once the aircraft show ready.
    A just-started ArduPilot reports a position well before its own health
    says armable (EKF, home), and the GCS rightly refuses to arm until then.
    Nothing is relaxed: the arm checks themselves are unchanged."""
    states = linked.manager.states

    def ready() -> bool:
        return all((health := s.health.value) is not None and health.armable
                   and health.global_position_ok and health.home_position_ok
                   for s in states.values())

    ok = await _until(ready, 180)
    assert ok, {d: s.health.value.as_dict() if s.health.value else None
                for d, s in states.items()}


async def _start(w):
    """The operator's one input: Start, as the API runs it. The mission's own
    fence is what the start path uploads."""
    manager = w.h.orch._missions
    manager._geofence = w.h.geofence
    w.started = True
    async with w.h.factory() as s:
        mission = await s.get(Mission, w.mid)
        result, _ = await manager.start(s, mission, OPERATOR)
        await s.commit()
    print(f"SHOWN start: {result.mission_state} {result.detail}")
    print("SHOWN start decisions:", *[(d["kind"], d["evidence"].get("code"), d["reason"])
                                      for d in await _decisions(w.h, w.mid)], sep="\n  ")
    return result


def _story(w, drone="D3"):
    """What the GCS is shown of ``drone``, each time it changes (recorded)."""
    state, story = w.h.linked.manager.states[drone], []
    began = asyncio.get_running_loop().time()

    def note():
        p, progress = state.position.value, state.mission_progress.value
        now = (progress.current if progress else None, progress.total if progress else None,
               state.flight_mode.value, bool(state.armed.value),
               round(p.relative_altitude_m) if p else None)
        if not story or story[-1][1:] != now:
            story.append((round(asyncio.get_running_loop().time() - began, 1), *now))

    note.story = story
    return note


async def _shown(w, note):
    print("SHOWN D3 (s, plan item, of, mode, armed, height):", *note.story, sep="\n  ")
    for task in await _delivery_tasks(w.h, w.mid):
        d = task.evidence.get("dispatch") or {}
        print(f"SHOWN delivery task: {task.state}, dispatch {d.get('state')}, delivery "
              f"{(task.evidence.get('delivery') or {}).get('state')}")


def _seeing(w, scouts=("D1", "D2")):
    """A ``between`` for _fly: a scout that comes within 15 m of the survivor
    sees it once. Returns the sightings so far."""
    at, seen = _where(*FOUND), []

    async def look():
        for d in scouts:
            p = w.h.linked.manager.states[d].position.value
            if (d not in seen and p is not None and p.relative_altitude_m > 20.0
                    and haversine_m(p.latitude, p.longitude, *at) <= SEEN_WITHIN_M):
                seen.append(d)
                w.sid = await _sighting(w, d, at)
                print(f"SIMULATED sighting by {d}")
        return False

    return look, seen


async def _sector_holders(w):
    """Each sector's search work: the aircraft its tasks were given, in order."""
    async with w.h.factory() as s:
        tasks = (await s.execute(select(MissionTask).where(
            MissionTask.mission_id == w.mid, MissionTask.task_type == TaskType.SEARCH_SECTOR)
            .order_by(MissionTask.created_at))).scalars().all()
        sectors = {x.id: x.sector_code for x in (await s.execute(select(SearchSector).where(
            SearchSector.mission_id == w.mid))).scalars()}
    out: dict[str, list[tuple[str | None, str]]] = {}
    for t in tasks:
        out.setdefault(sectors.get(t.sector_id, "?"), []).append(
            (w.h.fleet.drone_id_for_uuid(t.assigned_drone_uuid)
             if t.assigned_drone_uuid else None, str(t.state)))
    return out


# -- G4.1 --------------------------------------------------------------------
@calm
@stage.needs_fleet("search")
async def test_g4_1_one_start_search_two_sightings_confirm_deliver(g4) -> None:
    w = await g4(fleet="search")
    await _search_mission(w, kits=("D3",))
    result = await _start(w)
    assert result.mission_state is MissionState.SEARCHING, result.detail
    look, seen = _seeing(w)
    note, w.sid = _story(w), None

    async def delivered():
        note()
        return w.sid is not None and await _state(w.h, w.sid) is SurvivorState.DELIVERED

    try:
        await _fly(w, delivered, MISSION_S, between=look)
    finally:
        await _shown(w, note)
    assert sorted(seen) == ["D1", "D2"], "seen by both scouts"
    await _all_home(w, timeout_s=MISSION_S)   # the scouts finish their sectors first
    await _some_seconds_more(w)

    print(f"SHOWN sectors: {await _sector_holders(w)}; mission "
          f"{await _mission_state(w.h, w.mid)}; decisions {[c for c in await _codes(w.h, w.mid) if c]}")
    for scout in ("D1", "D2"):
        print(f"SIMULATED {scout} and D3: {_closest(_together(w, scout, 'D3'))}")
    assert await _outcomes(w) == ["DELIVERED"]
    assert [d for d, name, _ in w.sent if name == GRIPPER] == ["D3"], "one release, by D3"
    assert _released(w, "D3", _where(*FOUND)) == 1
    # D3 stayed on its pad until it had a delivery: armed and launched once,
    # after the survivor was confirmed.
    assert _launch_order(w)[:2] and "D3" not in _launch_order(w)[:2], _launch_order(w)
    assert _launch_order(w).count("D3") == 1 and _count(w, ARM, "D3") == 1
    assert not any(a.armed for a in w.aircraft.values()), "everyone landed"
    for d, state in w.h.linked.manager.states.items():
        home, there = state.home.value, state.position.value
        assert haversine_m(home.latitude, home.longitude, there.latitude, there.longitude) <= 3.0, d


# -- G4.2 --------------------------------------------------------------------
@calm
@stage.needs_fleet("delivery")
async def test_g4_2_an_unanswered_release_is_followed_by_a_second_kit(g4) -> None:
    w = await g4(fleet="delivery")
    w.mid = await _searching(w.h, ["D2", "D3"])
    _belong_to(w.h, w.mid)
    at = _where(*A)
    sid = await _confirmed(w, at)
    manager, first = w.h.linked.manager, []

    def unanswered(d):
        if not first:                    # only the first aircraft sent
            first.append(d)
            side.lose_answers(manager, d, mav.MAV_CMD_DO_GRIPPER)

    for d in ("D2", "D3"):
        side.when_sent(manager, d, PLAN, lambda d=d: unanswered(d))
    await _all_delivered(w, [sid], 2 * MISSION_S)
    await _all_home(w)
    await _some_seconds_more(w)
    [one] = first
    [two] = {"D2", "D3"} - {one}
    seen = _together(w, "D2", "D3")
    print(f"SIMULATED second kit: first {one}, then {two}; {_closest(seen)}; "
          f"{await _codes(w.h, w.mid)}")
    assert await _outcomes(w) == ["RELEASE_OUTCOME_UNKNOWN", "DELIVERED"]
    assert not seen, "the second left only once the first was down"
    assert _planned(w) == [one, two]
    assert 1 <= _count(w, GRIPPER, one) <= 3, "one command, repeated only by the link layer"
    assert _count(w, GRIPPER, two) == 1 and _count(w, ARM, two) == 1
    assert _released(w, one, at) == 1, "the first did let its kit go"
    assert _released(w, two, at) == 1


# -- G4.3 --------------------------------------------------------------------
@calm
@stage.needs_fleet("delivery")
async def test_g4_3_crossing_deliveries_are_kept_apart(g4) -> None:
    w = await g4(fleet="delivery")
    w.mid = await _searching(w.h, ["D2", "D3"])
    _belong_to(w.h, w.mid)
    # A alone first, then B: their ways cross. Both are sent in the same
    # pass, as two ready deliveries are. (Found at the same moment they would
    # be paired the other way round: the pairing with the least total distance
    # never crosses.)
    sids = [await _confirmed(w, _where(*A))]
    await w.h.orch.reconcile(w.mid)
    [(first, _)] = (await _given(w)).items()
    [second] = {"D2", "D3"} - {first}
    b = B_FOR[second]
    sids.append(await _confirmed(w, _where(*b)))
    await w.h.orch.reconcile(w.mid)
    assert await _given(w) == {first: sids[0], second: sids[1]}, "the crossing pairing"
    await _all_delivered(w, sids, 2 * MISSION_S)
    await _all_home(w)
    await _some_seconds_more(w)
    seen, flown = _together(w, "D2", "D3"), await _flown_altitudes(w)
    codes = await _codes(w.h, w.mid)
    print(f"SIMULATED crossing: A to {first}, B to {second}; launched {_launch_order(w)}, altitudes {flown}, "
          f"waits {codes.count('WAITING_FOR_SEPARATION')}; {_closest(seen)}")
    close = [s for s in seen if s[0] < 10.0 and s[1] < 5.0] if REAL else [
        s for s in seen if s[0] < 9.0 and s[1] < 4.0]   # ours: 1 m for its 20 ms sampling
    assert not close, close[:5]
    assert set(flown) == {"D2", "D3"}
    assert _released(w, first, _where(*A)) == 1 and _released(w, second, _where(*b)) == 1
    assert _count(w, GRIPPER) == 2
    assert not any(a.armed for a in w.aircraft.values())


# -- G4.4 --------------------------------------------------------------------
@stage.needs_scenario("pads-5")
@stage.needs_fleet("delivery")
async def test_g4_4_with_no_clear_altitude_one_waits_then_goes(g4) -> None:
    w = await g4(fleet="delivery", pads="pads-5")
    w.mid = await _searching(w.h, ["D2", "D3"])
    _belong_to(w.h, w.mid)
    places = {await _confirmed(w, _where(*at, "pads-5")): _where(*at, "pads-5") for at in (A, B)}
    sids = list(places)
    await _all_delivered(w, sids, 3 * MISSION_S)
    await _all_home(w)
    await _some_seconds_more(w)
    seen, codes, order = _together(w, "D2", "D3"), await _codes(w.h, w.mid), _launch_order(w)
    print(f"SIMULATED pads 5 m apart: launched {order}; {_closest(seen)}; {codes}")
    assert codes.count("WAITING_FOR_SEPARATION") == 1, "the reason, recorded once"
    assert not seen, "never in the air together"
    assert sorted(order) == ["D2", "D3"], "each took off once"
    given = await _given(w)
    assert set(given) == {"D2", "D3"}
    for drone, sid in given.items():
        assert _released(w, drone, places[sid]) == 1


# -- G4.5 --------------------------------------------------------------------
async def _delivery_flying(w):
    """D3 seen flying its delivery plan, inside the delivery part of it."""
    for task in await _delivery_tasks(w.h, w.mid):
        d = task.evidence.get("dispatch") or {}
        progress = w.h.linked.manager.states["D3"].mission_progress.value
        if (d.get("state") == "VERIFIED" and d.get("segments") and progress is not None
                and w.h.linked.manager.states["D3"].flight_mode.value == "AUTO"
                and progress.current >= d["segments"][0]["start"]):
            return True
    return False


@calm
@stage.needs_fleet("search")
async def test_g4_5_a_scout_lost_while_a_delivery_flies(g4) -> None:
    w = await g4(fleet="search")
    await _search_mission(w, kits=("D3",))
    assert (await _start(w)).mission_state is MissionState.SEARCHING
    look, seen = _seeing(w)
    cut, w.sid, d1_sectors = [], None, []

    async def look_then_cut():
        await look()
        if not cut and await _delivery_flying(w):
            d1_sectors.extend(c for c, given in (await _sector_holders(w)).items()
                              if given[-1][0] == "D1")
            side.cut_link(w.h.linked.manager, "D1")
            cut.append(asyncio.get_running_loop().time())
            print(f"SIMULATED D1's link cut; sectors then: {await _sector_holders(w)}")
        return False

    note = _story(w)

    async def delivered():
        note()
        return w.sid is not None and await _state(w.h, w.sid) is SurvivorState.DELIVERED

    try:
        await _fly(w, delivered, MISSION_S, between=look_then_cut)
    finally:
        await _shown(w, note)
    assert cut, "D3 was in the air when D1 was lost"
    assert d1_sectors, "D1 still had search work when it was lost"

    d2 = _story(w, "D2")

    async def searched_by_d2():
        d2()
        holders = await _sector_holders(w)
        return all(holders[c][-1] == ("D2", "COMPLETED") for c in d1_sectors)

    try:
        await _fly(w, searched_by_d2, MISSION_S)
    finally:
        print(f"SHOWN sectors: {await _sector_holders(w)}")
        print("SHOWN D2 (s, plan item, of, mode, armed, height):", *d2.story, sep="\n  ")
    await _all_home(w, timeout_s=MISSION_S)
    await _some_seconds_more(w)
    holders = await _sector_holders(w)
    print(f"SHOWN sectors: {holders}; decisions {[c for c in await _codes(w.h, w.mid) if c]}")
    for scout in ("D1", "D2"):
        print(f"RECORDED {scout} and D3: {_closest(_together(w, scout, 'D3'))}")
    assert sorted(seen) == ["D1", "D2"]
    # Delivery unaffected: one plan, one release, at the survivor.
    assert await _outcomes(w) == ["DELIVERED"]
    assert _plans_to(w, "D3") == 1 and _count(w, GRIPPER) == 1
    assert _released(w, "D3", _where(*FOUND)) == 1
    # D1's search work went to D2, which flew it.
    assert d1_sectors and all(holders[c][-1] == ("D2", "COMPLETED") for c in d1_sectors)
    assert _plans_to(w, "D2") >= 2, "D2 was sent the extra work"
    assert w.aircraft["D1"].mode == "RTL" and not w.aircraft["D1"].armed

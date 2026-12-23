"""Stage E4: automatic re-look of an unconfirmed survivor, against real PostgreSQL + PostGIS.

Runs only with TEST_DATABASE_URL pointing at the throwaway integration
database (the conftest refuses nidar_gcs_test, the bench and production).

Every row is SYNTHETIC — INTEGRATION ONLY (user decision, 2026-12-20): the
mission name, the aircraft (SYN-*) and every detection id. Detections are
handed straight to ``SurvivorManager.ingest_detection``, the call the
validated ingest path makes. No aircraft, link, camera or model is involved.

Two command stand-ins (from the D4 suite), neither with a link:

* ``_GatedCommands`` -- the production execution-gate refusal; fails the test
  if anything is ever sent. This is what every re-look meets in this build.
* ``_SyntheticCommands`` -- records what *would* be sent, to exercise the
  journalled dispatch and telemetry verification the real gate never allows.

What is proven: a survivor seen once gets one re-look task; D2 decides who is
eligible and an aircraft that has not sighted it is preferred; the re-look is
flown only through the gated, journalled dispatch, and only inside the fence;
only a new counted sighting changes the survivor (the re-look never confirms
anything); attempts are bounded and end in LOST with a record; a new
detection reopens a LOST survivor.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.core.config import SafetyThresholds, SurvivorConfig
from app.core.enums import GeofenceType, SurvivorState, TaskState, TaskType
from app.drone.types import Position
from app.models.event import MissionEvent
from app.models.mission_execution import MissionExecution
from app.models.mission_task import MissionTask
from app.models.search_sector import SearchSector
from app.models.survivor import Survivor
from app.services.geofence_service import ActiveFence, GeofenceService
from app.services.relook import RELOOK_POLICY_VERSION, RelookPolicy
from app.services.survivor_manager import SurvivorManager
from tests.integration.test_d3_remediation import _SyntheticCommands
from tests.integration.test_d4_failure_handling import (
    _build,
    _fly,
    _GatedCommands,
    _progress,
    _restart,
    _setup,
    _start_flying,
)
from tests.integration.test_orchestrator_lifecycle import _decisions

pytestmark = pytest.mark.integration

#: The survivor: north of the search sector, inside the synthetic fence.
SURVIVOR = (10.004, 70.0005)
#: S3 nearest the sector (it gets it); S1 next to the survivor; S2 a little further.
POSITIONS = {"SYN-S3": (10.0, 70.0), "SYN-S1": (10.004, 70.0), "SYN-S2": (10.006, 70.0)}
SCOUTS = ("SYN-S1", "SYN-S2", "SYN-S3")
#: Where SYN-S3 is shown while searching: on its sector's last lane.
SCOUT_AT = (10.0018, 70.0009)
FENCE = [(9.99, 69.99), (9.99, 70.01), (10.02, 70.01), (10.02, 69.99), (9.99, 69.99)]


def _harness(engine, *, commands, clock=None, fence=FENCE, geofence=True, max_attempts=2):
    h = _build(engine, commands=commands, clock=clock)
    config = SurvivorConfig()
    h.manager = SurvivorManager(h.fleet, h.events, h.bus,  # type: ignore[arg-type]
                                SimpleNamespace(survivor=config))  # type: ignore[arg-type]
    h.config = config
    h.geofence = GeofenceService(SimpleNamespace(safety=SafetyThresholds()))  # type: ignore[arg-type]
    h.fence = fence
    h.orch_kwargs.update(survivors=h.manager, geofence=h.geofence if geofence else None,
                         relook=RelookPolicy(max_attempts=max_attempts),
                         relook_accuracy_limit_m=config.max_auto_confirm_accuracy_m)
    _restart(h)
    return h


async def _flying_mission(h):
    mid, ids = await _setup(h, list(SCOUTS), ["S1"], positions=POSITIONS)
    if h.fence is not None:
        # The fence the start path would have loaded (synthetic polygon).
        h.geofence._fences[str(mid)] = [ActiveFence(
            uuid.uuid4(), "SYNTHETIC — INTEGRATION ONLY", GeofenceType.INCLUSION,
            polygon=list(h.fence), max_altitude_m=120.0)]
    await _start_flying(h, mid, ids, {"S1": "SYN-S3"})
    # Stage 1A: re-looks are now checked against every flight, scouts too. A
    # searching scout is shown out at its sector on its last lane, clear of the
    # re-look's route (S2's pad -> survivor -> BASE, every aircraft's home).
    # Shown still over BASE, or with a lane the re-look's way home crosses, it
    # rightly holds the re-look: see test_lq15_* below.
    await _progress(h, ids["S1"], 2 / 3)
    h.fleet.states["SYN-S3"].position.set(Position(*SCOUT_AT, 30.0, 30.0))
    return mid


async def _detect(h, mid, drone, *, track, accuracy=8.0, dlat=0.0):
    event = {"schema_version": "2", "tracking_id": track, "track_frames": 4,
             "track_best_confidence": 0.9, "label": "SYNTHETIC — INTEGRATION ONLY"}
    async with h.factory() as s, s.begin():
        result = await h.manager.ingest_detection(
            s, mission_id=mid, drone_id=drone,
            external_detection_id=f"SYNTHETIC-{drone}-{uuid.uuid4().hex[:8]}",
            detected_at=datetime.now(UTC), latitude=SURVIVOR[0] + dlat,
            longitude=SURVIVOR[1], confidence=0.9, estimated_accuracy_m=accuracy,
            payload={"event": event})
        return result.survivor.id


async def _last_reasons(h, mid, n=2):
    return [(d["evidence"].get("code"), d.get("reason")) for d in await _decisions(h, mid)][-n:]


async def _relooks(h, mid):
    async with h.factory() as s:
        return list((await s.execute(select(MissionTask).where(
            MissionTask.mission_id == mid, MissionTask.task_type == TaskType.VERIFY_DETECTION)
            .order_by(MissionTask.created_at))).scalars().all())


async def _state(h, sid):
    async with h.factory() as s:
        return (await s.get(Survivor, sid)).state


async def _survivor_events(h, sid):
    async with h.factory() as s:
        return list((await s.execute(select(MissionEvent).where(
            MissionEvent.survivor_id == sid).order_by(MissionEvent.occurred_at))).scalars())


async def _passes(h, mid, n=1):
    for _ in range(n):
        await h.orch.reconcile(mid)
        await h.orch.dispatch_pending(mid)


# ---------------------------------------------------------------------------
# 1  the gate refuses every re-look: bounded attempts, then LOST with a record
# ---------------------------------------------------------------------------
async def test_refused_relooks_are_bounded_and_end_lost_then_a_detection_reopens(engine) -> None:
    commands = _GatedCommands()
    h = _harness(engine, commands=commands)
    mid = await _flying_mission(h)
    sid = await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    assert await _state(h, sid) is SurvivorState.VALIDATING, "one sighting is not enough"

    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.survivor_id == sid and task.state is TaskState.ASSIGNED
    assert task.evidence["relook"]["attempt"] == 1
    assert task.evidence["policy_version"] == RELOOK_POLICY_VERSION
    assert task.evidence["dispatch"]["state"] == "REQUIRED"

    await h.orch.dispatch_pending(mid)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.BLOCKED
    assert "EXECUTION_AUTHORIZATION_DENIED" in task.blocked_reason

    await _passes(h, mid, 4)
    [task] = await _relooks(h, mid)
    assert task.attempt == 1, "retried once through the task service: two attempts"
    assert task.state is TaskState.CANCELLED, "closed when the survivor was recorded LOST"
    info = task.evidence["relook"]
    assert info["attempt"] == 2 and info["outcome"] == "NOT_FLOWN"
    assert [e["outcome"] for e in info["history"]] == ["NOT_FLOWN"]
    assert await _state(h, sid) is SurvivorState.LOST
    lost = [e for e in await _survivor_events(h, sid)
            if (e.data or {}).get("to_state") == "LOST"]
    assert len(lost) == 1
    evidence = lost[0].data["evidence"]
    assert evidence["policy_version"] == RELOOK_POLICY_VERSION
    assert evidence["counts_as_evidence"] is False
    assert [(a["attempt"], a["outcome"]) for a in evidence["attempts"]] == [
        (1, "NOT_FLOWN"), (2, "NOT_FLOWN")]
    exhausted = [d for d in await _decisions(h, mid, "TASK_FAILED")
                 if d["evidence"].get("code") == "RELOOK_EXHAUSTED"]
    assert len(exhausted) == 1
    assert not [d for d in await _decisions(h, mid, "MISSION_RECOVERY_REQUIRED")
                if d["task_id"] == str(task.id)], "a refused re-look never demands Abort/Recall"

    await _passes(h, mid, 2)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.CANCELLED and task.attempt == 1, "LOST: no further attempts"
    assert commands.sent == [], "nothing ever passed the gate"
    async with h.factory() as s:
        executions = (await s.execute(select(func.count()).select_from(MissionExecution)
                                      .where(MissionExecution.mission_id == mid))).scalar()
    assert executions == 0

    # A new, independent sighting reopens it, and the detection rules confirm it.
    assert await _detect(h, mid, "SYN-S2", track="SYN-S2-T000001", dlat=0.00003) == sid
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    async with h.factory() as s:
        assert (await s.get(Survivor, sid)).attributes.get("reopened_at")


# ---------------------------------------------------------------------------
# 2  D2 decides; an aircraft that has not sighted the survivor is preferred
# ---------------------------------------------------------------------------
async def test_an_aircraft_that_has_not_sighted_it_is_preferred(engine) -> None:
    h = _harness(engine, commands=_GatedCommands())
    mid = await _flying_mission(h)
    await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert h.fleet.drone_id_for_uuid(task.assigned_drone_uuid) == "SYN-S2", \
        "SYN-S1 is nearer, but it made the only sighting"
    chosen = [d for d in await _decisions(h, mid, "AIRCRAFT_SELECTED")
              if d["evidence"].get("code") == "RELOOK_ASSIGNED"]
    assert chosen and chosen[-1]["evidence"]["independent_aircraft"] is True


async def test_the_same_aircraft_revisits_when_it_is_the_only_eligible_one(engine) -> None:
    h = _harness(engine, commands=_GatedCommands())
    mid = await _flying_mission(h)
    h.states["SYN-S2"] = "UNAVAILABLE"
    await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert h.fleet.drone_id_for_uuid(task.assigned_drone_uuid) == "SYN-S1"
    chosen = [d for d in await _decisions(h, mid, "AIRCRAFT_SELECTED")
              if d["evidence"].get("code") == "RELOOK_ASSIGNED"]
    assert chosen[-1]["evidence"]["independent_aircraft"] is False


# ---------------------------------------------------------------------------
# 3  journalled dispatch, verified from telemetry; only a sighting confirms
# ---------------------------------------------------------------------------
async def test_flown_relook_ends_when_a_new_sighting_confirms_the_survivor(engine) -> None:
    commands = _SyntheticCommands()
    h = _harness(engine, commands=commands)
    mid = await _flying_mission(h)
    sid = await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    assert await h.orch.dispatch_pending(mid) == ["SYN-S2"]
    assert [c for d, c, _ in commands.sent if d == "SYN-S2"] == [
        "UPLOAD_MISSION", "ARM", "TAKEOFF", "START_MISSION"], \
        f"on the ground: launched; last decisions {await _last_reasons(h, mid)}"
    [task] = await _relooks(h, mid)
    marker = task.evidence["dispatch"]
    assert marker["state"] == "ACKNOWLEDGED" and marker["plan_total"] == 6
    [segment] = marker["segments"]
    assert segment["task_id"] == str(task.id) and segment["kind"] == "VERIFY_DETECTION"
    assert segment["altitude_m"] == 30.0 and segment["poor_fix"] is False, \
        "a good fix is re-looked at the search altitude"
    assert segment["half_side_m"] == 10.0

    await h.orch.reconcile(mid)
    assert (await _relooks(h, mid))[0].state is TaskState.ASSIGNED, "acknowledged != flying"
    _fly(h, "SYN-S2", progress=(1, 6))
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.evidence["dispatch"]["state"] == "VERIFIED"
    assert task.state is TaskState.IN_PROGRESS
    assert await _state(h, sid) is SurvivorState.VALIDATING, "flying it confirms nothing"

    assert await _detect(h, mid, "SYN-S2", track="SYN-S2-T000001", dlat=0.00003) == sid
    assert await _state(h, sid) is SurvivorState.PENDING_DELIVERY
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.COMPLETED
    assert task.evidence["relook"]["outcome"] == "SURVIVOR_CONFIRMED"
    confirmed = [e for e in await _survivor_events(h, sid)
                 if (e.data or {}).get("to_state") == "CONFIRMED"]
    assert confirmed[0].data["confirmation_source"] == "DETECTION_EVIDENCE"
    assert confirmed[0].data["evidence"]["independent_sightings"] == 2


async def test_flown_without_a_new_sighting_fails_after_the_grace_and_tries_again(
        engine) -> None:
    now = [datetime.now(UTC)]
    h = _harness(engine, commands=_SyntheticCommands(), clock=lambda: now[0])
    mid = await _flying_mission(h)
    sid = await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001", accuracy=45.0)
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    [task] = await _relooks(h, mid)
    [segment] = task.evidence["dispatch"]["segments"]
    assert segment["poor_fix"] is True and segment["altitude_m"] == 20.0, \
        "a poor fix is re-looked lower"
    assert segment["half_side_m"] == 45.0, "and over a box as wide as the uncertainty"

    _fly(h, "SYN-S2", progress=(6, 6))
    await h.orch.reconcile(mid)  # verified
    await h.orch.reconcile(mid)  # flown: waits for the companion's report
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.IN_PROGRESS and task.evidence["relook"].get("flown_at")
    now[0] += timedelta(seconds=h.orch._relook.grace_s + 1)
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.attempt == 1, "the same task, retried"
    info = task.evidence["relook"]
    assert info["attempt"] == 2 and "flown_at" not in info and "outcome" not in info
    assert [e["outcome"] for e in info["history"]] == ["FLOWN_NO_NEW_SIGHTING"]
    assert "dispatch" not in task.evidence or task.evidence["dispatch"]["state"] == "REQUIRED", \
        "the old plan's marker is never carried into the new attempt"
    assert await _state(h, sid) is SurvivorState.VALIDATING


async def test_a_relook_waiting_for_an_aircraft_times_out(engine) -> None:
    now = [datetime.now(UTC)]
    h = _harness(engine, commands=_GatedCommands(), clock=lambda: now[0], max_attempts=1)
    mid = await _flying_mission(h)
    h.states["SYN-S1"] = h.states["SYN-S2"] = "UNAVAILABLE"
    sid = await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.PENDING
    waits = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
             if d["evidence"].get("code") == "RELOOK_WAITING_FOR_AIRCRAFT"]
    assert len(waits) == 1
    await h.orch.reconcile(mid)
    assert len([d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
                if d["evidence"].get("code") == "RELOOK_WAITING_FOR_AIRCRAFT"]) == 1, \
        "the wait is explained once"
    now[0] += timedelta(seconds=h.orch._relook.timeout_s + 1)
    await h.orch.reconcile(mid)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.CANCELLED, "one attempt allowed: failed, then LOST"
    assert task.evidence["relook"]["outcome"] == "TIMED_OUT"
    assert await _state(h, sid) is SurvivorState.LOST


# ---------------------------------------------------------------------------
# 4  never dispatched without evidence that the pattern is inside the fence
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["no_geofence_service", "no_fence_loaded", "outside"])
async def test_relook_pattern_is_never_sent_without_fence_containment(engine, case) -> None:
    commands = _SyntheticCommands()
    tight = [(10.00395, 70.00045), (10.00395, 70.00055), (10.00405, 70.00055),
             (10.00405, 70.00045), (10.00395, 70.00045)]  # ~11 m box: corners outside
    h = _harness(engine, commands=commands, geofence=case != "no_geofence_service",
                 fence={"outside": tight, "no_fence_loaded": None}.get(case, FENCE))
    mid = await _flying_mission(h)
    await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    [task] = await _relooks(h, mid)
    assert task.state is TaskState.BLOCKED
    assert ("geofence" in task.blocked_reason or "fence" in task.blocked_reason), \
        task.blocked_reason
    assert [c for d, c, _ in commands.sent if d == "SYN-S2"] == [], "nothing sent"


# ---------------------------------------------------------------------------
# Stage 1A, LQ-15: a re-look never crosses a scout's remaining search legs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("scout", ["over_the_launch_area", "on_a_lane_the_relook_crosses"])
async def test_lq15_a_relook_waits_while_a_scout_is_in_its_way(engine, scout) -> None:
    commands = _SyntheticCommands()
    h = _harness(engine, commands=commands)
    mid = await _flying_mission(h)
    async with h.factory() as s:
        sector = (await s.execute(select(SearchSector).where(
            SearchSector.mission_id == mid))).scalars().one()
    state = h.fleet.states["SYN-S3"]
    if scout == "over_the_launch_area":     # still over BASE, where every route home ends
        state.position.set(Position(10.0, 70.0, 30.0, 30.0))
    else:                                   # back on its first lane, which the way home crosses
        await _progress(h, sector.id, 0.0)
        state.position.set(Position(10.0011, 70.0001, 30.0, 30.0))
    await _detect(h, mid, "SYN-S1", track="SYN-S1-T000001")
    await h.orch.reconcile(mid)
    await h.orch.dispatch_pending(mid)
    [task] = await _relooks(h, mid)
    waits = [d for d in await _decisions(h, mid, "ALLOCATION_BLOCKED")
             if d["evidence"].get("code") == "WAITING_FOR_SEPARATION"]
    print(f"RECORDED LQ-15 ({scout}): {task.state}; {[d['reason'] for d in waits]}")
    assert [c for d, c, _ in commands.sent if d == "SYN-S2"] == [], "nothing sent while in the way"
    assert task.state is TaskState.ASSIGNED, "it waits; it is not failed"
    assert waits and "SYN-S3" in waits[-1]["reason"]

    # Shown clear (out on its last lane): the re-look goes.
    await _progress(h, sector.id, 2 / 3)
    state.position.set(Position(*SCOUT_AT, 30.0, 30.0))
    assert await h.orch.dispatch_pending(mid) == ["SYN-S2"]
    assert [c for d, c, _ in commands.sent if d == "SYN-S2"] == [
        "UPLOAD_MISSION", "ARM", "TAKEOFF", "START_MISSION"], await _last_reasons(h, mid)

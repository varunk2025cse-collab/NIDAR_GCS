"""Stage D4: failure handling and reassignment -- pure rules.

Frozen facts in, a result out. No database, no aircraft, no network.
Synthetic aircraft ids only (SYN-*).
"""

from __future__ import annotations

import dataclasses
import uuid

import pytest

from app.core.enums import (
    SECTOR_STATES_FOR_TASK,
    TASK_COMMITTED_STATES,
    TASK_HOLDING_STATES,
    TASK_TRANSITIONS,
    SectorState,
    TaskState,
    TaskType,
)
from app.services.eligibility import (
    CommitmentFact,
    CommitmentStatus,
    ReasonStatus,
    commitment_status,
    queue_route_m,
)
from app.services.orchestrator import FollowKind, follow_sector, predict_endurance
from tests.unit.test_eligibility_assignment import (
    CALIBRATED,
    MISSION,
    OTHER_MISSION,
    UNCALIBRATED,
    aircraft,
    codes,
    evaluate,
    search_task,
    uid,
)

ACTIVE = CommitmentFact(uid("active"), MISSION, TaskType.SEARCH_SECTOR, TaskState.IN_PROGRESS)
QUEUED = CommitmentFact(uid("queued"), MISSION, TaskType.SEARCH_SECTOR, TaskState.QUEUED)


def flying(**over):
    base = dict(in_air=True, commitments=(ACTIVE,), committed_route_m=400.0,
                committed_end=(10.0005, 70.0))
    base.update(over)
    return aircraft(**base)


def follow_on_task(**over):
    base = dict(allow_follow_on=True, work_speed_mps=5.0, mission_time_left_s=3600.0)
    base.update(over)
    return search_task(**base)


# ---------------------------------------------------------------------------
# task state vocabulary
# ---------------------------------------------------------------------------
def test_queued_is_committed_but_not_held() -> None:
    assert TaskState.QUEUED in TASK_COMMITTED_STATES
    assert TaskState.QUEUED not in TASK_HOLDING_STATES
    assert TASK_TRANSITIONS[TaskState.QUEUED] == {
        TaskState.ASSIGNED, TaskState.REASSIGNED, TaskState.BLOCKED, TaskState.CANCELLED}
    assert TaskState.QUEUED in TASK_TRANSITIONS[TaskState.ELIGIBILITY_CHECK]
    assert TaskState.QUEUED in TASK_TRANSITIONS[TaskState.REASSIGNED]
    assert SECTOR_STATES_FOR_TASK[TaskState.QUEUED] == {SectorState.ASSIGNED}
    # Queued work never jumps straight to being flown or completed.
    assert TaskState.IN_PROGRESS not in TASK_TRANSITIONS[TaskState.QUEUED]
    assert TaskState.COMPLETED not in TASK_TRANSITIONS[TaskState.QUEUED]


# ---------------------------------------------------------------------------
# commitments / follow-on queue (decision 1)
# ---------------------------------------------------------------------------
def test_follow_on_only_when_the_mission_flies() -> None:
    a = flying()
    assert commitment_status(search_task(), a, CALIBRATED) is CommitmentStatus.COMMITTED
    assert commitment_status(follow_on_task(), a, CALIBRATED) is CommitmentStatus.FOLLOW_ON
    r = evaluate(search_task(), a, CALIBRATED)
    assert "AIRCRAFT_COMMITTED" in r.blockers


def test_queue_capacity_is_enforced() -> None:
    a = flying(commitments=(ACTIVE, QUEUED))
    assert commitment_status(follow_on_task(), a, CALIBRATED) is CommitmentStatus.QUEUE_FULL
    assert "TASK_QUEUE_FULL" in evaluate(follow_on_task(), a, CALIBRATED).blockers
    roomy = dataclasses.replace(CALIBRATED, max_queued_per_aircraft=2)
    assert commitment_status(follow_on_task(), a, roomy) is CommitmentStatus.FOLLOW_ON


def test_no_follow_on_without_an_active_search_or_across_missions() -> None:
    queued_only = flying(commitments=(QUEUED,))
    assert commitment_status(follow_on_task(), queued_only,
                             CALIBRATED) is CommitmentStatus.COMMITTED
    delivery = CommitmentFact(uid("d"), MISSION, TaskType.DELIVER_SURVIVOR_KIT,
                              TaskState.IN_PROGRESS)
    assert commitment_status(follow_on_task(), flying(commitments=(delivery,)),
                             CALIBRATED) is CommitmentStatus.COMMITTED
    other = CommitmentFact(uid("o"), OTHER_MISSION, TaskType.SEARCH_SECTOR,
                           TaskState.IN_PROGRESS)
    assert commitment_status(follow_on_task(), flying(commitments=(other,)),
                             CALIBRATED) is CommitmentStatus.OTHER_MISSION


def test_uncalibrated_follow_on_is_unknown_never_approved() -> None:
    r = evaluate(follow_on_task(), flying(), UNCALIBRATED)
    assert not r.eligible
    assert "ENERGY_MODEL_UNCALIBRATED" in r.blockers
    assert "FOLLOW_ON_QUEUE" in codes(r, ReasonStatus.INFO)


def test_calibrated_follow_on_costs_the_whole_queue() -> None:
    r = evaluate(follow_on_task(), flying(), CALIBRATED)
    assert r.eligible, r.blockers
    assert "BATTERY_SUFFICIENT_FOR_QUEUE" in codes(r, ReasonStatus.PASS)
    assert "MISSION_TIME_SUFFICIENT" in codes(r, ReasonStatus.PASS)
    route = queue_route_m(follow_on_task(), flying())
    assert route is not None and route > 400.0 + 300.0, "committed + work + transit + return"
    # A long committed route makes the same task unaffordable.
    far = flying(committed_route_m=2_000_000.0)
    assert "BATTERY_INSUFFICIENT_FOR_QUEUE" in evaluate(follow_on_task(), far,
                                                        CALIBRATED).blockers


def test_unknown_committed_route_or_time_blocks_follow_on() -> None:
    r = evaluate(follow_on_task(), flying(committed_route_m=None), CALIBRATED)
    assert "QUEUE_ENERGY_UNKNOWN" in r.blockers
    assert "MISSION_TIME_UNKNOWN" in r.blockers
    r = evaluate(follow_on_task(mission_time_left_s=None), flying(), CALIBRATED)
    assert "MISSION_TIME_UNKNOWN" in r.blockers
    r = evaluate(follow_on_task(work_speed_mps=None), flying(), CALIBRATED)
    assert "MISSION_TIME_UNKNOWN" in r.blockers
    r = evaluate(follow_on_task(mission_time_left_s=10.0), flying(), CALIBRATED)
    assert "MISSION_TIME_INSUFFICIENT" in r.blockers


# ---------------------------------------------------------------------------
# availability and released owners (decisions 2 and 3)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("state,code,status", [
    ("UNAVAILABLE", "AIRCRAFT_OUT_OF_SERVICE", ReasonStatus.FAIL),
    ("REASSIGNED", "AIRCRAFT_OUT_OF_SERVICE", ReasonStatus.FAIL),
    ("RECOVERED", "AIRCRAFT_RECOVERING", ReasonStatus.UNKNOWN),
    ("SUSPECTED_FAILURE", "AIRCRAFT_SUSPECTED_FAILURE", ReasonStatus.UNKNOWN),
    ("AVAILABLE", "AIRCRAFT_AVAILABLE", ReasonStatus.PASS),
])
def test_availability_is_judged_by_d2(state, code, status) -> None:
    r = evaluate(search_task(), aircraft(availability=state))
    assert code in codes(r, status)
    assert r.eligible is (status is ReasonStatus.PASS)


def test_no_tracker_makes_no_availability_claim() -> None:
    r = evaluate(search_task(), aircraft())
    assert not [c for c in codes(r) if c.startswith("AIRCRAFT_") and "AVAILABLE" in c]


def test_released_owner_never_gets_the_work_back() -> None:
    a = aircraft(availability="AVAILABLE")
    r = evaluate(search_task(released_by=(a.drone_uuid,)), a)
    assert "PREVIOUS_OWNER_RELEASED" in r.blockers
    other = aircraft("SYN-S2", availability="AVAILABLE")
    assert evaluate(search_task(released_by=(a.drone_uuid,)), other).eligible


# ---------------------------------------------------------------------------
# follow rule for queued work
# ---------------------------------------------------------------------------
OWNER, OTHER = uuid.uuid4(), uuid.uuid4()


@pytest.mark.parametrize("sector,owner,kind,path", [
    (SectorState.ASSIGNED, OWNER, FollowKind.NONE, ()),
    (SectorState.UNASSIGNED, None, FollowKind.ADVANCE, (TaskState.REASSIGNED,)),
    (SectorState.BLOCKED, None, FollowKind.ADVANCE, (TaskState.BLOCKED,)),
    (SectorState.ABORTED, None, FollowKind.ADVANCE, (TaskState.CANCELLED,)),
    (SectorState.ASSIGNED, OTHER, FollowKind.INCONSISTENT, ()),
    (SectorState.IN_PROGRESS, OWNER, FollowKind.INCONSISTENT, ()),
])
def test_queued_task_follows_its_sector(sector, owner, kind, path) -> None:
    step = follow_sector(TaskState.QUEUED, OWNER, sector, owner)
    assert step.kind is kind and step.path == path


# ---------------------------------------------------------------------------
# battery prediction (decision 4)
# ---------------------------------------------------------------------------
def _predict(pct, route, calibrated=True):
    return predict_endurance(pct, route, calibrated=calibrated, pct_per_km=4.0,
                             environmental_factor=1.1, safety_margin_factor=1.15,
                             reserve_pct=25.0)


def test_uncalibrated_prediction_is_unknown() -> None:
    assert _predict(10.0, 50_000.0, calibrated=False).status == "UNKNOWN"


def test_missing_inputs_are_unknown_never_zero() -> None:
    assert _predict(None, 1000.0).status == "UNKNOWN"
    assert _predict(80.0, None).status == "UNKNOWN"


def test_calibrated_prediction_passes_and_fails_on_reserve() -> None:
    ok = _predict(80.0, 1000.0)
    assert ok.status == "PASS" and ok.left_pct is not None and ok.left_pct > 25.0
    short = _predict(30.0, 5000.0)
    assert short.status == "FAIL" and "reserve" in short.message

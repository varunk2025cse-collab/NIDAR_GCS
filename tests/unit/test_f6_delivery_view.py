"""Stage F6: the operator's wording of a delivery, and the kit checklist's
candidates (pure; the API and evidence chain are covered end to end)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.core.config import DroneConfig, DroneRole
from app.core.enums import TaskState
from app.schemas.survivor import DeliveryProgressView
from app.services.delivery_kits import kit_candidates
from app.services.delivery_view import delivery_stage, delivery_view

FLOWN = {"drone_id": "D1", "drone_uuid": str(uuid.uuid4()), "outcome": "RELEASE_OUTCOME_UNKNOWN",
         "release_commanded_at": "t", "release": {"state": "UNCERTAIN"}}


@pytest.mark.parametrize(("state", "dispatch", "delivery", "stage"), [
    (TaskState.PENDING, None, {"outcome": "HOLD_ENDED_NO_RELEASE"}, "WAITING"),
    (TaskState.REASSIGNED, None, {}, "WAITING"),
    (TaskState.ASSIGNED, "REQUIRED", {}, "ASSIGNED"),
    (TaskState.ASSIGNED, "ACKNOWLEDGED", {}, "SENT"),
    (TaskState.ASSIGNED, "TIMED_OUT", {}, "FLIGHT_UNKNOWN"),
    (TaskState.IN_PROGRESS, "VERIFIED", {}, "EN_ROUTE"),
    (TaskState.IN_PROGRESS, "VERIFIED", {"at_target_at": "t"}, "HOLDING"),
    (TaskState.IN_PROGRESS, "VERIFIED",
     {"at_target_at": "t", "release_commanded_at": "t", "release": {"state": "ACKNOWLEDGED"}},
     "RELEASE_COMMANDED"),
    (TaskState.IN_PROGRESS, "VERIFIED", FLOWN, "RELEASE_UNKNOWN"),
    (TaskState.FAILED, None, FLOWN, "FAILED"),
    (TaskState.BLOCKED, "FAILED", {}, "BLOCKED"),
    (TaskState.COMPLETED, None, {}, "COMPLETED"),  # no release evidence: not "delivered"
    (TaskState.COMPLETED, None, {"outcome": "DELIVERED"}, "DELIVERED"),
])
def test_the_stage_never_says_more_than_is_recorded(state, dispatch, delivery, stage) -> None:
    assert delivery_stage(state, {"dispatch": {"state": dispatch}, "delivery": delivery}) == stage


def _view(state, delivery, owner=True):
    task = SimpleNamespace(id=uuid.uuid4(), survivor_id=uuid.uuid4(), state=state,
                           evidence={"delivery": delivery}, blocked_reason=None,
                           assigned_drone_uuid=uuid.uuid4() if owner else None)
    return DeliveryProgressView.model_validate(delivery_view(task, "S001"))


def test_every_flight_is_listed_and_the_open_one_has_no_outcome() -> None:
    view = _view(TaskState.IN_PROGRESS,
                 {"history": [FLOWN], "state": "AT_TARGET", "drone_id": "D2"})
    assert [(a.number, a.drone_id, a.outcome) for a in view.attempts] == [
        (1, "D1", "RELEASE_OUTCOME_UNKNOWN"), (2, "D2", None)]
    assert view.kits_used == 1 and view.drone_id == "D2"

    commanded = _view(TaskState.IN_PROGRESS, {
        "state": "AT_TARGET", "drone_id": "D2", "release_commanded_at": "t",
        "release": {"state": "ACKNOWLEDGED"}})
    assert [(a.number, a.outcome, a.kit_used) for a in commanded.attempts] == [(1, None, True)]


def test_a_waiting_delivery_names_no_aircraft() -> None:
    view = _view(TaskState.PENDING, {"state": "RETRY", "drone_id": "D1", "history": [FLOWN]},
                 owner=False)
    assert view.drone_id is None and view.stage == "WAITING" and len(view.attempts) == 1


def test_the_checklist_offers_delivery_aircraft_with_what_stops_them() -> None:
    def config(drone_id, role, capacity):
        return DroneConfig(drone_id=drone_id, role=role, system_id=1,
                           connection_endpoint="udpin://127.0.0.1:65000",
                           payload_capacity_g=capacity)

    configs = {"S1": config("S1", DroneRole.SCOUT, None),
               "D1": config("D1", DroneRole.DELIVERY, 1000),
               "D2": config("D2", DroneRole.DELIVERY, 1000),
               "D3": config("D3", DroneRole.DELIVERY, None)}
    grip = {"D1": {"items": [{"param": "GRIP_ENABLE", "value": 1.0}]}}
    fleet = SimpleNamespace(drone_config=configs.get,
                            state=lambda d: SimpleNamespace(autopilot_config=grip.get(d)))
    rows = {r["drone_id"]: r["problem"] for r in kit_candidates(fleet, ["S1", "D3", "D1", "D2"])}
    assert list(rows) == ["D1", "D2", "D3"]
    assert rows["D1"] is None and "not read" in rows["D2"] and "capacity" in rows["D3"]

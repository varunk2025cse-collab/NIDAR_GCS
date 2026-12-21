"""Setup / Execution / Debrief mode, configuration lock, operator-input
recording, automatic planning and the decision log.

Software only: fakes stand in for the database and services. Nothing here
contacts an aircraft, and nothing here is evidence of flight behaviour.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from geoalchemy2.shape import from_shape
from shapely.geometry import Polygon as ShapelyPolygon
from starlette.requests import Request

from app.api import operator_inputs
from app.core.config import DroneRole
from app.core.enums import MISSION_TRANSITIONS, CheckStatus, MissionState
from app.core.exceptions import ConflictError, DroneNotReadyError, ValidationError
from app.services.auto_planner import auto_plan
from app.services.decision_log import (
    DECISION_EVENT,
    EMITTED_KINDS,
    FUTURE_KINDS,
    Decision,
    DecisionKind,
    Outcome,
    Provenance,
    decision_view,
    record_decision,
)
from app.services.mission_mode import (
    OPERATOR_INPUT_EVENT,
    PERMITTED_ACTIONS,
    InputCategory,
    OperatingMode,
    classify_input,
    operating_mode,
    require_setup_mode,
    summarise_inputs,
)
from app.services.mission_review import preflight_fingerprint
from app.services.preflight import CheckResult, PreflightReport

SQ = [(11.2300, 77.1200), (11.2300, 77.1209), (11.2309, 77.1209), (11.2309, 77.1200)]


# --- mode -----------------------------------------------------------------
@pytest.mark.parametrize("state", [MissionState.DRAFT, MissionState.READY])
def test_setup_states(state) -> None:
    assert operating_mode(state) is OperatingMode.SETUP


@pytest.mark.parametrize("state", [
    MissionState.PRECHECK, MissionState.ARMING, MissionState.TAKEOFF, MissionState.SEARCHING,
    MissionState.SURVIVOR_RESPONSE, MissionState.DELIVERY, MissionState.RTL,
    MissionState.PAUSED, MissionState.ABORTING, MissionState.EMERGENCY,
])
def test_execution_states(state) -> None:
    assert operating_mode(state) is OperatingMode.EXECUTION


@pytest.mark.parametrize("state", [
    MissionState.COMPLETED, MissionState.ABORTED,
    MissionState.PARTIAL_ABORT_FAILURE, MissionState.FAILED,
])
def test_debrief_states(state) -> None:
    assert operating_mode(state) is OperatingMode.DEBRIEF


def test_every_state_has_a_mode() -> None:
    for state in MissionState:
        assert operating_mode(state) in OperatingMode


def test_execution_never_returns_to_setup_through_the_state_machine() -> None:
    # The mode is derived from the one authoritative state machine. Once a
    # mission has left PRECHECK there is no transition back into SETUP.
    for state, targets in MISSION_TRANSITIONS.items():
        if operating_mode(state) is OperatingMode.EXECUTION and state is not MissionState.PRECHECK:
            assert not any(operating_mode(t) is OperatingMode.SETUP for t in targets), state


def test_execution_permits_only_the_safety_actions() -> None:
    assert PERMITTED_ACTIONS[OperatingMode.EXECUTION] == ("ABORT", "RECALL")
    assert PERMITTED_ACTIONS[OperatingMode.DEBRIEF] == ()


def test_configuration_is_locked_outside_setup() -> None:
    require_setup_mode(MissionState.DRAFT, "Boundary import")
    for state in (MissionState.SEARCHING, MissionState.COMPLETED):
        with pytest.raises(ConflictError) as err:
            require_setup_mode(state, "Boundary import")
        assert err.value.code == "MISSION_CONFIGURATION_LOCKED"


# --- input classification ----------------------------------------------
def test_start_is_always_recorded_as_start() -> None:
    assert classify_input("start_mission", OperatingMode.SETUP) is InputCategory.MISSION_START


def test_setup_work_is_not_an_intervention() -> None:
    assert classify_input("auto_partition", OperatingMode.SETUP) is None
    assert classify_input("abort_mission", OperatingMode.DEBRIEF) is None


def test_abort_and_recall_are_safety_actions_during_execution() -> None:
    assert classify_input("abort_mission", OperatingMode.EXECUTION) is InputCategory.SAFETY_ABORT
    assert classify_input("rtl_all", OperatingMode.EXECUTION) is InputCategory.SAFETY_RECALL


@pytest.mark.parametrize("route", [
    "goto", "pause_mission", "assign_sector", "confirm_survivor", "release_payload", "hold",
])
def test_other_inputs_during_execution_are_interventions(route) -> None:
    assert classify_input(route, OperatingMode.EXECUTION) is InputCategory.INTERVENTION


def test_input_summary_counts_from_records_not_constants() -> None:
    assert summarise_inputs({})["interventions"] == 0
    s = summarise_inputs({"INTERVENTION": 2, "SAFETY_ABORT": 1, "SAFETY_RECALL": 1})
    assert s["interventions"] == 2 and s["safety_actions"] == 2


# --- operator-input recording dependency --------------------------------
class _Events:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> Any:
        self.rows.append(kwargs)
        return SimpleNamespace(occurred_at=datetime.now(UTC), id=uuid.uuid4(), **kwargs)


def _request(method: str, route_name: str, *, token: str | None, mission_id=None, container=None):
    scope = {
        "type": "http", "method": method, "path": "/api/v1/x", "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode())] if token else [],
        "path_params": {"mission_id": str(mission_id)} if mission_id else {},
        "route": SimpleNamespace(name=route_name),
        "app": SimpleNamespace(state=SimpleNamespace(container=container)),
    }
    return Request(scope)


@pytest.fixture
def recorder(monkeypatch):
    @asynccontextmanager
    async def fake_scope():
        yield object()

    principal = SimpleNamespace(operator_id=uuid.uuid4())

    def fake_decode(token: str):
        # Stands in for JWT decoding so no settings (or .env) are loaded.
        if token != "valid-operator-token":
            raise ValueError("bad token")
        return principal

    monkeypatch.setattr(operator_inputs, "session_scope_optional", fake_scope)
    monkeypatch.setattr(operator_inputs, "decode_access_token", fake_decode)
    mission = SimpleNamespace(id=uuid.uuid4(), state=MissionState.SEARCHING)
    events = _Events()

    async def get(_s, _id):
        return mission

    async def active(_s):
        return mission

    container = SimpleNamespace(
        events=events, missions=SimpleNamespace(get=get, active_mission=active),
    )
    return SimpleNamespace(mission=mission, events=events, container=container)


async def _token_for(_recorder) -> str:
    return "valid-operator-token"


async def test_intervention_during_execution_is_recorded(recorder) -> None:
    token = await _token_for(recorder)
    await operator_inputs.track_operator_input(
        _request("POST", "goto", token=token, container=recorder.container)
    )
    assert len(recorder.events.rows) == 1
    row = recorder.events.rows[0]
    assert row["event_type"] == OPERATOR_INPUT_EVENT
    assert row["data"]["category"] == "INTERVENTION"
    assert row["mission_id"] == recorder.mission.id


async def test_abort_is_recorded_as_safety_action(recorder) -> None:
    token = await _token_for(recorder)
    await operator_inputs.track_operator_input(_request(
        "POST", "abort_mission", token=token,
        mission_id=recorder.mission.id, container=recorder.container,
    ))
    assert recorder.events.rows[0]["data"]["category"] == "SAFETY_ABORT"


async def test_reads_and_machine_requests_are_not_recorded(recorder) -> None:
    token = await _token_for(recorder)
    await operator_inputs.track_operator_input(
        _request("GET", "goto", token=token, container=recorder.container)
    )
    await operator_inputs.track_operator_input(
        _request("POST", "goto", token=None, container=recorder.container)
    )
    await operator_inputs.track_operator_input(
        _request("POST", "goto", token="not-a-jwt", container=recorder.container)
    )
    assert recorder.events.rows == []


async def test_setup_work_is_not_recorded(recorder) -> None:
    recorder.mission.state = MissionState.DRAFT
    token = await _token_for(recorder)
    await operator_inputs.track_operator_input(
        _request("POST", "auto_partition", token=token, container=recorder.container)
    )
    assert recorder.events.rows == []


# --- decision log ---------------------------------------------------------
def test_future_decision_kinds_are_separate_from_emitted_ones() -> None:
    assert not set(FUTURE_KINDS) & EMITTED_KINDS
    assert set(FUTURE_KINDS) | EMITTED_KINDS == set(DecisionKind)


async def test_decision_is_recorded_with_reason_and_provenance() -> None:
    events = _Events()
    mission_id = uuid.uuid4()
    await record_decision(events, object(), mission_id, Decision(
        kind=DecisionKind.SECTOR_ASSIGNED, outcome=Outcome.APPLIED,
        reason="balances workload", drone_id="D1", sector_code="S1",
        evidence={"workload_basis": "ROUTE_LENGTH_ONLY"},
    ), provenance=Provenance.TEST)
    row = events.rows[0]
    assert row["event_type"] == DECISION_EVENT
    assert row["data"]["provenance"] == "TEST"
    view = decision_view(SimpleNamespace(
        id=uuid.uuid4(), mission_id=mission_id, occurred_at=datetime.now(UTC),
        event_type=DECISION_EVENT, data=row["data"],
    ))
    assert view["kind"] == "SECTOR_ASSIGNED" and view["reason"] == "balances workload"
    assert view["drone_id"] == "D1" and view["evidence"]["workload_basis"] == "ROUTE_LENGTH_ONLY"


def test_non_decision_events_are_not_shown_as_decisions() -> None:
    other = SimpleNamespace(id=uuid.uuid4(), mission_id=None, occurred_at=datetime.now(UTC),
                            event_type="MISSION_STATE_CHANGED", data={})
    assert decision_view(other) is None


# --- automatic planning ----------------------------------------------------
@dataclass
class _Sector:
    sector_code: str
    area_m2: float
    attributes: dict[str, Any] = field(default_factory=dict)


class _Search:
    def __init__(
        self, *, assign_fails: bool = False, route_fails: str | None = None,
        assign_only: int | None = None,
    ) -> None:
        self.sectors: list[_Sector] = []
        self.assign_fails = assign_fails
        self.route_fails = route_fails
        self.assign_only = assign_only

    async def list_sectors(self, _s, _m):
        return list(self.sectors)

    async def auto_partition(self, _s, _mission, count):
        self.sectors = [_Sector(f"S{i + 1}", 5000.0) for i in range(count)]
        return list(self.sectors)

    async def generate_waypoints(self, _s, sector, *, line_spacing_m, altitude_m, speed_mps):
        if sector.sector_code == self.route_fails:
            raise ValidationError("Generated route leaves its sector between waypoints.")
        length = 1000.0 + len(sector.sector_code)
        sector.attributes["route_metrics"] = {
            "route_length_m": length,
            "estimated_duration_s": length / speed_mps if speed_mps else None,
        }

    async def auto_assign(self, _s, _mission, _principal):
        if self.assign_fails:
            raise DroneNotReadyError("No connected scout aircraft to assign sectors to")
        pairs = [(s.sector_code, f"D{i + 1}") for i, s in enumerate(self.sectors)]
        if self.assign_only is not None:
            pairs = pairs[: self.assign_only]
        return pairs, "ESTIMATED_DURATION"


def _services(search: _Search, drones=("D1", "D2", "D3")):
    roles = {"D1": DroneRole.SCOUT, "D2": DroneRole.SCOUT, "D3": DroneRole.DELIVERY}

    async def mission_drone_ids(_s, _m):
        return list(drones)

    return SimpleNamespace(
        search=search,
        missions=SimpleNamespace(mission_drone_ids=mission_drone_ids),
        fleet=SimpleNamespace(drone_config=lambda d: SimpleNamespace(role=roles[d])),
        events=_Events(),
    )


def _mission(state=MissionState.DRAFT, area=SQ, altitude=30.0):
    return SimpleNamespace(
        id=uuid.uuid4(), state=state, search_altitude_m=altitude,
        search_area=(
            from_shape(ShapelyPolygon([(lo, la) for la, lo in area]), srid=4326) if area else None
        ),
    )


async def test_auto_plan_partitions_routes_and_allocates_scouts() -> None:
    services = _services(_Search())
    result = await auto_plan(object(), _mission(), services=services, line_spacing_m=20,
                             speed_mps=5, altitude_m=None, principal=None)
    out = result.as_dict()
    assert out["geometry"]["status"] == "VALID"
    assert out["planning"]["status"] == "PLANNED"
    assert out["planning"]["scouts"] == ["D1", "D2"]  # the delivery aircraft does not search
    assert [s["drone_id"] for s in out["planning"]["sectors"]] == ["D1", "D2"]
    assert out["planning"]["estimated_search_duration_s"] == pytest.approx(1002 / 5)
    assert out["readiness"]["status"] == "NOT_EVALUATED"
    assert out["execution_authorization"]["status"] == "NOT_GRANTED"
    kinds = [r["data"]["decision"]["kind"] for r in services.events.rows]
    assert kinds.count("SECTORS_PARTITIONED") == 1
    assert kinds.count("ROUTE_GENERATED") == 2 and kinds.count("SECTOR_ASSIGNED") == 2


async def test_auto_plan_is_partial_when_no_scout_is_linked() -> None:
    services = _services(_Search(assign_fails=True))
    result = await auto_plan(object(), _mission(), services=services, line_spacing_m=20,
                             speed_mps=None, altitude_m=None, principal=None)
    out = result.as_dict()
    assert out["planning"]["status"] == "PARTIAL"
    codes = [i["code"] for i in out["planning"]["issues"]]
    assert "ALLOCATION_BLOCKED" in codes and "DURATION_UNKNOWN" in codes
    assert services.events.rows[-1]["data"]["decision"]["outcome"] == "BLOCKED"


def _decisions(services) -> list[tuple[str, str, str | None]]:
    return [
        (d["kind"], d["outcome"], d["sector_code"])
        for d in (r["data"]["decision"] for r in services.events.rows)
    ]


async def test_failed_route_is_recorded_with_the_allocation_it_stops() -> None:
    # Regression: a route failure used to appear only in the response, so the
    # decision log showed the successful steps and silently omitted the rest.
    services = _services(_Search(route_fails="S2"))
    result = await auto_plan(object(), _mission(), services=services, line_spacing_m=20,
                             speed_mps=5, altitude_m=None, principal=None)
    assert "ROUTE_FAILED" in [i["code"] for i in result.as_dict()["planning"]["issues"]]
    assert _decisions(services) == [
        ("SECTORS_PARTITIONED", "APPLIED", None),
        ("ROUTE_GENERATED", "APPLIED", "S1"),
        ("ROUTE_GENERATED", "FAILED", "S2"),
        ("ALLOCATION_BLOCKED", "BLOCKED", None),
    ]
    failed = services.events.rows[2]["data"]["decision"]
    assert "leaves its sector" in failed["reason"]
    blocked = services.events.rows[3]["data"]["decision"]
    assert blocked["evidence"]["unrouted_sector"] == "S2"


async def test_sectors_left_without_a_scout_are_recorded() -> None:
    services = _services(_Search(assign_only=1))
    result = await auto_plan(object(), _mission(), services=services, line_spacing_m=20,
                             speed_mps=5, altitude_m=None, principal=None)
    assert result.as_dict()["planning"]["status"] == "PARTIAL"
    last = services.events.rows[-1]["data"]["decision"]
    assert (last["kind"], last["outcome"]) == ("ALLOCATION_BLOCKED", "BLOCKED")
    assert last["evidence"]["unassigned_sectors"] == ["S2"]
    assert ("SECTOR_ASSIGNED", "APPLIED", "S1") in _decisions(services)


async def test_a_complete_plan_records_no_blocked_allocation() -> None:
    services = _services(_Search())
    await auto_plan(object(), _mission(), services=services, line_spacing_m=20,
                    speed_mps=5, altitude_m=None, principal=None)
    assert all(outcome == "APPLIED" for _, outcome, _ in _decisions(services))


async def test_auto_plan_needs_a_boundary() -> None:
    result = await auto_plan(object(), _mission(area=None), services=_services(_Search()),
                             line_spacing_m=20, speed_mps=None, altitude_m=None, principal=None)
    assert result.geometry_status == "MISSING" and result.planning_status == "FAILED"


async def test_auto_plan_needs_scouts() -> None:
    result = await auto_plan(object(), _mission(), services=_services(_Search(), drones=("D3",)),
                             line_spacing_m=20, speed_mps=None, altitude_m=None, principal=None)
    assert [i.code for i in result.issues] == ["NO_SCOUTS"]


async def test_auto_plan_needs_search_altitude() -> None:
    result = await auto_plan(object(), _mission(altitude=None), services=_services(_Search()),
                             line_spacing_m=20, speed_mps=None, altitude_m=None, principal=None)
    assert [i.code for i in result.issues] == ["NO_SEARCH_ALTITUDE"]


async def test_auto_plan_refuses_to_overwrite_a_plan() -> None:
    search = _Search()
    search.sectors = [_Sector("S1", 1.0)]
    with pytest.raises(ConflictError):
        await auto_plan(object(), _mission(), services=_services(search), line_spacing_m=20,
                        speed_mps=None, altitude_m=None, principal=None)


async def test_auto_plan_is_locked_during_execution() -> None:
    with pytest.raises(ConflictError) as err:
        await auto_plan(object(), _mission(state=MissionState.SEARCHING),
                        services=_services(_Search()), line_spacing_m=20,
                        speed_mps=None, altitude_m=None, principal=None)
    assert err.value.code == "MISSION_CONFIGURATION_LOCKED"


async def test_auto_plan_is_deterministic() -> None:
    a = await auto_plan(object(), _mission(), services=_services(_Search()), line_spacing_m=20,
                        speed_mps=5, altitude_m=None, principal=None)
    b = await auto_plan(object(), _mission(), services=_services(_Search()), line_spacing_m=20,
                        speed_mps=5, altitude_m=None, principal=None)
    da, db = a.as_dict(), b.as_dict()
    da.pop("mission_id"), db.pop("mission_id")
    assert da == db


# --- readiness evidence ----------------------------------------------------
def test_unknown_and_fail_block_readiness() -> None:
    for status in (CheckStatus.UNKNOWN, CheckStatus.FAIL):
        report = PreflightReport(mission_id=uuid.uuid4(), checks=[
            CheckResult("GPS", CheckStatus.PASS), CheckResult("BATTERY", status),
        ])
        assert not report.ready


def test_evidence_is_reported_but_does_not_change_the_approval_fingerprint() -> None:
    check = CheckResult("GPS", CheckStatus.PASS, drone="D1", observed=12)
    report = PreflightReport(mission_id=uuid.uuid4(), checks=[check])
    before = preflight_fingerprint(report)
    check.source = "aircraft telemetry (D1)"
    check.observed_at = report.generated_at
    assert preflight_fingerprint(report) == before
    out = report.as_dict()["checks"][0]
    assert out["source"] == "aircraft telemetry (D1)"
    assert out["evidence_age_s"] == 0.0
    assert report.as_dict()["valid_until"]


def test_never_observed_evidence_has_no_age() -> None:
    report = PreflightReport(mission_id=uuid.uuid4(), checks=[
        CheckResult("CONNECTION", CheckStatus.FAIL, drone="D1", source="aircraft telemetry (D1)"),
    ])
    out = report.as_dict()["checks"][0]
    assert out["observed_at"] is None and out["evidence_age_s"] is None


def test_classified_route_names_exist() -> None:
    # The safety/start classification is keyed by endpoint name; a rename
    # would silently turn ABORT into an "intervention". Pin the names.
    from app.api.missions import router

    names = {getattr(r, "name", None) for r in router.routes}
    assert {"start_mission", "abort_mission", "rtl_all"} <= names

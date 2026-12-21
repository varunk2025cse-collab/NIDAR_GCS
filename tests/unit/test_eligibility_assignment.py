"""Stage D phase D2: aircraft eligibility and deterministic selection.

Pure tests: frozen facts in, a result out. No database, no aircraft, no
network. Synthetic aircraft ids only (SYN-*).
"""

from __future__ import annotations

import dataclasses
import random
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import DroneRole, SafetyThresholds
from app.core.energy import EnergyModelConfig
from app.core.enums import (
    AlertSeverity,
    ConnectionState,
    GeofenceStatus,
    TaskState,
    TaskType,
    TelemetryStatus,
)
from app.services.assignment import RankingPolicy, select_aircraft_for_task
from app.services.eligibility import (
    POLICY_VERSION,
    AircraftFacts,
    CameraFact,
    Capability,
    CommitmentFact,
    EligibilityPolicy,
    LogicalRole,
    ReasonStatus,
    TaskFacts,
    derive_capabilities,
    derive_role,
    evaluate_eligibility,
)

MISSION = uuid.UUID(int=1)
OTHER_MISSION = uuid.UUID(int=2)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
BASE = (10.0, 70.0)  # synthetic area

# Production-default thresholds, built without Settings so no .env is read.
UNCALIBRATED = EligibilityPolicy.from_settings(SimpleNamespace(safety=SafetyThresholds()),
                                              EnergyModelConfig())
CALIBRATED = dataclasses.replace(UNCALIBRATED, energy_calibrated=True)

SCOUT_CAMERA = (CameraFact(kind="VISIBLE", enabled=True, detector=True),)


def uid(name: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, name)


def aircraft(drone_id: str = "SYN-S1", **over) -> AircraftFacts:
    u = uid(drone_id)
    base = dict(
        drone_id=drone_id, drone_uuid=u, record_uuid=u, configured=True, enabled=True,
        declared_role=DroneRole.SCOUT, payload_capacity_g=None, cameras=SCOUT_CAMERA,
        member_of_mission=True, other_missions=(), connection_state=ConnectionState.CONNECTED,
        identity_status="VERIFIED", identity_verified=True,
        battery_pct=90.0, battery_status=TelemetryStatus.FRESH, battery_age_s=1.0,
        position=BASE, position_status=TelemetryStatus.FRESH, position_age_s=0.5,
        home=BASE, in_air=False, in_air_status=TelemetryStatus.FRESH,
        health_ok=True, health_status=TelemetryStatus.FRESH, health_failing=(),
        geofence_status=GeofenceStatus.INSIDE, safety_alerts=(), busy_with_command=None,
        commitments=(),
    )
    base.update(over)
    return AircraftFacts(**base)


def delivery_aircraft(drone_id: str = "SYN-D1", **over) -> AircraftFacts:
    over.setdefault("declared_role", DroneRole.DELIVERY)
    over.setdefault("payload_capacity_g", 1000)
    over.setdefault("cameras", ())
    return aircraft(drone_id, **over)


def search_task(**over) -> TaskFacts:
    base = dict(task_id=uid("task-s1"), mission_id=MISSION, task_type=TaskType.SEARCH_SECTOR,
                state=TaskState.ELIGIBILITY_CHECK, target=(10.001, 70.0),
                work_end=(10.002, 70.0), work_distance_m=300.0)
    base.update(over)
    return TaskFacts(**base)


def evaluate(task=None, a=None, policy=UNCALIBRATED):
    return evaluate_eligibility(task or search_task(), a or aircraft(), policy,
                                mission_id=MISSION, evaluated_at=NOW)


def codes(result, status=None):
    return [r.code for r in result.reasons if status is None or r.status is status]


# ---------------------------------------------------------------------------
# eligibility (brief section 11, eligibility cases 1-15)
# ---------------------------------------------------------------------------
def test_01_verified_aircraft_with_all_evidence_is_eligible() -> None:
    r = evaluate()
    assert r.eligible and r.blockers == ()
    assert r.policy_version == POLICY_VERSION and r.evaluated_at == NOW
    assert r.aircraft_id == "SYN-S1" and r.mission_id == MISSION
    # uncalibrated energy model: threshold only, and it says so
    assert "ENERGY_NOT_COSTED" in codes(r, ReasonStatus.INFO)


def test_02_aircraft_in_another_mission_is_not_eligible() -> None:
    r = evaluate(a=aircraft(member_of_mission=False, other_missions=(OTHER_MISSION,)))
    assert not r.eligible and "MEMBER_OF_OTHER_MISSION" in r.blockers


def test_03_connected_aircraft_not_in_the_mission_is_never_eligible() -> None:
    r = evaluate(a=aircraft(member_of_mission=False))
    assert r.evidence["connection_state"] == "CONNECTED"
    assert not r.eligible and "NOT_MISSION_MEMBER" in r.blockers


@pytest.mark.parametrize(("status", "verified", "code"), [
    ("UNVERIFIED", False, "IDENTITY_UNVERIFIED"),
    ("PENDING", False, "IDENTITY_UNVERIFIED"),
    ("REJECTED", False, "IDENTITY_REJECTED"),
    ("VERIFIED", False, "IDENTITY_UNVERIFIED"),  # flags disagree: not trusted
])
def test_04_unverified_identity(status, verified, code) -> None:
    r = evaluate(a=aircraft(identity_status=status, identity_verified=verified))
    assert not r.eligible and code in r.blockers


def test_04b_identity_must_map_to_the_stored_record() -> None:
    r = evaluate(a=aircraft(record_uuid=uuid.uuid4()))
    assert "IDENTITY_RECORD_MISMATCH" in r.blockers
    r = evaluate(a=aircraft(configured=False, drone_uuid=None))
    assert "AIRCRAFT_NOT_REGISTERED" in r.blockers


def test_05_missing_capability() -> None:
    r = evaluate(a=aircraft(cameras=()))
    assert not r.eligible and "SEARCH_SENSOR_NOT_CONFIGURED" in r.blockers
    r = evaluate(a=aircraft(cameras=(CameraFact("DEPTH", True, True),)))
    assert "SEARCH_SENSOR_NOT_CONFIGURED" in r.blockers  # depth camera cannot search
    r = evaluate(a=aircraft(cameras=(CameraFact("VISIBLE", False, True),)))
    assert "SEARCH_SENSOR_NOT_CONFIGURED" in r.blockers  # disabled camera


def test_06_capability_mismatch() -> None:
    # A delivery aircraft cannot take a search task ...
    r = evaluate(a=delivery_aircraft())
    assert not r.eligible and "SEARCH_SENSOR_NOT_CONFIGURED" in r.blockers
    # ... a camera alone without detector or SCOUT role is not search capability
    r = evaluate(a=delivery_aircraft(cameras=(CameraFact("VISIBLE", True, False),)))
    assert "SEARCH_CAPABILITY_MISSING" in r.blockers
    # ... and a scout cannot take a delivery task
    t = search_task(task_type=TaskType.DELIVER_SURVIVOR_KIT, work_distance_m=None,
                    payload_mass_g=500)
    r = evaluate(t, aircraft())
    assert "PAYLOAD_CAPACITY_UNKNOWN" in r.blockers


def test_07_missing_battery_is_unknown_not_full() -> None:
    r = evaluate(a=aircraft(battery_pct=None, battery_status=TelemetryStatus.NO_DATA,
                            battery_age_s=None))
    assert not r.eligible and "BATTERY_UNKNOWN" in r.blockers
    assert not any(c.startswith("BATTERY_THRESHOLD") for c in codes(r))
    # a FRESH stream whose value has no percentage is still unknown
    r = evaluate(a=aircraft(battery_pct=None))
    assert "BATTERY_UNKNOWN" in r.blockers


def test_08_stale_battery() -> None:
    r = evaluate(a=aircraft(battery_status=TelemetryStatus.STALE, battery_age_s=12.0))
    assert not r.eligible and "BATTERY_STALE" in r.blockers


def test_09_missing_position() -> None:
    r = evaluate(a=aircraft(position=None, position_status=TelemetryStatus.NO_DATA))
    assert not r.eligible and "POSITION_UNKNOWN" in r.blockers


def test_10_stale_position() -> None:
    r = evaluate(a=aircraft(position_status=TelemetryStatus.STALE, position_age_s=6.0))
    assert not r.eligible and "POSITION_STALE" in r.blockers


def test_11_insufficient_battery_reserve() -> None:
    # Uncalibrated: below the configured take-off minimum (50 %)
    r = evaluate(a=aircraft(battery_pct=45.0))
    assert "BATTERY_BELOW_TASK_MINIMUM" in r.blockers
    # Critical (25 %) always blocks
    r = evaluate(a=aircraft(battery_pct=20.0))
    assert "BATTERY_CRITICAL" in r.blockers
    # Calibrated: the costed task would eat into the reserve
    far = search_task(target=(10.05, 70.0), work_end=(10.06, 70.0), work_distance_m=4000.0)
    r = evaluate(far, aircraft(battery_pct=60.0), CALIBRATED)
    assert "BATTERY_INSUFFICIENT_FOR_TASK" in r.blockers
    r = evaluate(search_task(), aircraft(battery_pct=90.0), CALIBRATED)
    assert r.eligible and "BATTERY_SUFFICIENT_FOR_TASK" in codes(r, ReasonStatus.PASS)


def test_11b_flying_aircraft_needs_a_costed_estimate() -> None:
    r = evaluate(a=aircraft(in_air=True))
    assert "ENERGY_MODEL_UNCALIBRATED" in r.blockers
    r = evaluate(a=aircraft(in_air=True), policy=CALIBRATED)
    assert r.eligible


def test_11c_calibrated_cost_needs_home_and_route() -> None:
    r = evaluate(a=aircraft(home=None), policy=CALIBRATED)
    assert "ENERGY_COST_UNKNOWN" in r.blockers
    r = evaluate(search_task(work_distance_m=None), policy=CALIBRATED)
    assert "ENERGY_COST_UNKNOWN" in r.blockers


def test_12_incompatible_existing_task() -> None:
    held = CommitmentFact(uuid.uuid4(), MISSION, TaskType.SEARCH_SECTOR, TaskState.IN_PROGRESS)
    r = evaluate(a=aircraft(commitments=(held,)))
    assert not r.eligible and "AIRCRAFT_COMMITTED" in r.blockers
    elsewhere = CommitmentFact(uuid.uuid4(), OTHER_MISSION, TaskType.SEARCH_SECTOR,
                               TaskState.ASSIGNED)
    r = evaluate(a=aircraft(commitments=(elsewhere,)))
    assert "COMMITTED_TO_OTHER_MISSION" in r.blockers
    # holding *this* task is not a conflict (re-evaluation of the owner)
    t = search_task(state=TaskState.ASSIGNED, assigned_drone_uuid=uid("SYN-S1"))
    own = CommitmentFact(t.task_id, MISSION, TaskType.SEARCH_SECTOR, TaskState.ASSIGNED)
    r = evaluate(t, aircraft(commitments=(own,)))
    assert r.eligible and "CURRENT_OWNER" in codes(r, ReasonStatus.INFO)


def test_13_safety_restriction() -> None:
    r = evaluate(a=aircraft(safety_alerts=(("BATTERY_EMERGENCY", AlertSeverity.EMERGENCY),)))
    assert "SAFETY_RESTRICTION_ACTIVE" in r.blockers
    r = evaluate(a=aircraft(safety_alerts=(("GPS_WEAK", AlertSeverity.WARNING),)))
    assert r.eligible  # a warning is not a restriction
    r = evaluate(a=aircraft(geofence_status=GeofenceStatus.BREACHED))
    assert "GEOFENCE_BREACHED" in r.blockers
    r = evaluate(a=aircraft(in_air=True, geofence_status=GeofenceStatus.UNKNOWN),
                 policy=CALIBRATED)
    assert "GEOFENCE_STATUS_UNKNOWN" in r.blockers


def test_14_deactivated_aircraft() -> None:
    r = evaluate(a=aircraft(enabled=False))
    assert not r.eligible and "AIRCRAFT_DISABLED" in r.blockers


@pytest.mark.parametrize(("over", "code"), [
    ({"connection_state": ConnectionState.DISCOVERING}, "LINK_NOT_ESTABLISHED"),
    ({"connection_state": ConnectionState.IDENTIFYING}, "LINK_NOT_ESTABLISHED"),
    ({"connection_state": ConnectionState.DEGRADED}, "LINK_DEGRADED"),
    ({"connection_state": ConnectionState.DISCONNECTED}, "LINK_DOWN"),
    ({"in_air": None, "in_air_status": TelemetryStatus.NO_DATA}, "FLIGHT_STATE_UNKNOWN"),
    ({"health_ok": None, "health_status": TelemetryStatus.NO_DATA}, "HEALTH_UNKNOWN"),
    ({"health_ok": False, "health_failing": ("gyrometer_calibration_ok",)}, "HEALTH_FAULT"),
    ({"busy_with_command": "ARM"}, "COMMAND_IN_PROGRESS"),
])
def test_15_unknown_or_unready_operational_state(over, code) -> None:
    r = evaluate(a=aircraft(**over))
    assert not r.eligible and code in r.blockers


def test_not_armable_on_the_ground_is_not_a_health_fault() -> None:
    r = evaluate(a=aircraft(health_ok=False, health_failing=("armable",)))
    assert r.eligible


def test_closed_or_foreign_task_is_never_evaluable() -> None:
    assert "TASK_CLOSED" in evaluate(search_task(state=TaskState.COMPLETED)).blockers
    assert "TASK_MISSION_MISMATCH" in evaluate(search_task(mission_id=OTHER_MISSION)).blockers
    assert "SEARCH_ROUTE_MISSING" in evaluate(search_task(target=None)).blockers
    t = search_task(task_type=TaskType.REASSIGN_TASK)
    assert "TASK_NOT_AIRCRAFT_ASSIGNABLE" in evaluate(t).blockers


def test_delivery_is_blocked_until_stage_f_provides_kit_evidence() -> None:
    t = search_task(task_type=TaskType.DELIVER_SURVIVOR_KIT, work_distance_m=None,
                    target=(10.001, 70.0), work_end=(10.001, 70.0))
    r = evaluate(t, delivery_aircraft())
    assert {"PAYLOAD_COMPATIBILITY_UNKNOWN", "PAYLOAD_LOADED_UNKNOWN",
            "ENERGY_MODEL_UNCALIBRATED"} <= set(r.blockers)
    loaded = dataclasses.replace(t, payload_mass_g=500, payload_loaded_by_drone=(uid("SYN-D1"),))
    r = evaluate(loaded, delivery_aircraft(), CALIBRATED)
    assert r.eligible, r.blockers
    heavy = dataclasses.replace(loaded, payload_mass_g=1500)
    assert "PAYLOAD_TOO_HEAVY" in evaluate(heavy, delivery_aircraft(), CALIBRATED).blockers
    # the existing allow_uncalibrated_delivery switch keeps its meaning
    permissive = dataclasses.replace(UNCALIBRATED, allow_uncalibrated_delivery=True)
    r = evaluate(loaded, delivery_aircraft(), permissive)
    assert r.eligible and "ENERGY_NOT_COSTED" in codes(r, ReasonStatus.INFO)


def test_recovery_only_by_the_subject_and_needs_a_link() -> None:
    t = search_task(task_type=TaskType.RECOVER_AIRCRAFT, subject_drone_uuid=uid("SYN-S1"),
                    target=None)
    low = aircraft(battery_pct=10.0, safety_alerts=(("BATTERY_EMERGENCY",
                                                     AlertSeverity.EMERGENCY),))
    assert evaluate(t, low).eligible  # low battery is why it is being recovered
    assert "NOT_RECOVERY_SUBJECT" in evaluate(t, aircraft("SYN-S2")).blockers
    lost = aircraft(connection_state=ConnectionState.DISCONNECTED)
    assert "LINK_DOWN" in evaluate(t, lost).blockers


def test_result_is_deterministic_and_serialisable() -> None:
    a, b = evaluate(), evaluate()
    assert a == b and a.as_dict() == b.as_dict()
    assert a.as_dict()["reasons"][0].keys() == {"code", "status", "message", "check"}


def test_evidence_holds_decision_time_values_not_raw_telemetry() -> None:
    ev = evaluate().evidence
    assert ev["battery_pct"] == 90.0 and ev["battery_status"] == "FRESH"
    assert "position" not in ev  # coordinates are not copied into decisions


# ---------------------------------------------------------------------------
# role derivation
# ---------------------------------------------------------------------------
def test_roles_come_from_capability_evidence() -> None:
    assert derive_role(derive_capabilities(aircraft())) is LogicalRole.SEARCH
    assert derive_role(derive_capabilities(delivery_aircraft())) is LogicalRole.DELIVERY
    both = delivery_aircraft(cameras=SCOUT_CAMERA)
    assert derive_role(derive_capabilities(both)) is LogicalRole.SEARCH_AND_DELIVERY
    assert derive_capabilities(both)[Capability.SEARCH] == "camera_with_onboard_detector"
    nothing = aircraft(declared_role=DroneRole.RELAY, cameras=())
    assert derive_role(derive_capabilities(nothing)) is LogicalRole.NONE
    # a DELIVERY role with no configured capacity is not delivery capable
    assert derive_capabilities(delivery_aircraft(payload_capacity_g=None)) == {}


def test_names_never_influence_roles() -> None:
    for name in ("SYN-DELIVERY-1", "SYN-SCOUT-9", "D1", "D3"):
        a = delivery_aircraft(name)
        assert derive_role(derive_capabilities(a)) is LogicalRole.DELIVERY
        s = aircraft(name)
        assert derive_role(derive_capabilities(s)) is LogicalRole.SEARCH


# ---------------------------------------------------------------------------
# selection (brief section 11, assignment cases 1-12)
# ---------------------------------------------------------------------------
def select(candidates, task=None, policy=UNCALIBRATED, ranking=None):
    return select_aircraft_for_task(task or search_task(), candidates, policy,
                                    mission_id=MISSION, evaluated_at=NOW, ranking=ranking)


def test_a01_one_eligible_aircraft() -> None:
    rec = select([aircraft("SYN-S1")])
    assert rec.selected_aircraft_id == "SYN-S1" and not rec.committed
    assert rec.explanation == "SYN-S1 is the only eligible aircraft"


def test_a02_multiple_eligible_nearest_wins() -> None:
    near = aircraft("SYN-S2", position=(10.0009, 70.0))
    far = aircraft("SYN-S1", position=(9.99, 70.0))
    rec = select([far, near])
    assert rec.selected_aircraft_id == "SYN-S2"
    assert [r.aircraft_id for r in rec.ranking] == ["SYN-S2", "SYN-S1"]
    assert "distance" in rec.explanation


def test_a03_capability_mismatch_is_excluded() -> None:
    rec = select([delivery_aircraft("SYN-D1", position=(10.001, 70.0)), aircraft("SYN-S1")])
    assert rec.selected_aircraft_id == "SYN-S1"
    assert [c.aircraft_id for c in rec.rejected] == ["SYN-D1"]


def test_a04_unknown_telemetry_is_excluded_even_when_closest() -> None:
    near_unknown = aircraft("SYN-S2", position=(10.001, 70.0), battery_pct=None,
                            battery_status=TelemetryStatus.NO_DATA)
    rec = select([near_unknown, aircraft("SYN-S1", position=(9.99, 70.0))])
    assert rec.selected_aircraft_id == "SYN-S1"
    assert "BATTERY_UNKNOWN" in rec.rejected[0].blockers


def test_a05_stable_tie_break_by_drone_id() -> None:
    rec = select([aircraft("SYN-S9"), aircraft("SYN-S1"), aircraft("SYN-S5")])
    assert [r.aircraft_id for r in rec.ranking] == ["SYN-S1", "SYN-S5", "SYN-S9"]
    assert "tie broken by drone_id" in rec.explanation


def test_a06_identical_input_identical_result_in_any_order() -> None:
    fleet = [aircraft(f"SYN-S{i}", position=(10.0 + i * 0.0003, 70.0),
                      battery_pct=60.0 + i * 3) for i in range(1, 7)]
    first = select(fleet)
    rng = random.Random(7)
    for _ in range(20):
        shuffled = fleet[:]
        rng.shuffle(shuffled)
        assert select(shuffled) == first


def test_a07_ranking_follows_reliable_evidence() -> None:
    s1, s2 = aircraft("SYN-S1"), aircraft("SYN-S2", battery_pct=70.0)
    assert select([s1, s2]).selected_aircraft_id == "SYN-S1"  # more battery
    s1_low = dataclasses.replace(s1, battery_pct=60.0)
    assert select([s1_low, s2]).selected_aircraft_id == "SYN-S2"


def test_a07b_distance_jitter_inside_a_bucket_does_not_flip() -> None:
    a = aircraft("SYN-S2", position=(10.0, 70.0))
    b = aircraft("SYN-S1", position=(10.00005, 70.0))  # ~5 m different
    assert select([a, b]).selected_aircraft_id == "SYN-S1"  # tie -> drone_id


def test_a08_no_eligible_candidate_returns_no_assignment() -> None:
    rec = select([aircraft("SYN-S1", member_of_mission=False),
                  aircraft("SYN-S2", battery_pct=None)])
    assert rec.selected_aircraft_id is None and rec.ranking == ()
    assert rec.explanation.startswith("No eligible aircraft")
    summary = rec.as_dict()["blocker_summary"]
    assert summary == {"BATTERY_UNKNOWN": 1, "NOT_MISSION_MEMBER": 1}
    assert select([]).explanation == "No eligible aircraft: no candidates in the mission"


def test_a09_single_role_preferred_over_multi_role() -> None:
    multi = delivery_aircraft("SYN-A1", cameras=SCOUT_CAMERA, position=(10.001, 70.0))
    scout = aircraft("SYN-S1", position=(9.995, 70.0))
    rec = select([multi, scout])
    assert rec.selected_aircraft_id == "SYN-S1"
    assert "role fit" in rec.explanation


def test_a10_names_do_not_affect_selection() -> None:
    plain = select([aircraft("SYN-S1", position=(9.99, 70.0)),
                    aircraft("SYN-S2", position=(10.0009, 70.0))])
    renamed = select([aircraft("SYN-S1", position=(9.99, 70.0)),
                      aircraft("SYN-S2", position=(10.0009, 70.0))])
    assert plain.selected_aircraft_id == renamed.selected_aircraft_id == "SYN-S2"
    # AircraftFacts has no name field at all: nothing to be influenced by
    assert "name" not in {f.name for f in dataclasses.fields(AircraftFacts)}


def test_a11_missing_numbers_never_become_zero() -> None:
    no_target = search_task(task_type=TaskType.VERIFY_DETECTION, target=None, work_end=None,
                            work_distance_m=None)
    rec = select([aircraft("SYN-S2"), aircraft("SYN-S1")], task=no_target)
    assert all(r.distance_m is None for r in rec.ranking)
    assert all(r.key[2] == 1 for r in rec.ranking)  # unknown, not 0 (key[0]=free-first)


def test_a12_no_random_behaviour() -> None:
    fleet = [aircraft(f"SYN-S{i}") for i in range(1, 5)]
    state = random.getstate()
    results = {select(fleet).selected_aircraft_id for _ in range(50)}
    assert results == {"SYN-S1"}
    assert random.getstate() == state  # the engine never touched the RNG


def test_hysteresis_keeps_the_current_owner() -> None:
    owner = uid("SYN-S2")
    t = search_task(state=TaskState.REASSIGNED, assigned_drone_uuid=owner)
    near = aircraft("SYN-S1", position=(10.0009, 70.0))
    held = aircraft("SYN-S2", position=(10.0, 70.0))  # ~100 m further than SYN-S1
    rec = select([near, held], task=t)
    assert rec.selected_aircraft_id == "SYN-S2"
    assert rec.explanation.startswith("Current owner SYN-S2 kept")
    much_nearer = aircraft("SYN-S1", position=(10.001, 70.0))
    far_owner = aircraft("SYN-S2", position=(9.996, 70.0))
    rec = select([much_nearer, far_owner], task=t)
    assert rec.selected_aircraft_id == "SYN-S1" and "beyond hysteresis" in rec.explanation
    rec = select([near, held], task=t, ranking=RankingPolicy(hysteresis_m=50.0))
    assert rec.selected_aircraft_id == "SYN-S1"


def test_duplicate_candidates_are_refused() -> None:
    with pytest.raises(ValueError):
        select([aircraft("SYN-S1"), aircraft("SYN-S1")])


def test_recommendation_serialises_as_a_recommendation() -> None:
    d = select([aircraft("SYN-S1")]).as_dict()
    assert d["kind"] == "RECOMMENDATION" and d["committed"] is False
    assert d["policy_version"] == "D4-assignment-1"  # bumped: D4 free-first ranking
    assert d["eligibility_policy_version"] == POLICY_VERSION

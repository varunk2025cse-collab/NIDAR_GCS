"""Stage 2: the mission time and battery budget -- the rules that decide what
the operator is told. No database: the whole-budget path is exercised by the
integration run against nidar_gcs_itest."""

from __future__ import annotations

import time
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import DroneRole, TelemetryFreshnessConfig
from app.core.energy import CalibrationRecord, EnergyModelConfig
from app.core.enums import TelemetryStatus
from app.core.freshness import FreshnessPolicy, TimedValue
from app.services.delivery_kits import KitEvidence
from app.services.mission_budget import (
    Basis,
    BatteryModel,
    Deadline,
    Item,
    Work,
    _aircraft,
    _kits,
    _return_speed,
    battery_model_state,
    deadline_state,
)

LIMIT = 1800.0   # a 30-minute flight window, for the arithmetic only


# --- the deadline ------------------------------------------------------------
@pytest.mark.parametrize(("elapsed", "known", "complete", "expected"), [
    (600, 600, True, Deadline.ON_TRACK),          # complete estimate that fits
    (600, 600, False, Deadline.UNKNOWN),          # fits so far, but parts are unknown
    (600, 1500, False, Deadline.AT_RISK),         # even the known part does not fit
    (600, 1500, True, Deadline.AT_RISK),
    (1900, 0, True, Deadline.DEADLINE_EXCEEDED),
    (None, 0, False, Deadline.UNKNOWN),           # not started, nothing known
])
def test_deadline_is_on_track_only_on_a_complete_estimate(elapsed, known, complete,
                                                          expected) -> None:
    assert deadline_state(elapsed, LIMIT, known, complete) is expected


def test_the_bonus_is_never_claimed_on_missing_evidence() -> None:
    # Half the window, every part known except one: not "reachable".
    assert deadline_state(100, LIMIT / 2, 200, complete=False) is Deadline.UNKNOWN


# --- the battery model -------------------------------------------------------
def _model(calibrated: bool, airframe: str | None = "D3") -> EnergyModelConfig:
    if not calibrated:
        return EnergyModelConfig()
    return EnergyModelConfig(calibration=CalibrationRecord(
        calibrated=True, calibrated_on=date(2026, 12, 1), calibrated_by="unit test",
        method="SYNTHETIC — UNIT TEST ONLY", sample_count=1, airframe=airframe))


@pytest.mark.parametrize(("role", "telemetry", "model", "expected"), [
    (DroneRole.DELIVERY, TelemetryStatus.STALE, _model(False), BatteryModel.STALE_TELEMETRY),
    (DroneRole.DELIVERY, TelemetryStatus.NO_DATA, _model(False), BatteryModel.STALE_TELEMETRY),
    (DroneRole.DELIVERY, TelemetryStatus.FRESH, None, BatteryModel.UNSUPPORTED_CONFIGURATION),
    (DroneRole.SCOUT, TelemetryStatus.FRESH, _model(False), BatteryModel.UNSUPPORTED_CONFIGURATION),
    (DroneRole.DELIVERY, TelemetryStatus.FRESH, _model(False), BatteryModel.UNCALIBRATED),
])
def test_battery_model_state(role, telemetry, model, expected) -> None:
    assert battery_model_state(role, "D3", telemetry, model)[0] is expected


def test_a_calibration_from_another_airframe_is_not_assumed_to_fit() -> None:
    model = _model(True, airframe="D9")
    state, why = battery_model_state(DroneRole.DELIVERY, "D3", TelemetryStatus.FRESH, model)
    assert state is BatteryModel.UNSUPPORTED_CONFIGURATION and "D9" in why
    same, _ = battery_model_state(DroneRole.DELIVERY, "D3", TelemetryStatus.FRESH,
                                  _model(True, airframe="D3"))
    assert same is BatteryModel.CALIBRATED


# --- an aircraft's card --------------------------------------------------------
def _value(v: Any) -> TimedValue[Any]:
    t: TimedValue[Any] = TimedValue()
    t.set(v)
    t.monotonic_at = time.monotonic()
    return t


class _Fleet:
    def __init__(self, role: DroneRole, capacity: int | None, percent: float = 87.0) -> None:
        self.policy = FreshnessPolicy(TelemetryFreshnessConfig())
        self.uid = uuid.uuid4()
        self._state = SimpleNamespace(role=role, battery=_value(SimpleNamespace(
            remaining_percent=percent)), command_scope="SITL", position=_value(None))
        self._capacity = capacity

    def state(self, _d: str) -> Any:
        return self._state

    def drone_uuid(self, _d: str) -> uuid.UUID:
        return self.uid

    def drone_config(self, _d: str) -> Any:
        return SimpleNamespace(payload_capacity_g=self._capacity)


def _card(fleet: _Fleet, kits: KitEvidence | None, model=None) -> dict[str, Any]:
    ret = Item("return", "Return", Basis.UNKNOWN, None, "RTL speed not read")
    return _aircraft("D3", fleet, model or _model(False), {"search": 0, "delivery": 1,
                     "relook": 0}, Work(), ret, kits, SimpleNamespace())


def test_endurance_is_unknown_even_with_a_battery_percentage() -> None:
    card = _card(_Fleet(DroneRole.DELIVERY, 1000, percent=95.0), None)
    assert card["battery_percent"] == 95.0
    assert card["endurance"] == "ENDURANCE UNKNOWN"
    assert card["battery_model"] == "UNCALIBRATED"
    assert card["return_feasibility"] == "UNKNOWN"
    assert card["sitl"] is True


def test_payload_capacity_states() -> None:
    fleet = _Fleet(DroneRole.DELIVERY, None)
    kits = KitEvidence(mass_g=400, loaded=(fleet.uid,))
    assert _card(fleet, kits)["payload"]["status"] == "CAPACITY UNVERIFIED"
    fleet = _Fleet(DroneRole.DELIVERY, 300)
    kits = KitEvidence(mass_g=400, loaded=(fleet.uid,))
    assert _card(fleet, kits)["payload"]["status"] == "OVER CAPACITY"
    fleet = _Fleet(DroneRole.DELIVERY, 1000)
    kits = KitEvidence(mass_g=400, loaded=(fleet.uid,))
    card = _card(fleet, kits)
    assert card["payload"]["status"] == "CONFIGURED (not flight-validated)"
    assert card["payload"]["multi_kit"] == "BLOCKED BY FLIGHT-TEAM DECISION"
    assert card["payload"]["kit_loaded"] and card["payload"]["kit_available"]


def test_a_scout_has_no_payload_and_no_energy_model() -> None:
    card = _card(_Fleet(DroneRole.SCOUT, None), None)
    assert card["payload"]["status"] == "NOT A DELIVERY AIRCRAFT"
    assert card["battery_model"] == "UNSUPPORTED_CONFIGURATION"


def test_unknown_work_gives_no_task_time() -> None:
    w = Work(seconds=120.0, unknown=["confirmation time"], parts=["search 2:00"])
    ret = Item("return", "Return", Basis.UNKNOWN, None, "")
    card = _aircraft("D3", _Fleet(DroneRole.DELIVERY, 1000), None, {}, w, ret, None,
                     SimpleNamespace())
    assert card["task_s"] is None and card["task_basis"] == "UNKNOWN"


# --- kits ---------------------------------------------------------------------
def test_kits_one_per_sortie_and_a_shortfall_is_counted() -> None:
    fleet = _Fleet(DroneRole.DELIVERY, 1000)
    spent = KitEvidence(mass_g=400, loaded=(fleet.uid,), spent=frozenset({fleet.uid}))
    out = _kits(spent, fleet, ["D3"], waiting=[object(), object()])
    assert out["loaded"] == ["D3"] and out["available"] == [] and out["spent"] == ["D3"]
    assert out["shortfall"] == 2 and out["per_sortie"] == 1
    assert out["multi_drop"].startswith("NOT SUPPORTED")
    assert out["reload_after_start"].startswith("NOT ALLOWED")


# --- the return speed is only what the autopilot reported ---------------------
@pytest.mark.parametrize(("items", "expected"), [
    ([], None),
    ([{"param": "RTL_SPEED", "value": 500}], 5.0),
    ([{"param": "RTL_SPEED", "value": 0}, {"param": "WPNAV_SPEED", "value": 1000}], 10.0),
    ([{"param": "RTL_SPEED", "value": 0}], None),
])
def test_return_speed_is_read_never_assumed(items, expected) -> None:
    state = SimpleNamespace(autopilot_config={"items": items})
    assert _return_speed(state) == expected

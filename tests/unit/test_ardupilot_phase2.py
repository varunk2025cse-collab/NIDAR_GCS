"""ArduPilot migration, phase 2: read-only safety-parameter inspection.

SOFTWARE TESTS. Parameter values are test inputs (the D1 set mirrors what
D1 returned on 2026-11-25); no aircraft is contacted.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from pymavlink import mavutil

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone.ardupilot_config import (
    Context,
    ReturnSettings,
    evaluate,
    fallback_names,
    first_names,
    parameter_names,
    return_settings,
)
from app.drone.pymavlink_adapter import PymavlinkArduPilotAdapter
from app.drone.types import VehicleIdentity

M = mavutil.mavlink
CTX = Context(fleet_system_id=1, gcs_system_id=245)

#: As read from D1 (ArduCopter 4.6.3) on 2026-11-25.
D1 = {
    "SYSID_THISMAV": 1.0, "SYSID_MYGCS": 255.0, "SYSID_ENFORCE": 0.0,
    "BATT_MONITOR": 0.0, "BATT_CAPACITY": 3300.0, "BATT_LOW_VOLT": 10.5, "BATT_CRT_VOLT": 0.0,
    "BATT_LOW_MAH": 0.0, "BATT_CRT_MAH": 0.0, "BATT_FS_LOW_ACT": 0.0, "BATT_FS_CRT_ACT": 0.0,
    "FS_GCS_ENABLE": 1.0, "FS_GCS_TIMEOUT": 5.0, "FS_OPTIONS": 16.0, "FS_THR_ENABLE": 1.0,
    "FENCE_ENABLE": 0.0, "FENCE_TYPE": 7.0, "FENCE_ACTION": 1.0, "FENCE_ALT_MAX": 10.0,
    "FENCE_RADIUS": 300.0, "RTL_ALT": 0.0, "RTL_ALT_FINAL": 0.0, "RTL_CLIMB_MIN": 0.0,
    "FS_EKF_ACTION": 1.0, "ARMING_CHECK": 1.0,
}


def _by_param(result: dict[str, Any]) -> dict[str, str]:
    return {r["param"]: r["status"] for r in result["items"]}


def test_d1_configuration_is_judged_honestly() -> None:
    result = evaluate(D1, CTX)
    s = _by_param(result)
    assert s["SYSID_THISMAV"] == "MATCHES"
    assert s["SYSID_MYGCS"] == "MISMATCH"          # 255 vs RescueSwarm 245
    assert s["FS_GCS_ENABLE"] == "MISMATCH"        # watches 255; we send no heartbeat
    assert s["BATT_MONITOR"] == "DISABLED"
    assert s["BATT_FS_LOW_ACT"] == "DISABLED" and s["BATT_FS_CRT_ACT"] == "DISABLED"
    assert s["BATT_LOW_VOLT"] == "MISMATCH"        # set, but no monitor to measure it
    assert s["BATT_CRT_VOLT"] == "DISABLED"
    assert s["FENCE_ENABLE"] == "DISABLED"
    assert s["FENCE_TYPE"] == "NOT_VALIDATED"      # polygon bit present
    assert s["RTL_ALT"] == "MISMATCH"              # 0 = return at current altitude
    assert s["ARMING_CHECK"] == "NOT_VALIDATED"
    assert s["FS_THR_ENABLE"] == "NOT_VALIDATED"
    assert s["SYSID_ENFORCE"] == "INFO"
    # Not in the set read above -> reported missing, never assumed.
    assert s["COMPASS_USE"] == "MISSING" and s["FS_EKF_THRESH"] == "MISSING"
    for p in ("SYSID_MYGCS", "BATT_MONITOR", "FENCE_ENABLE", "RTL_ALT", "COMPASS_USE"):
        assert p in result["blocking"], p
    assert "FENCE_RADIUS" not in result["blocking"]  # informational


def test_nothing_is_ever_reported_healthy() -> None:
    good = {**D1, "SYSID_MYGCS": 245.0, "BATT_MONITOR": 4.0, "BATT_CRT_VOLT": 10.0,
            "BATT_FS_LOW_ACT": 2.0, "BATT_FS_CRT_ACT": 1.0, "FENCE_ENABLE": 1.0,
            "RTL_ALT": 3000.0, "FS_EKF_THRESH": 0.8, "AHRS_EKF_TYPE": 3.0, "GPS1_TYPE": 1.0,
            "COMPASS_USE": 1.0, "COMPASS_ENABLE": 1.0, "COMPASS_DEV_ID": 97539.0,
            "COMPASS_OFS_X": 12.0, "COMPASS_OFS_Y": -40.0, "COMPASS_OFS_Z": 5.0,
            "FS_THR_VALUE": 975.0, "RTL_SPEED": 0.0,
            "SRTL_POINTS": 300.0, "SRTL_ACCURACY": 2.0, "GRIP_ENABLE": 1.0}
    result = evaluate(good, CTX)
    statuses = {r["status"] for r in result["items"]}
    assert result["blocking"] == []
    assert statuses <= {"NOT_VALIDATED", "MATCHES", "INFO"}
    assert "OK" not in statuses and "HEALTHY" not in statuses


@pytest.mark.parametrize(
    ("param", "value", "status"),
    [("BATT_FS_LOW_ACT", 5.0, "MISMATCH"),         # terminate
     ("FENCE_TYPE", 3.0, "MISMATCH"),              # no polygon
     ("FENCE_ACTION", 0.0, "DISABLED"),
     ("ARMING_CHECK", 0.0, "DISABLED"),
     ("ARMING_CHECK", 64.0, "MISMATCH"),
     ("FS_GCS_ENABLE", 0.0, "DISABLED"),
     ("SYSID_THISMAV", 2.0, "MISMATCH")],
)
def test_individual_rules(param: str, value: float, status: str) -> None:
    assert _by_param(evaluate({**D1, param: value}, CTX))[param] == status


def test_uncalibrated_compass_is_a_mismatch() -> None:
    values = {**D1, "COMPASS_USE": 1.0, "COMPASS_OFS_X": 0.0, "COMPASS_OFS_Y": 0.0,
              "COMPASS_OFS_Z": 0.0}
    assert _by_param(evaluate(values, CTX))["COMPASS_USE"] == "MISMATCH"


def test_renamed_parameter_falls_back() -> None:
    values = {**D1, "GPS_TYPE": 1.0}
    assert _by_param(evaluate(values, CTX))["GPS_TYPE"] == "NOT_VALIDATED"
    assert "GPS1_TYPE" in parameter_names() and "GPS_TYPE" in parameter_names()


# ---------------------------------------------------------------------------
# the link reads, never writes
# ---------------------------------------------------------------------------
class _Recorder:
    def __init__(self) -> None:
        self.reads: list[bytes] = []
        self.commands: list[tuple[Any, ...]] = []

        class Mav:
            def param_request_read_send(_s, sysid, compid, name, index):  # noqa: ANN001, N805
                self.reads.append(name)

            def command_long_send(_s, *args):  # noqa: ANN001, N805
                self.commands.append(args)

        self.mav = Mav()


def _adapter() -> tuple[PymavlinkArduPilotAdapter, _Recorder]:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                      connection_endpoint="serial://COM12:115200")
    a = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    rec = _Recorder()
    a._conn = rec
    return a, rec


def _param_value(name: str, value: float) -> Any:
    m = M.MAVLink_param_value_message(name.encode(), value, M.MAV_PARAM_TYPE_REAL32, 1, 0)
    m._header = M.MAVLink_header(m.id, srcSystem=1, srcComponent=1)
    return m


async def test_read_parameters_sends_only_read_requests_and_reports_missing() -> None:
    a, rec = _adapter()

    async def autopilot() -> None:
        while True:
            await asyncio.sleep(0.01)
            for name in list(a._param_waiters):
                if name == "RTL_ALT":
                    a.handle_message(_param_value("RTL_ALT", 0.0))
                # "NOT_IN_THIS_FIRMWARE" is never answered, like ArduPilot

    task = asyncio.create_task(autopilot())
    try:
        values = await a.read_parameters(["RTL_ALT", "NOT_IN_THIS_FIRMWARE"], timeout_s=0.1)
    finally:
        task.cancel()
    assert values == {"RTL_ALT": 0.0, "NOT_IN_THIS_FIRMWARE": None}
    assert rec.commands == []                      # nothing but reads
    assert set(rec.reads) == {b"RTL_ALT", b"NOT_IN_THIS_FIRMWARE"}
    assert a._params_seen == []                    # our answers are not "unrequested"


def test_adapter_has_no_parameter_write_path() -> None:
    import inspect

    import app.drone.pymavlink_adapter as module

    source = inspect.getsource(module)
    # The only ways pymavlink can emit a PARAM_SET message:
    assert "param_set_send" not in source
    assert "MAVLink_param_set_message" not in source


# ---------------------------------------------------------------------------
# preflight gate
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("config", "expected"),
    [(None, "FAIL"), ("D1", "FAIL"), ("GOOD", "WARN")],
)
def test_preflight_uses_the_inspection(live_fleet, geofence_service, settings, config,
                                       expected) -> None:
    from app.models.mission import Mission
    from app.services.preflight import PreflightReport, PreflightService

    state = live_fleet.state("D1")
    state.identity = VehicleIdentity(system_id=1, component_id=1,
                                     autopilot="MAV_AUTOPILOT_ARDUPILOTMEGA")
    state.autopilot_config = (
        None if config is None
        else evaluate(D1, CTX) if config == "D1"
        else {"blocking": [], "counts": {"NOT_VALIDATED": 10}}
    )
    service = PreflightService(live_fleet, geofence_service, settings)
    report = PreflightReport(mission_id=uuid.uuid4())
    service._check_drone(Mission(id=uuid.uuid4(), name="t"), "D1", report)
    check = next(c for c in report.checks if c.check == "AUTOPILOT_SAFETY_CONFIG")
    assert str(check.status) == expected


def test_compass_in_use_but_not_detected_is_a_mismatch() -> None:
    """D1 on 2026-11-25: COMPASS_USE 1, COMPASS_DEV_ID 0, offsets from an earlier calibration."""
    values = {**D1, "COMPASS_USE": 1.0, "COMPASS_DEV_ID": 0.0, "COMPASS_OFS_X": 464.1,
              "COMPASS_OFS_Y": 888.3, "COMPASS_OFS_Z": 150.0, "FS_EKF_THRESH": 0.800000011920929}
    result = evaluate(values, CTX)
    assert _by_param(result)["COMPASS_USE"] == "MISMATCH"
    assert "COMPASS_USE" in result["blocking"]
    assert next(r for r in result["items"] if r["param"] == "FS_EKF_THRESH")["value"] == 0.8


# ---------------------------------------------------------------------------
# console buttons follow the backend's static command gates
# ---------------------------------------------------------------------------
def test_card_command_blocks_match_the_backend_gates(live_fleet, policy) -> None:
    from app.drone.command_policy import NOT_VALIDATED_ON_ARDUPILOT

    state = live_fleet.state("D1")
    state.identity = VehicleIdentity(system_id=1, component_id=1,
                                     autopilot="MAV_AUTOPILOT_ARDUPILOTMEGA")
    # Telemetry-only link (D1 today): every command blocked, link reason first.
    state.link_supported_commands = []
    blocks = state.card(policy)["command_blocks"]
    assert set(blocks) >= {"ARM", "DISARM", "HOLD", "RTL", "LAND", "TAKEOFF", "GOTO"}
    assert all("telemetry-only" in reason for reason in blocks.values())
    # A link that carries everything: only the ArduPilot validation gate remains.
    state.link_supported_commands = None
    blocks = state.card(policy)["command_blocks"]
    assert set(blocks) == {str(c) for c in NOT_VALIDATED_ON_ARDUPILOT}
    assert "HOLD" not in blocks and "RTL" not in blocks and "DISARM" not in blocks


async def test_link_support_is_recorded_from_the_adapter(monkeypatch, bus, adapters,
                                                         policy) -> None:
    from app.drone.identity import ProbeResult
    from tests.unit.test_hardware_setup import _connection

    async def ardupilot(*a: Any, **k: Any) -> ProbeResult:
        return ProbeResult(VehicleIdentity(system_id=1, component_id=1,
                                           autopilot="MAV_AUTOPILOT_ARDUPILOTMEGA"), 2)

    monkeypatch.setattr("app.drone.connection.probe_identity", ardupilot)
    conn = _connection(bus, adapters)
    from tests.fakes import FakeDroneAdapter

    # Like the pymavlink link: carries no commands.
    monkeypatch.setattr(FakeDroneAdapter, "supported_commands", frozenset(), raising=False)
    try:
        assert await conn._establish() is True
        assert conn.state.link_supported_commands == []
        assert "HOLD" in conn.state.card(policy)["command_blocks"]
    finally:
        await conn.stop()


def test_zero_position_before_first_gps_status_is_dropped() -> None:
    """Bench, D1 without GPS: the first GLOBAL_POSITION_INT arrived before any
    GPS_RAW_INT, so the fix was still unknown and a (0, 0) position plus a
    0 m/s velocity got through. Unknown fix + (0, 0) is not data."""
    from types import SimpleNamespace

    a, _ = _adapter()
    assert a._gps_fix is None
    zero = SimpleNamespace(lat=0, lon=0, relative_alt=0, alt=0, vx=0, vy=0, vz=0, hdg=33000)
    a._on_GLOBAL_POSITION_INT(zero)
    assert a._topics["position"].last is None
    assert a._topics["velocity"].last is None
    assert a._topics["heading"].last == 330.0, "heading needs no fix and still flows"

    a._gps_fix = 3  # a real 3D fix: a genuine position is published
    real = SimpleNamespace(lat=174447000, lon=783497000, relative_alt=1500, alt=541000,
                           vx=10, vy=0, vz=0, hdg=9000)
    a._on_GLOBAL_POSITION_INT(real)
    assert a._topics["position"].last is not None
    assert a._topics["velocity"].last is not None


# ArduCopter 4.7 renamed and rescaled several of the parameters inspected.
def _as_4_7(values: dict[str, float], **changes: float) -> dict[str, float]:
    old = {"SYSID_THISMAV": ("MAV_SYSID", 1.0), "SYSID_MYGCS": ("MAV_GCS_SYSID", 1.0),
           "RTL_ALT": ("RTL_ALT_M", 0.01), "RTL_ALT_FINAL": ("RTL_ALT_FINAL_M", 0.01),
           "RTL_CLIMB_MIN": ("RTL_CLIMB_MIN_M", 0.01)}
    out = {old[k][0]: v * old[k][1] for k, v in values.items() if k in old}
    out |= {k: v for k, v in values.items() if k not in old and k != "ARMING_CHECK"}
    return {**out, "MAV_GCS_SYSID_HI": 0.0, "ARMING_SKIPCHK": 0.0, **changes}


@pytest.mark.parametrize(("changes", "status"), [
    ({"MAV_GCS_SYSID": 245.0}, "NOT_VALIDATED"),
    ({"MAV_GCS_SYSID": 255.0}, "MISMATCH"),                            # another GCS
    ({"MAV_GCS_SYSID": 245.0, "MAV_GCS_SYSID_HI": 255.0}, "MISMATCH"),  # or another one too
])
def test_4_7_the_gcs_the_failsafe_watches_is_checked(changes, status) -> None:
    s = _by_param(evaluate(_as_4_7(D1, **changes), CTX))
    assert s["FS_GCS_ENABLE"] == status
    assert s["MAV_GCS_SYSID"] == ("MATCHES" if status == "NOT_VALIDATED" else "MISMATCH")


@pytest.mark.parametrize("unread", ["MAV_GCS_SYSID", "MAV_GCS_SYSID_HI"])
def test_a_failsafe_watching_an_unread_gcs_id_is_not_relied_on(unread) -> None:
    values = _as_4_7(D1, MAV_GCS_SYSID=245.0)
    del values[unread]
    result = evaluate(values, CTX)
    assert _by_param(result)["FS_GCS_ENABLE"] == "MISSING"
    assert "FS_GCS_ENABLE" in result["blocking"]
    old = {k: v for k, v in D1.items() if k != "SYSID_MYGCS"}
    assert _by_param(evaluate(old, CTX))["FS_GCS_ENABLE"] == "MISSING", "in 4.6 too"


def test_4_7_return_settings_are_in_metres() -> None:
    old = evaluate({**D1, "RTL_ALT": 3000.0, "RTL_CLIMB_MIN": 500.0}, CTX)
    new = evaluate(_as_4_7({**D1, "RTL_ALT": 3000.0, "RTL_CLIMB_MIN": 500.0}), CTX)
    assert return_settings(old) == return_settings(new) == ReturnSettings(30.0, 5.0)
    rows = {r["param"]: r for r in new["items"]}
    assert rows["RTL_ALT_M"]["value"] == 30.0 and "30 m" in rows["RTL_ALT_M"]["meaning"]
    for name in ("RTL_ALT", "RTL_CLIMB_MIN"):
        assert return_settings(evaluate({k: v for k, v in D1.items() if k != name}, CTX)) is None
    assert return_settings(None) is None


@pytest.mark.parametrize(("value", "status"), [(0.0, "NOT_VALIDATED"), (-1.0, "DISABLED"),
                                               (1.0, "MISMATCH")])
def test_4_7_arming_lists_the_checks_to_skip(value, status) -> None:
    assert _by_param(evaluate(_as_4_7(D1, ARMING_SKIPCHK=value), CTX))["ARMING_SKIPCHK"] == status


def test_other_names_are_asked_for_only_when_the_first_is_not_returned() -> None:
    assert "RTL_ALT" in first_names() and "RTL_ALT_M" not in first_names()
    assert fallback_names({n: 0.0 for n in first_names()}) == []
    missing = {n: (None if n == "SYSID_MYGCS" else 0.0) for n in first_names()}
    assert fallback_names(missing) == ["MAV_GCS_SYSID", "MAV_GCS_SYSID_HI"]

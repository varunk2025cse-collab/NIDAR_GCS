"""ArduPilot command link (pymavlink adapter) against a MAVLink protocol simulator.

Evidence class: PROTOCOL SIMULATOR (tests/mavlink_sim.py). Real pymavlink
encoding over real loopback TCP sockets, ArduCopter custom modes, COMMAND_ACK
and the mission protocol -- but not ArduPilot's code. These tests are not SITL
and not hardware validation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mav

import app.drone.manager as manager_module
import app.drone.pymavlink_adapter as adapter_module
import app.drone.sitl_guard as sitl_guard
from app.core.config import ConnectionConfig, DroneConfig, FleetConfig, Settings
from app.core.enums import CommandType
from app.drone.command_policy import (
    NOT_VALIDATED_ON_ARDUPILOT,
    SITL_SCOPE,
    autopilot_block_reason,
    command_blocks,
)
from app.drone.pymavlink_adapter import (
    PymavlinkArduPilotAdapter,
    WireItem,
    compare_items,
    describe_endpoint,
)
from app.drone.types import GeofencePolygonSpec, MissionItemSpec, MissionProgress
from tests.mavlink_sim import MODES, SimulatedArduCopter

HOME = (-35.363261, 149.165230, 584.0)


@pytest.fixture
def sims() -> Iterator[Callable[..., SimulatedArduCopter]]:
    started: list[SimulatedArduCopter] = []

    def make(system_id: int = 1, **kw: object) -> SimulatedArduCopter:
        sim = SimulatedArduCopter(system_id, **kw).start()  # type: ignore[arg-type]
        started.append(sim)
        return sim

    yield make
    for sim in started:
        assert "PARAM_SET" not in sim.received, "the GCS must never write a parameter"
        sim.stop()


@pytest.fixture(autouse=True)
def _fast_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "ACK_TIMEOUT_S", 0.3)
    monkeypatch.setattr(adapter_module, "MISSION_STEP_TIMEOUT_S", 0.4)
    monkeypatch.setattr(adapter_module, "IN_PROGRESS_TIMEOUT_S", 1.0)
    # These tests exercise MAVLink behavior against the protocol simulator.
    # OS process/socket attestation and exact fleet profile are separate.
    monkeypatch.setattr(sitl_guard, "validate_sitl_process", lambda *_: None)
    monkeypatch.setattr(sitl_guard, "validate_sitl_socket_owner", lambda *_: None)
    monkeypatch.setattr(manager_module, "validate_sitl_fleet", lambda *_: None)


def _config(sim: SimulatedArduCopter, drone_id: str = "D1", system_id: int | None = None,
            commands: str = "sitl") -> DroneConfig:
    return DroneConfig(drone_id=drone_id, system_id=system_id or sim.system_id,
                       connection_endpoint=sim.endpoint, commands=commands)  # type: ignore[arg-type]


async def _connected(sim: SimulatedArduCopter, **kw: object) -> PymavlinkArduPilotAdapter:
    adapter = PymavlinkArduPilotAdapter(_config(sim, **kw),  # type: ignore[arg-type]
                                        ConnectionConfig(heartbeat_degraded_s=0.5))
    await adapter.connect(3.0)
    await asyncio.sleep(0.2)
    return adapter


def _plan(n: int = 4, alt: float = 30.0, speed: float | None = 8.0) -> list[MissionItemSpec]:
    lat, lon, _ = HOME
    return [MissionItemSpec(lat + 0.0004 * i, lon + 0.0002, alt, speed_mps=speed,
                            acceptance_radius_m=2.0) for i in range(1, n + 1)]


async def _wait(predicate: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def _airborne(a: PymavlinkArduPilotAdapter, sim: SimulatedArduCopter) -> None:
    assert (await a.arm()).success
    assert (await a.takeoff(30)).success
    assert await _wait(lambda: sim.rel_alt >= 29.9)


# ---------------------------------------------------------------------------
# Real-hardware gate: commands exist only for a loopback simulator
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("endpoint", [
    "serial://COM12:115200", "serial:///dev/ttyACM0:57600", "udpin://0.0.0.0:14550",
    "udpin://192.168.1.20:14550", "tcpout://10.0.0.5:5760",
])
def test_commands_cannot_be_enabled_for_a_real_link(endpoint: str) -> None:
    with pytest.raises(ValueError, match="loopback simulator"):
        DroneConfig(drone_id="D1", system_id=1, connection_endpoint=endpoint, commands="sitl")


def test_default_is_telemetry_only() -> None:
    cfg = DroneConfig(drone_id="D1", system_id=1, connection_endpoint="serial://COM12:115200")
    adapter = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    assert cfg.commands == "disabled"
    assert adapter.supported_commands == frozenset()
    assert adapter.command_scope is None


def test_env_override_cannot_point_a_simulator_entry_at_a_real_port(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = tmp_path / "fleet.yaml"
    fleet.write_text(
        "drones:\n  - drone_id: T9\n    system_id: 1\n    commands: sitl\n"
        "    connection_endpoint: tcpout://127.0.0.1:5760\n", encoding="utf-8")
    monkeypatch.setenv("DRONE_T9_CONNECTION", "serial://COM12:115200")
    settings = Settings(fleet_config_file=str(fleet), secret_key="x" * 40)
    with pytest.raises(ValueError, match="loopback simulator"):
        settings.load_fleet()


def test_field_environment_refuses_simulator_entries(tmp_path) -> None:
    fleet = tmp_path / "fleet.yaml"
    fleet.write_text(
        "drones:\n  - drone_id: T9\n    system_id: 1\n    commands: sitl\n"
        "    connection_endpoint: tcpout://127.0.0.1:5760\n", encoding="utf-8")
    settings = Settings.model_construct(fleet_config_file=str(fleet), environment="field",
                                        model_config=Settings.model_config)
    with pytest.raises(ValueError, match="simulator only"):
        Settings.load_fleet(settings)


def test_endpoint_parsing() -> None:
    assert describe_endpoint("tcpout://127.0.0.1:5760") == ("tcp", "tcp:127.0.0.1:5760", None)
    assert describe_endpoint("udpin://127.0.0.1:14550") == ("udp", "udpin:127.0.0.1:14550", None)
    assert describe_endpoint("serial://COM12:115200")[0] == "serial"
    with pytest.raises(ValueError):
        describe_endpoint("http://example")


# ---------------------------------------------------------------------------
# Command policy
# ---------------------------------------------------------------------------
def test_not_validated_gate_stays_for_real_ardupilot_and_lifts_only_for_sitl() -> None:
    for command in NOT_VALIDATED_ON_ARDUPILOT:
        assert autopilot_block_reason(command, "MAV_AUTOPILOT_ARDUPILOTMEGA") is not None
        assert autopilot_block_reason(command, "MAV_AUTOPILOT_ARDUPILOTMEGA", SITL_SCOPE) is None
    sitl = command_blocks("D1", adapter_module.SITL_SUPPORTED_COMMANDS,
                          "MAV_AUTOPILOT_ARDUPILOTMEGA", SITL_SCOPE)
    assert set(sitl) == {"RELEASE_PAYLOAD"}
    assert "not implemented" in sitl["RELEASE_PAYLOAD"]
    real = command_blocks("D1", [], "MAV_AUTOPILOT_ARDUPILOTMEGA", None)
    assert set(real) == {str(c) for c in CommandType}


# ---------------------------------------------------------------------------
# Telemetry-only link sends nothing but requests
# ---------------------------------------------------------------------------
async def test_telemetry_only_link_never_transmits_commands(sims) -> None:
    sim = sims(1)
    a = await _connected(sim, commands="disabled")
    try:
        for call in (a.arm(), a.disarm(), a.takeoff(10), a.land(), a.return_to_launch(),
                     a.hold(), a.goto_location(1, 2, 3, 0), a.upload_mission(_plan()),
                     a.start_mission(), a.pause_mission(), a.clear_mission(),
                     a.upload_geofence([]), a.clear_geofence()):
            result = await call
            assert not result.acknowledged and result.result_code.startswith("NOT_SUPPORTED")
        await asyncio.sleep(1.2)
        sent = {c for c, _ in sim.commands}
        assert sent <= {mav.MAV_CMD_SET_MESSAGE_INTERVAL, mav.MAV_CMD_REQUEST_MESSAGE}
        assert not sim.heartbeats_from_gcs, "no GCS heartbeat on a telemetry-only link"
        assert not any(k.startswith("MISSION_") for k in sim.received)
    finally:
        await a.disconnect()


# ---------------------------------------------------------------------------
# Heartbeat, identity, telemetry
# ---------------------------------------------------------------------------
async def test_sitl_link_identity_heartbeat_and_telemetry(sims) -> None:
    sim = sims(2)
    a = await _connected(sim, drone_id="D2")
    try:
        ident = await a.get_identity()
        assert ident is not None and ident.system_id == 2
        assert ident.autopilot == "MAV_AUTOPILOT_ARDUPILOTMEGA"
        assert ident.firmware_version == "4.6.3"
        assert await _wait(lambda: (245, 190) in sim.heartbeats_from_gcs, 2.5)
        assert a._topics["flight_mode"].last == "STABILIZE"
        assert a._topics["gps"].last.fix_type_name == "FIX_3D"
        assert a._topics["in_air"].last is False
        assert a._topics["health"].last.armable is True
    finally:
        await a.disconnect()


async def test_sitl_safety_gate_parameter_is_first_outbound_mavlink_message(sims) -> None:
    sim = sims()
    a = await _connected(sim)
    try:
        assert sim.received
        assert sim.received[0] == "PARAM_REQUEST_READ"
        assert sim.parameter_requests[0] == "SIM_SPEEDUP"
    finally:
        await a.disconnect()


async def test_wrong_system_id_is_never_adopted(sims) -> None:
    sim = sims(1)
    adapter = PymavlinkArduPilotAdapter(_config(sim, drone_id="D2", system_id=2),
                                        ConnectionConfig())
    with pytest.raises(TimeoutError, match="no heartbeat from system 2"):
        await adapter.connect(1.0)


# ---------------------------------------------------------------------------
# Modes and acknowledgements
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("method", "mode"), [
    ("hold", "LOITER"), ("pause_mission", "LOITER"), ("return_to_launch", "RTL"),
    ("land", "LAND"),
])
async def test_mode_commands_use_arducopter_custom_modes(sims, method: str, mode: str) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        result = await getattr(a, method)()
        assert result.success and result.acknowledged
        cmd, params = [c for c in sim.commands if c[0] == mav.MAV_CMD_DO_SET_MODE][-1]
        assert params[0] == 1 and int(params[1]) == MODES[mode]
        assert await _wait(lambda: a._topics["flight_mode"].last == mode)
    finally:
        await a.disconnect()


async def test_rejected_arm_reports_the_prearm_reason(sims) -> None:
    sim = sims(1)
    sim.faults.prearm_failure = "Compass not healthy"
    a = await _connected(sim)
    try:
        result = await a.arm()
        assert result.acknowledged and not result.success
        assert result.result_code == "FAILED"
        assert "PreArm: Compass not healthy" in (result.detail or "")
        assert sim.armed is False
        # never forced: param2 is not the 21196 override
        assert all(p[1] != 21196 for c, p in sim.commands
                   if c == mav.MAV_CMD_COMPONENT_ARM_DISARM)
    finally:
        await a.disconnect()


async def test_unanswered_command_is_retried_then_reported_unacknowledged(sims) -> None:
    sim = sims(1)
    sim.faults.ignore_commands.add(mav.MAV_CMD_DO_SET_MODE)
    a = await _connected(sim)
    try:
        result = await a.return_to_launch()
        assert not result.acknowledged and not result.success
        assert result.result_code == "NO_ACKNOWLEDGEMENT"
        attempts = [c for c, _ in sim.commands if c == mav.MAV_CMD_DO_SET_MODE]
        assert len(attempts) == adapter_module.ACK_RETRIES + 1
    finally:
        await a.disconnect()


async def test_in_progress_waits_for_the_final_result(sims) -> None:
    sim = sims(1)
    sim.faults.in_progress_commands.add(mav.MAV_CMD_DO_SET_MODE)
    a = await _connected(sim)
    try:
        result = await a.hold()
        assert result.success and result.raw["mav_result"] == "ACCEPTED"
    finally:
        await a.disconnect()


async def test_link_loss_during_a_command_is_link_lost_not_success(sims) -> None:
    sim = sims(1)
    sim.faults.ignore_commands.add(mav.MAV_CMD_DO_SET_MODE)
    a = await _connected(sim)
    try:
        pending = asyncio.create_task(a.return_to_launch())
        await asyncio.sleep(0.1)
        a._link_down()
        result = await pending
        assert result.result_code == "LINK_LOST" and not result.success
    finally:
        await a.disconnect()


async def test_disarm_in_flight_is_refused_by_the_autopilot(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        await _airborne(a, sim)
        result = await a.disarm()
        assert result.result_code == "DENIED" and sim.armed
    finally:
        await a.disconnect()


# ---------------------------------------------------------------------------
# Takeoff and fly-to-point
# ---------------------------------------------------------------------------
async def test_takeoff_needs_an_explicit_altitude(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        assert (await a.takeoff(None)).result_code == "ALTITUDE_REQUIRED"
        assert not [c for c, _ in sim.commands if c == mav.MAV_CMD_NAV_TAKEOFF]
    finally:
        await a.disconnect()


async def test_takeoff_disarmed_is_reported_failed(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        result = await a.takeoff(20)
        assert result.result_code == "FAILED" and sim.rel_alt == 0.0
    finally:
        await a.disconnect()


async def test_takeoff_is_guided_then_nav_takeoff(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        await _airborne(a, sim)
        sent = [c for c, _ in sim.commands if c != mav.MAV_CMD_SET_MESSAGE_INTERVAL
                and c != mav.MAV_CMD_REQUEST_MESSAGE]
        assert sent == [mav.MAV_CMD_COMPONENT_ARM_DISARM, mav.MAV_CMD_DO_SET_MODE,
                        mav.MAV_CMD_NAV_TAKEOFF]
        assert await _wait(lambda: a._topics["in_air"].last is True)
    finally:
        await a.disconnect()


async def test_goto_is_do_reposition_with_amsl_altitude(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        await _airborne(a, sim)
        target = (HOME[0] + 0.001, HOME[1] + 0.001, HOME[2] + 40.0)
        result = await a.goto_location(*target, float("nan"))
        assert result.success
        cmd, p = sim.commands[-1]
        assert cmd == mav.MAV_CMD_DO_REPOSITION
        assert p[4] == round(target[0] * 1e7) and p[5] == round(target[1] * 1e7)
        assert abs(p[6] - target[2]) < 0.01
        assert await _wait(lambda: abs(sim.rel_alt - 40.0) < 0.1)
        assert a._topics["flight_mode"].last == "GUIDED"
    finally:
        await a.disconnect()


# ---------------------------------------------------------------------------
# Missions and fences
# ---------------------------------------------------------------------------
def test_mission_layout_home_speed_and_waypoints() -> None:
    cfg = DroneConfig(drone_id="D1", system_id=1, connection_endpoint="tcpout://127.0.0.1:1",
                      commands="sitl")
    a = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    plan = _plan(3)
    plan[2] = MissionItemSpec(plan[2].latitude, plan[2].longitude, 30, speed_mps=5.0)
    wire = a.build_mission(plan)
    assert [w.command for w in wire] == [16, 178, 16, 16, 178, 16]
    assert [w.seq for w in wire] == list(range(6))
    assert wire[0].frame == 0  # home, replaced by ArduPilot
    assert all(w.frame == 6 for w in wire if w.command == 16 and w.seq > 0)
    assert wire[1].param2 == 8.0 and wire[4].param2 == 5.0
    a._rtl_after_mission = True
    assert a.build_mission(plan)[-1].command == mav.MAV_CMD_NAV_RETURN_TO_LAUNCH


def test_progress_counts_gcs_waypoints_not_home_or_do_items() -> None:
    cfg = DroneConfig(drone_id="D1", system_id=1, connection_endpoint="tcpout://127.0.0.1:1",
                      commands="sitl")
    a = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    a._plan_waypoint_seqs = [2, 3, 5]  # 0 home, 1 and 4 DO_CHANGE_SPEED

    class Cur:
        def __init__(self, seq: int, state: int = 2) -> None:
            self.seq, self.total, self.mission_state = seq, 6, state

    class Reached:
        def __init__(self, seq: int) -> None:
            self.seq = seq

    seen: list[MissionProgress] = []
    for seq in (1, 2, 3, 4, 5):
        a._on_MISSION_CURRENT(Cur(seq))
        seen.append(a._topics["mission_progress"].last)
    assert [p.current for p in seen] == [0, 0, 1, 2, 2]
    assert all(p.total == 3 for p in seen)
    a._on_MISSION_ITEM_REACHED(Reached(5))
    assert a._topics["mission_progress"].last == MissionProgress(3, 3)
    a._on_MISSION_CURRENT(Cur(5))
    assert a._topics["mission_progress"].last == MissionProgress(3, 3), "complete stays complete"


def test_readback_comparison() -> None:
    sent = [WireItem(0, 0, 16), WireItem(1, 6, 16, x=10, y=20, z=30.0)]
    assert compare_items(sent, [WireItem(0, 0, 16, x=5), WireItem(1, 3, 16, x=10, y=20, z=30.0)],
                         skip_home=True) == []
    assert compare_items(sent, [sent[0], WireItem(1, 6, 16, x=10, y=21, z=30.0)], True)
    assert compare_items(sent, [sent[0], WireItem(1, 6, 16, x=10, y=20, z=31.0)], True)
    assert compare_items(sent, [sent[0], WireItem(1, 0, 16, x=10, y=20, z=30.0)], True)
    assert compare_items(sent, [sent[0]], True) == ["item count: sent 2, autopilot holds 1"]


async def test_mission_upload_is_read_back_and_verified(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        result = await a.upload_mission(_plan(4))
        assert result.success and result.result_code == "UPLOAD_MISSION_VERIFIED"
        assert result.raw["waypoints"] == 4
        assert [i.command for i in sim.missions[0]] == [16, 178, 16, 16, 16, 16]
        assert "MISSION_REQUEST_LIST" in sim.received  # read back, not assumed
    finally:
        await a.disconnect()


async def test_mission_readback_mismatch_is_rejected(sims) -> None:
    sim = sims(1)
    sim.faults.readback_altitude_offset_m = 1.0
    a = await _connected(sim)
    try:
        result = await a.upload_mission(_plan(2))
        assert not result.success and result.result_code == "VERIFY_MISMATCH"
        assert "altitude" in (result.detail or "")
    finally:
        await a.disconnect()


async def test_refused_upload_is_reported(sims) -> None:
    sim = sims(1)
    sim.faults.reject_upload = mav.MAV_MISSION_NO_SPACE
    a = await _connected(sim)
    try:
        result = await a.upload_mission(_plan(2))
        assert result.acknowledged and not result.success
        assert result.result_code == "MAV_MISSION_NO_SPACE"
    finally:
        await a.disconnect()


async def test_fence_upload_and_clear(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    lat, lon, _ = HOME
    square = [(lat - 0.01, lon - 0.01), (lat - 0.01, lon + 0.01),
              (lat + 0.01, lon + 0.01), (lat + 0.01, lon - 0.01)]
    try:
        assert (await a.upload_geofence([GeofencePolygonSpec([(1, 2), (3, 4)])])
                ).result_code == "INVALID_POLYGON"
        result = await a.upload_geofence([GeofencePolygonSpec(square)])
        assert result.success and result.result_code == "UPLOAD_GEOFENCE_VERIFIED"
        assert [int(i.command) for i in sim.missions[1]] == [5001] * 4
        assert all(i.param1 == 4 for i in sim.missions[1])
        assert sim.missions[0] == [], "the fence must not touch the mission"
        assert (await a.clear_geofence()).success and sim.missions[1] == []
    finally:
        await a.disconnect()


async def test_search_mission_start_pause_resume_complete(sims) -> None:
    sim = sims(1, speed_mps=60.0)
    a = await _connected(sim)
    try:
        assert (await a.upload_mission(_plan(6))).success
        await _airborne(a, sim)
        assert (await a.start_mission()).success
        assert await _wait(lambda: a._topics["flight_mode"].last == "AUTO")
        assert await _wait(lambda: (a._topics["mission_progress"].last or
                                    MissionProgress(0, 6)).current >= 2, 10)
        assert (await a.pause_mission()).success
        assert await _wait(lambda: a._topics["flight_mode"].last == "LOITER")
        paused_at = sim.current_seq
        await asyncio.sleep(0.3)
        assert sim.current_seq == paused_at
        before = [c for c, _ in sim.commands].count(mav.MAV_CMD_DO_SET_MISSION_CURRENT)
        assert (await a.start_mission()).success  # resume
        after = [c for c, _ in sim.commands].count(mav.MAV_CMD_DO_SET_MISSION_CURRENT)
        assert after == before == 1, "resume continues; it does not restart the plan"
        assert await _wait(lambda: a._topics["mission_progress"].last == MissionProgress(6, 6),
                           10)
        assert (await a.return_to_launch()).success
        assert await _wait(lambda: a._topics["armed"].last is False, 10)
        assert await _wait(lambda: a._topics["landed_state"].last == "ON_GROUND", 3)
    finally:
        await a.disconnect()


async def test_auto_without_a_mission_is_refused(sims) -> None:
    sim = sims(1)
    a = await _connected(sim)
    try:
        await _airborne(a, sim)
        result = await a.start_mission()
        assert result.result_code == "FAILED"
        assert "no mission" in (result.detail or "")
    finally:
        await a.disconnect()


# ---------------------------------------------------------------------------
# Three vehicles: identity, telemetry and mission isolation
# ---------------------------------------------------------------------------
async def test_three_vehicles_stay_isolated(sims) -> None:
    homes = [(-35.36, 149.16, 584.0), (-35.37, 149.17, 590.0), (-35.38, 149.18, 600.0)]
    vehicles = [sims(i + 1, home=homes[i]) for i in range(3)]
    adapters = [await _connected(s, drone_id=f"D{s.system_id}") for s in vehicles]
    try:
        for a, s, h in zip(adapters, vehicles, homes, strict=True):
            ident = await a.get_identity()
            assert ident is not None and ident.system_id == s.system_id
            assert abs(a._topics["position"].last.latitude - h[0]) < 1e-6
        # different plans to D1 and D2, none to D3
        assert (await adapters[0].upload_mission(_plan(3))).success
        assert (await adapters[1].upload_mission(_plan(5))).success
        assert len(vehicles[0].missions[0]) == 1 + 1 + 3
        assert len(vehicles[1].missions[0]) == 1 + 1 + 5
        assert vehicles[2].missions[0] == []
        # a command to D2 reaches only D2
        assert (await adapters[1].arm()).success
        assert [v.armed for v in vehicles] == [False, True, False]
        # D2's link drops: D1 and D3 stay up and keep their own telemetry
        vehicles[1].drop_link()
        assert await _wait(lambda: not adapters[1]._heartbeat_fresh(), 3)
        assert adapters[0]._heartbeat_fresh() and adapters[2]._heartbeat_fresh()
        assert (await adapters[1].hold()).result_code in ("NO_ACKNOWLEDGEMENT", "LINK_LOST")
        assert (await adapters[0].hold()).success
        assert [v.mode for v in vehicles] == [MODES["LOITER"], MODES["STABILIZE"],
                                              MODES["STABILIZE"]]
    finally:
        for a in adapters:
            await a.disconnect()


def test_fleet_config_rejects_shared_system_ids() -> None:
    with pytest.raises(ValueError):
        FleetConfig(drones=[
            DroneConfig(drone_id="D1", system_id=1, connection_endpoint="tcpout://127.0.0.1:5760",
                        commands="sitl"),
            DroneConfig(drone_id="D2", system_id=1, connection_endpoint="tcpout://127.0.0.1:5770",
                        commands="sitl"),
        ])


async def test_a_real_autopilot_on_a_loopback_route_stays_telemetry_only(sims) -> None:
    """A loopback peer without SIM_SPEEDUP fails closed after the probe."""
    sim = sims(1)
    del sim.params["SIM_SPEEDUP"]
    a = PymavlinkArduPilotAdapter(_config(sim), ConnectionConfig())
    try:
        with pytest.raises(PermissionError, match="SITL verification failed"):
            await a.connect(3.0)
        assert a.commands_enabled is False and a.simulator_verified is False
        assert "UNVERIFIED" in (a.simulator_check or "")
        assert not sim.heartbeats_from_gcs, "no GCS heartbeat to an unproven vehicle"
        assert sim.received and set(sim.received) == {"PARAM_REQUEST_READ"}
        assert set(sim.parameter_requests) == {"SIM_SPEEDUP"}
        assert not any(k.startswith("MISSION_") for k in sim.received)
    finally:
        await a.disconnect()


def test_smart_rtl_rules_never_report_healthy() -> None:
    from app.drone.ardupilot_config import Context, evaluate, parameter_names

    assert {"SRTL_POINTS", "SRTL_ACCURACY"} <= set(parameter_names())
    ctx = Context(fleet_system_id=1, gcs_system_id=245)

    def row(values: dict[str, float]) -> dict:
        return next(r for r in evaluate(values, ctx)["items"] if r["param"] == "SRTL_POINTS")

    used_but_off = row({"SRTL_POINTS": 0.0, "BATT_FS_LOW_ACT": 3.0})
    assert used_but_off["status"] == "MISMATCH" and "BATT_FS_LOW_ACT" in used_but_off["meaning"]
    assert "SRTL_POINTS" in evaluate({"SRTL_POINTS": 0.0, "FS_GCS_ENABLE": 4.0}, ctx)["blocking"]
    assert row({"SRTL_POINTS": 0.0})["status"] == "INFO"
    assert row({"SRTL_POINTS": 300.0, "FENCE_ACTION": 3.0})["status"] == "NOT_VALIDATED"
    assert row({})["status"] == "MISSING"

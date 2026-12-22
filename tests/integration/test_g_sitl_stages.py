# ruff: noqa: F811 -- pytest fixtures are imported and used as parameters.
"""Stage G: the tests of docs/STAGE_G_SITL_TEST_PLAN.md, stages G1 and G2.

Evidence class depends on the run (tests/integration/sitl_stage.py): PROTOCOL
SIMULATOR by default; ARDUPILOT SITL only in an approved run. Real in both:
the database, services, journal, command verification and pymavlink adapter.
Every row is SYNTHETIC — INTEGRATION ONLY.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from types import SimpleNamespace

import pytest

import app.drone.pymavlink_adapter as adapter_module
import app.drone.sitl_guard as sitl_guard
import tests.integration.test_d4_failure_handling as d4
from app.core.config import DeliveryFlightConfig
from app.core.enums import CommandType, DeliveryState, SurvivorState, TaskState
from app.core.exceptions import ExecutionAuthorizationError
from app.drone.manager import DroneConnectionManager
from app.realtime.event_bus import EventBus
from app.services.command_service import CommandService
from app.services.event_service import EventService
from app.services.execution_authorization import EXECUTION_COMMANDS
from app.services.fleet_manager import FleetManager
from app.services.sector_reassignment import SectorReassignmentService
from tests.integration import sitl_stage as stage
from tests.integration.test_e4_relook import _harness, _state
from tests.integration.test_e5_evidence_chain import _chain
from tests.integration.test_f1_delivery_allocation import _deliveries, _wire
from tests.integration.test_f2_delivery_flight import _record, _task
from tests.integration.test_f3_release import _codes
from tests.integration.test_f6_end_to_end import (
    FENCE,
    LAT,
    LON,
    _run,
    _seen_by_two,
    _searching,
    _until,
)
from tests.unit.test_ardupilot_fleet_sim import settings  # noqa: F401 - fixture
from tests.unit.test_sector_reassignment import Fence, MemoryStore

pytestmark = pytest.mark.integration

#: The gate as the application has it, whatever a fixture put in its place.
PRODUCTION_PROCESS_GATE = sitl_guard.validate_sitl_process
FLIGHT = {"MAV_CMD_COMPONENT_ARM_DISARM", "MAV_CMD_NAV_TAKEOFF", "MAV_CMD_MISSION_START",
          "MAV_CMD_DO_SET_MODE", "MAV_CMD_DO_GRIPPER", "MAV_CMD_DO_REPOSITION", "MISSION_COUNT"}


@pytest.fixture
def sims(monkeypatch):
    if stage.REAL_SITL:
        yield None
        return
    monkeypatch.setattr(adapter_module, "ACK_TIMEOUT_S", 0.4)
    monkeypatch.setattr(adapter_module, "MISSION_STEP_TIMEOUT_S", 0.6)
    out = stage.start_protocol_sims(monkeypatch)
    yield out
    for s in out.values():
        assert "PARAM_SET" not in s.received, "the GCS never writes a parameter"
        s.stop()


@pytest.fixture
def sent(monkeypatch, request):
    """Everything any adapter sends: (aircraft, what, simulator confirmed yet)."""
    out: list[tuple[str, str, bool]] = []
    count = adapter_module.PymavlinkArduPilotAdapter._count

    def noted(self, name):
        out.append((self._config.drone_id, name, self.simulator_verified))
        count(self, name)

    monkeypatch.setattr(adapter_module.PymavlinkArduPilotAdapter, "_count", noted)
    yield out
    if stage.REAL_SITL:
        stage.keep_evidence(request.node.name, out)


@contextlib.asynccontextmanager
async def connected(settings, sims, *, in_air=False, fleet="delivery"):
    """The fleet connected; the execution gate as in production (closed).
    ``in_air``: aircraft may be flying already (the GCS was restarted).
    ``fleet``: the approved profile the simulators were started with."""
    settings = settings.model_copy(
        update={"connection": stage.connection_config(settings.connection)})
    config, bus = stage.fleet_config(sims, fleet), EventBus()
    manager = DroneConnectionManager(config, settings.connection, settings.telemetry_rates, bus)
    await manager.start()
    fleet = FleetManager(manager, config, settings)
    try:
        # Real SITL needs up to a minute for a position after its start.
        ready = await _until(lambda: all(
            s.identity_verified and s.position.value and s.in_air.value in (False, in_air)
            and s.autopilot_config for s in manager.states.values()),
            120 if stage.REAL_SITL else 20)
        assert ready, {d: (s.identity_verified, s.position.value, s.last_error)
                       for d, s in manager.states.items()}
        yield SimpleNamespace(manager=manager, fleet=fleet, bus=bus, settings=settings,
                              commands=CommandService(fleet, EventService(bus), bus, settings))
    finally:
        await manager.stop()


@pytest.fixture
async def linked(settings, sims, sent, wired_database):
    async with connected(settings, sims) as out:
        yield out


# -- G1: connect, nothing armed ---------------------------------------------
@stage.needs_stage("G1")
async def test_g1_1_identity_and_the_simulator_confirmed_first(linked, sent) -> None:
    for i, (drone_id, state) in enumerate(linked.manager.states.items(), start=1):
        adapter = linked.manager.get(drone_id).adapter
        assert adapter.simulator_verified and adapter.command_scope == "SITL"
        assert state.identity_verified and state.system_id == i
        if stage.REAL_SITL:
            assert state.identity.firmware_version == "4.6.3"
        mine = [(what, confirmed) for d, what, confirmed in sent if d == drone_id]
        before = {what for what, confirmed in mine if not confirmed}
        assert before == {"PARAM_REQUEST_READ"}, "only the question 'are you a simulator?'"
        assert mine[0][0] == "PARAM_REQUEST_READ" and any(c for _, c in mine)


@stage.needs_stage("G1")
async def test_g1_2_settings_read_back_match_the_files(linked) -> None:
    for drone_id, state in linked.manager.states.items():
        wanted = stage.file_settings(delivery=drone_id != "D1")
        adapter = linked.manager.get(drone_id).adapter
        got = await adapter.read_parameters(sorted(wanted), timeout_s=2.0, retries=3)
        assert got == pytest.approx(wanted), drone_id
        shown = {i["param"]: i["value"] for i in state.autopilot_config["items"]}
        for name in {"GRIP_ENABLE", "RTL_ALT", "SYSID_MYGCS"} & set(wanted):
            assert shown[name] == wanted[name], (drone_id, name)


@stage.needs_stage("G1")
@pytest.mark.parametrize("wrong", ["system id", "no manifest"])
async def test_g1_3_a_wrong_aircraft_or_missing_guard_file_is_refused(
        settings, sims, sent, monkeypatch, wrong, tmp_path) -> None:
    monkeypatch.setattr(sitl_guard, "validate_sitl_process", PRODUCTION_PROCESS_GATE)
    drone = stage.fleet_config(sims).by_id("D1")
    connection = stage.connection_config(settings.connection)
    if wrong == "system id":
        drone = drone.model_copy(update={"system_id": 2})
    else:
        connection = connection.model_copy(
            update={"sitl_manifest_file": str(tmp_path / "missing.json")})
    adapter = adapter_module.PymavlinkArduPilotAdapter(drone, connection)
    with pytest.raises(PermissionError, match="SITL safety gate refused") as refused:
        await adapter.connect(5.0)
    if stage.REAL_SITL:
        assert ("approved SITL vehicle profile" if wrong == "system id"
                else "invalid SITL manifest") in str(refused.value)
    assert adapter._conn is None and not sent, "no connection, nothing sent"


@stage.needs_stage("G1")
async def test_g1_4_the_closed_gate_refuses_every_flight_command(linked, sent) -> None:
    before = len(sent)
    for drone_id in linked.manager.states:
        for command in sorted(EXECUTION_COMMANDS):
            with pytest.raises(ExecutionAuthorizationError):
                await linked.commands.execute(drone_id=drone_id, command_type=command)
    assert not {what for _, what, _ in sent[before:]} & FLIGHT
    assert not {what for _, what, _ in sent} & FLIGHT, "none since the start either"
    assert not any(s.armed.value for s in linked.manager.states.values())


async def test_the_test_gate_opens_only_while_every_aircraft_is_a_simulator(linked) -> None:
    stage.open_gate_for_simulators_only(linked.commands, linked.manager)
    linked.commands.require_execution_authorization(CommandType.ARM, None)
    d2 = linked.manager.get("D2")
    d2.adapter.simulator_verified = False
    with pytest.raises(ExecutionAuthorizationError):
        linked.commands.require_execution_authorization(CommandType.ARM, None)
    link, d2._adapter = d2._adapter, None      # silent now, confirmed before
    linked.commands.require_execution_authorization(CommandType.ARM, None)
    never = CommandService(linked.fleet, EventService(linked.bus), linked.bus, linked.settings)
    stage.open_gate_for_simulators_only(never, linked.manager)
    with pytest.raises(ExecutionAuthorizationError):
        never.require_execution_authorization(CommandType.ARM, None)
    d2._adapter = link


def test_the_synthetic_battery_model_is_not_the_configured_one(settings) -> None:
    assert stage.synthetic_battery_model().is_calibrated
    assert not settings.load_energy_model().is_calibrated


# -- G2: one delivery -------------------------------------------------------
def services(engine, linked, monkeypatch, flight=None):
    """The GCS's own services over these links; the gate open for simulators."""
    stage.open_gate_for_simulators_only(linked.commands, linked.manager)
    monkeypatch.setattr(d4, "_Fleet", lambda: linked.fleet)
    h = _harness(engine, commands=linked.commands, fence=FENCE)
    availability = SectorReassignmentService(linked.fleet, None, Fence(), MemoryStore(),
                                             linked.bus, linked.settings, None)
    flight = flight or (DeliveryFlightConfig() if stage.REAL_SITL
                        else DeliveryFlightConfig(hold_s=10.0, release_margin_s=2.0))
    h.orch_kwargs.update(availability=lambda d: availability.tracker(d).state,
                         airspace=availability.airspace_check, delivery_flight=flight)
    h.availability = availability
    h.deliveries = _deliveries(h, energy=stage.synthetic_battery_model())
    _wire(h)
    h.linked = linked

    async def inside_the_fence(state, stream):   # as the safety engine does
        if stream == "position":
            h.geofence.evaluate_state(state)

    linked.manager.add_telemetry_hook(inside_the_fence)
    return h


@pytest.fixture
async def world(engine, linked, monkeypatch):
    return services(engine, linked, monkeypatch)


@stage.needs_stage("G2")
async def test_g2_one_delivery_in_calm_air(world, sims, sent) -> None:
    h = world
    states = h.linked.manager.states
    mid = await _searching(h, ["D3"])
    sid = await _seen_by_two(h, mid)
    d3, track, story = states["D3"], [], []

    def note():
        """What the GCS is shown, each time it changes (recorded, not judged)."""
        p, progress = d3.position.value, d3.mission_progress.value
        if p is not None:
            track.append(p.relative_altitude_m)
        now = (progress.current if progress else None, d3.flight_mode.value,
               str(h.availability.tracker("D3").state), bool(d3.armed.value))
        if not story or story[-1][1:] != now:
            story.append((round(asyncio.get_running_loop().time() - began, 1), *now))

    began = asyncio.get_running_loop().time()

    async def delivered():
        note()
        return await _state(h, sid) is SurvivorState.DELIVERED

    await _run(h, mid, delivered, 420 if stage.REAL_SITL else 60)
    task = await _task(h, mid)
    assert task.state is TaskState.COMPLETED
    assert (await _record(h, task.delivery_task_id)).state is DeliveryState.DELIVERED
    assert max(track) <= 25.0 + 1.5, "the delivery altitude, not the search altitude (30 m)"

    chain = await _chain(h, sid)
    [flight] = chain["deliveries"][0]["attempts"]
    assert flight["drone_id"] == "D3" and flight["aircraft_to_drop_point_m"] <= 3.0

    # The mission's loops go on, as they do in the application.
    async def home_and_disarmed():
        note()
        return d3.armed.value is False

    await _run(h, mid, home_and_disarmed, 180 if stage.REAL_SITL else 30)
    for _ in range(25):                      # and a few seconds more
        await h.availability.tick()
        await h.orch.reconcile(mid)
        await h.orch.dispatch_pending(mid)
        note()
        await asyncio.sleep(0.2)
    home, there = d3.home.value, d3.position.value
    assert abs(there.latitude - home.latitude) * 111_195 <= 3.0
    assert abs(there.longitude - home.longitude) * 109_000 <= 3.0
    grips = [d for d, what, _ in sent if what == "MAV_CMD_DO_GRIPPER"]
    assert grips == ["D3"], "one release command, by one aircraft"
    assert not states["D1"].armed.value and not states["D2"].armed.value

    # The simulator's own truth, not the GCS's.
    [(lat, lon, height)] = (stage.gripper_openings("D3") if stage.REAL_SITL
                            else [sims["D3"].released_at])
    north, east = (lat - LAT) * 111_195, (lon - LON) * 109_000
    assert abs((north ** 2 + east ** 2) ** 0.5 - flight["aircraft_to_drop_point_m"]) <= 1.0
    assert abs(height - 10.0) <= 2.0
    print(f"SIMULATED release {uuid.uuid4().hex[:6]}: {north:.2f} m N, {east:.2f} m E, "
          f"{height:.2f} m up")
    print("SHOWN (s, plan item, mode, availability, armed):", *story, sep="\n  SHOWN ")
    print("SHOWN decisions:", [c for c in await _codes(h, mid) if c])

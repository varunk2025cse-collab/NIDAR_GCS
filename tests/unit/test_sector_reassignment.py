"""Scout availability and automatic sector reassignment.

Pure-logic tests (state machine, remaining work, feasibility) plus workflow
tests that run the real reassignment service, command service and pymavlink
adapters against three PROTOCOL-SIMULATOR vehicles (tests/mavlink_sim.py) --
not ArduPilot SITL, not hardware. Persistence uses an in-memory store with
the same interface as the PostgreSQL one.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import app.drone.pymavlink_adapter as adapter_module
from app.core.config import (
    CommandConfig,
    ConnectionConfig,
    DroneConfig,
    DroneRole,
    FleetConfig,
    ReassignmentConfig,
    Settings,
)
from app.core.energy import EnergyModelConfig
from app.core.enums import GeofenceStatus
from app.drone.manager import DroneConnectionManager
from app.drone.types import MissionItemSpec
from app.realtime.event_bus import EventBus, EventType
from app.services.command_service import CommandService
from app.services.event_service import EventService
from app.services.fleet_manager import FleetManager
from app.services.scout_availability import Availability, ScoutEvidence, ScoutTracker
from app.services.orchestrator import OwnershipOutcome
from app.services.sector_reassignment import (
    CandidateContext,
    CheckStatus,
    MissionLimits,
    Proposal,
    ProposalState,
    SectorReassignmentService,
    SectorWork,
    WaypointWork,
    assess,
    remaining_work,
)
from tests.mavlink_sim import MODES, SimulatedArduCopter, allow_only_these_simulators
from tests.unit.test_readiness_fixes import PRINCIPAL

CFG = ReassignmentConfig(suspect_after_s=5, unavailable_after_s=20, confirm_condition_s=3,
                         recovery_stable_s=10)
T0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)


def ev(**kw: Any) -> ScoutEvidence:
    base = dict(drone_id="D1", connected=True, degraded_link=False, contact_age_s=0.2,
                identity_verified=True, in_air=True, flight_mode="AUTO", commanded_mode="PLAN",
                battery_pct=80.0, battery_critical_pct=25.0, has_unfinished_work=True,
                autopilot_healthy=True)
    base.update(kw)
    return ScoutEvidence(**base)  # type: ignore[arg-type]


def at(s: float) -> datetime:
    return T0 + timedelta(seconds=s)


# ---------------------------------------------------------------------------
# availability state machine
# ---------------------------------------------------------------------------
def test_a_missing_packet_or_two_changes_nothing() -> None:
    t = ScoutTracker("D1", CFG)
    for i, age in enumerate((0.2, 0.9, 1.6, 0.1)):
        t.update(ev(contact_age_s=age), at(i))
    assert t.state is Availability.AVAILABLE and t.history == []


def test_temporary_interruption_returns_to_available_not_failure() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=6.0, connected=False), at(0))
    assert t.state is Availability.SUSPECTED_FAILURE
    t.update(ev(contact_age_s=0.3), at(1))
    assert t.state is Availability.AVAILABLE


def test_persistent_link_loss_confirms_unavailable() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=6.0, connected=False), at(0))
    t.update(ev(contact_age_s=21.0, connected=False), at(15))
    assert t.state is Availability.UNAVAILABLE and "no telemetry for 21s" in t.reason
    assert [str(x.to_state) for x in t.history] == ["SUSPECTED_FAILURE", "UNAVAILABLE"]


def test_failsafe_mode_needs_to_persist_and_must_not_be_commanded() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(flight_mode="RTL", commanded_mode="RETURNING"), at(0))
    assert t.state is Availability.AVAILABLE, "an RTL the GCS commanded is not a failure"
    t.update(ev(flight_mode="SMART_RTL"), at(1))
    assert t.state is Availability.SUSPECTED_FAILURE
    t.update(ev(flight_mode="SMART_RTL"), at(4.5))
    assert t.state is Availability.UNAVAILABLE and "SMART_RTL" in t.reason


def test_unexpected_landing_only_after_being_airborne() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(in_air=False, flight_mode="STABILIZE"), at(0))
    t.update(ev(in_air=False, flight_mode="STABILIZE"), at(10))
    assert t.state is Availability.AVAILABLE, "on the ground before launch is not a landing"
    t.update(ev(in_air=True), at(11))
    t.update(ev(in_air=False, flight_mode="LOITER"), at(12))
    t.update(ev(in_air=False, flight_mode="LOITER"), at(15.5))
    assert t.state is Availability.UNAVAILABLE and "on the ground" in t.reason


def test_critical_battery_confirms_and_missing_battery_does_not() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(battery_pct=None), at(0))
    t.update(ev(battery_pct=None), at(10))
    assert t.state is Availability.AVAILABLE, "NO DATA is not a battery failure"
    t.update(ev(battery_pct=20.0), at(11))
    t.update(ev(battery_pct=19.0), at(14.5))
    assert t.state is Availability.UNAVAILABLE and "battery" in t.reason


def test_recovery_needs_stable_health_and_an_explicit_decision() -> None:
    # auto_rejoin off: the operator's decision is the only way back.
    t = ScoutTracker("D1", CFG.model_copy(update={"auto_rejoin": False}))
    t.update(ev(contact_age_s=30, connected=False), at(0))
    assert t.state is Availability.UNAVAILABLE
    t.reassignment_pending("p1")
    t.reassigned("p1")
    t.update(ev(), at(1))
    t.update(ev(), at(5))
    assert t.state is Availability.REASSIGNED, "not yet stable"
    t.update(ev(), at(11.5))
    assert t.state is Availability.RECOVERED and "NOT restored" in t.reason
    t.update(ev(), at(60))
    assert t.state is Availability.RECOVERED, "never returns to AVAILABLE by itself"
    t.accept_recovery("op")
    assert t.state is Availability.AVAILABLE


def test_auto_rejoin_needs_a_second_stable_period_and_restores_nothing() -> None:
    # Stage D4 decision: a RECOVERED scout that stays healthy for another
    # recovery_stable_s becomes AVAILABLE for NEW work only.
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=30, connected=False), at(0))
    t.update(ev(), at(1))
    t.update(ev(), at(11.5))
    assert t.state is Availability.RECOVERED
    t.update(ev(), at(15))
    assert t.state is Availability.RECOVERED, "not yet stable for a second period"
    t.update(ev(contact_age_s=6), at(16))  # link suspect: no longer healthy
    t.update(ev(), at(17))
    t.update(ev(), at(25))
    assert t.state is Availability.RECOVERED, "the stable period restarts after a wobble"
    t.update(ev(), at(27.5))
    assert t.state is Availability.AVAILABLE
    assert "auto-rejoin" in t.reason and "not restored" in t.reason


def test_recovered_scout_lost_again_goes_back_to_unavailable() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=30, connected=False), at(0))
    t.update(ev(), at(1))
    t.update(ev(), at(11.5))
    assert t.state is Availability.RECOVERED
    t.update(ev(contact_age_s=30, connected=False), at(13))
    assert t.state is Availability.UNAVAILABLE


def test_identity_must_be_reverified_before_recovery() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=30, connected=False), at(0))
    t.update(ev(identity_verified=False), at(1))
    t.update(ev(identity_verified=False), at(30))
    assert t.state is Availability.UNAVAILABLE


# ---------------------------------------------------------------------------
# remaining work
# ---------------------------------------------------------------------------
def _sector(n: int = 8, progress: float | None = 0.5, observed: bool = True,
            drone: str = "D1", lat0: float = 11.04) -> SectorWork:
    wps = [WaypointWork(i, lat0 + 0.0003 * i, 77.06, 30.0, 8.0, 2.0) for i in range(n)]
    return SectorWork(f"sec-{drone}", f"S-{drone}", str(uuid.uuid4()), drone, wps, progress,
                      T0 if observed else None,
                      boundary=[(lat0 - 0.001, 77.059), (lat0 - 0.001, 77.061),
                                (lat0 + 0.003, 77.061), (lat0 + 0.003, 77.059)])


def test_partial_sector_resumes_at_the_last_confirmed_waypoint() -> None:
    r = remaining_work(_sector(8, 0.5))
    assert r.confirmed_waypoints == 4 and r.resume_index == 3
    assert r.uncertain_leg == (3, 4), "the leg in progress is searched again"
    assert [w.index for w in r.remaining] == [3, 4, 5, 6, 7]
    assert r.progress_trusted and r.remaining_length_m > 0


def test_disconnect_never_counts_as_complete() -> None:
    r = remaining_work(_sector(6, None, observed=False))
    assert not r.progress_trusted and len(r.remaining) == 6
    assert "whole sector" in r.notes[0]


def test_live_scout_resumes_at_its_current_target() -> None:
    r = remaining_work(_sector(8, 0.25), alive=True)
    assert r.resume_index == 2 and r.uncertain_leg is None


def test_complete_sector_has_no_remaining_work() -> None:
    s = _sector(4, 1.0)
    assert remaining_work(s).remaining == []
    s.completed = True
    assert remaining_work(s).remaining == []


# ---------------------------------------------------------------------------
# feasibility
# ---------------------------------------------------------------------------
def _candidate(**kw: Any) -> CandidateContext:
    base = dict(drone_id="D2", role=DroneRole.SCOUT, availability=Availability.AVAILABLE,
                connected=True, identity_verified=True, contact_age_s=0.3, in_air=True,
                flight_mode="AUTO", battery_pct=80.0, position=(11.05, 77.07),
                home=(11.05, 77.07), blocked_commands={"RELEASE_PAYLOAD": "x"},
                command_scope="SITL", own_remaining=remaining_work(_sector(6, 0.5, drone="D2",
                                                                           lat0=11.05),
                                                                   alive=True),
                own_boundary=[])
    base.update(kw)
    return CandidateContext(**base)  # type: ignore[arg-type]


LIMITS = MissionLimits(elapsed_s=300, max_duration_s=3600, inside_fence=lambda la, lo: True)


def _codes(checks: list[Any]) -> dict[str, str]:
    return {c.code: str(c.status) for c in checks}


def _settings() -> Settings:
    return Settings(secret_key="x" * 40)


def _calibrated(energy_model: EnergyModelConfig) -> EnergyModelConfig:
    return energy_model


def test_feasible_scout_passes_every_check(energy_model: EnergyModelConfig) -> None:
    checks, added_m, added_s = assess(_candidate(), [remaining_work(_sector())], LIMITS,
                                      _settings(), energy_model)
    assert set(_codes(checks).values()) == {"PASS"}, _codes(checks)
    assert added_m > 0 and added_s and added_s > 0


def test_delivery_aircraft_is_never_a_search_replacement(energy_model) -> None:
    checks, *_ = assess(_candidate(role=DroneRole.DELIVERY, drone_id="D3"),
                        [remaining_work(_sector())], LIMITS, _settings(), energy_model)
    assert _codes(checks)["ROLE"] == "FAIL"


def test_real_aircraft_on_a_telemetry_only_link_is_blocked(energy_model) -> None:
    blocked = {c: "D2's link is telemetry-only" for c in ("UPLOAD_MISSION", "START_MISSION")}
    checks, *_ = assess(_candidate(blocked_commands=blocked, command_scope=None),
                        [remaining_work(_sector())], LIMITS, _settings(), energy_model)
    assert _codes(checks)["COMMAND_LINK"] == "FAIL"


def test_no_battery_data_blocks_and_uncalibrated_energy_needs_an_operator(energy_model) -> None:
    checks, *_ = assess(_candidate(battery_pct=None), [remaining_work(_sector())], LIMITS,
                        _settings(), energy_model)
    assert _codes(checks)["BATTERY"] == "BLOCKED"
    checks, *_ = assess(_candidate(), [remaining_work(_sector())], LIMITS, _settings(),
                        EnergyModelConfig())
    assert _codes(checks)["BATTERY"] == "WARN"


def test_insufficient_energy_fails(energy_model) -> None:
    checks, *_ = assess(_candidate(battery_pct=27.0), [remaining_work(_sector())], LIMITS,
                        _settings(), energy_model)
    assert _codes(checks)["BATTERY"] == "FAIL"


def test_geofence_time_and_speed_rules(energy_model) -> None:
    outside = MissionLimits(300, 3600, inside_fence=lambda la, lo: la < 11.041)
    assert _codes(assess(_candidate(), [remaining_work(_sector())], outside, _settings(),
                         energy_model)[0])["GEOFENCE"] == "FAIL"
    nofence = MissionLimits(300, 3600, inside_fence=lambda la, lo: None)
    assert _codes(assess(_candidate(), [remaining_work(_sector())], nofence, _settings(),
                         energy_model)[0])["GEOFENCE"] == "BLOCKED"
    late = MissionLimits(3590, 3600, inside_fence=lambda la, lo: True)
    assert _codes(assess(_candidate(), [remaining_work(_sector())], late, _settings(),
                         energy_model)[0])["MISSION_TIME"] == "FAIL"
    unknown = MissionLimits(None, None, inside_fence=lambda la, lo: True)
    assert _codes(assess(_candidate(), [remaining_work(_sector())], unknown, _settings(),
                         energy_model)[0])["MISSION_TIME"] == "BLOCKED"
    s = _sector()
    s.waypoints = [WaypointWork(w.index, w.latitude, w.longitude, 30.0) for w in s.waypoints]
    nospeed = _candidate(own_remaining=None)
    assert _codes(assess(nospeed, [remaining_work(s)], LIMITS, _settings(),
                         energy_model)[0])["MISSION_TIME"] == "BLOCKED"


def test_overlap_with_the_replacements_own_sector_is_flagged(energy_model) -> None:
    takeover = remaining_work(_sector())
    ring = [(11.0, 77.0), (11.0, 77.1), (11.1, 77.1), (11.1, 77.0)]
    checks, *_ = assess(_candidate(own_boundary=ring), [takeover], LIMITS, _settings(),
                        energy_model)
    assert _codes(checks)["OVERLAP"] == "WARN"


def test_proposal_round_trips_for_persistence() -> None:
    p = Proposal("abc", str(uuid.uuid4()), "D1", "link lost", ProposalState.PROPOSED, T0)
    p.log("PROPOSED", replacement="D2")
    q = Proposal.from_dict(p.as_dict())
    assert q.state is ProposalState.PROPOSED and q.audit == p.audit and q.created_at == T0


# ---------------------------------------------------------------------------
# workflow against three protocol-simulator vehicles
# ---------------------------------------------------------------------------
HOMES = {1: (11.0400, 77.0600, 900.0), 2: (11.0410, 77.0640, 900.0),
         3: (11.0420, 77.0680, 900.0)}


class MemoryStore:
    def __init__(self) -> None:
        self.sectors: dict[str, list[SectorWork]] = {}
        self.saved: dict[str, dict[str, Any]] = {}
        self.handovers: list[Proposal] = []
        self.started = datetime.now(UTC)

    async def mission_member_ids(self, mission_id: str) -> set[str] | None:
        return None  # this in-memory store models no mission membership

    async def unfinished_sectors(self, drone_id: str) -> list[SectorWork]:
        return [s for s in self.sectors.get(drone_id, []) if not s.completed]

    async def mission_timing(self, mission_id: str):
        return self.started, 3600.0

    mission_state_value = "SEARCHING"

    async def mission_state(self, mission_id: str) -> str | None:
        return self.mission_state_value

    async def save(self, proposal: Proposal) -> None:
        self.saved[proposal.id] = proposal.as_dict()

    async def load_open(self) -> list[Proposal]:
        from app.services.sector_reassignment import OPEN_STATES

        return [Proposal.from_dict(d) for d in self.saved.values()
                if ProposalState(d["state"]) in OPEN_STATES]

    async def handover(self, proposal: Proposal) -> None:
        self.handovers.append(proposal)
        moved = self.sectors.pop(proposal.failed_drone_id, [])
        for s in moved:
            s.drone_id = proposal.replacement_drone_id or s.drone_id
        self.sectors.setdefault(proposal.replacement_drone_id or "", []).extend(moved)


class Fence:
    def has_fences(self, mission_id: Any) -> bool:
        return True

    def evaluate(self, mission_id: Any, lat: float, lon: float) -> Any:
        inside = 11.03 < lat < 11.06 and 77.05 < lon < 77.08
        return type("E", (), {"status": GeofenceStatus.INSIDE if inside
                              else GeofenceStatus.BREACHED})()


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "ACK_TIMEOUT_S", 0.4)
    monkeypatch.setattr(adapter_module, "MISSION_STEP_TIMEOUT_S", 0.6)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        environment="development", secret_key="test-secret-key-not-for-flight",
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1:1/none",
        enable_drone_connections=False, enable_safety_engine=False,
        connection=ConnectionConfig(heartbeat_degraded_s=0.6, heartbeat_lost_s=1.5,
                                    connect_timeout_s=4.0, identity_probe_timeout_s=3.0,
                                    reconnect_initial_delay_s=0.1, reconnect_max_delay_s=0.5,
                                    require_identity_probe=True, fail_closed_on_identity=True),
        command=CommandConfig(verification_timeout_s=8.0, verification_poll_s=0.1),
        reassignment=ReassignmentConfig(interval_s=0.2, suspect_after_s=1.0,
                                        unavailable_after_s=2.5, confirm_condition_s=0.5,
                                        recovery_stable_s=1.0, mode="autonomous_sitl",
                                        handover_timeout_s=15.0,
                                        # time compressed like every other limit here:
                                        # an expected exit is timed, but in ~1 s
                                        clearance_descent_mps=60.0, clearance_return_mps=200.0,
                                        clearance_margin_s=0.0,
                                        clearance_fs_gcs_timeout_s=0.5),
    )


@pytest.fixture
def vehicles(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, SimulatedArduCopter]]:
    sims = {f"D{i}": SimulatedArduCopter(i, home=HOMES[i], speed_mps=6.0).start()
            for i in (1, 2, 3)}
    # In-process simulators on random loopback ports, never ArduPilot SITL.
    allow_only_these_simulators(monkeypatch, sims)
    yield sims
    for s in sims.values():
        assert "PARAM_SET" not in s.received
        s.stop()


@dataclass
class World:
    manager: DroneConnectionManager
    fleet: FleetManager
    commands: CommandService
    store: MemoryStore
    service: SectorReassignmentService
    sims: dict[str, SimulatedArduCopter]
    mission_id: str


async def _until(predicate: Any, timeout_s: float) -> bool:
    for _ in range(int(timeout_s / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


def _plan(drone: str, n: int = 12) -> list[WaypointWork]:
    lat, lon, _ = HOMES[int(drone[1:])]
    return [WaypointWork(i, lat + 0.00025 * (i + 1), lon + 0.0002 * (i % 2), 30.0, 6.0, 2.0)
            for i in range(n)]


@pytest.fixture
async def world(settings: Settings, vehicles, bus: EventBus,
                energy_model: EnergyModelConfig) -> AsyncIterator[World]:
    fleet_config = FleetConfig(drones=[
        DroneConfig(drone_id=d, system_id=s.system_id, connection_endpoint=s.endpoint,
                    commands="sitl",
                    role=DroneRole.DELIVERY if d == "D3" else DroneRole.SCOUT)
        for d, s in vehicles.items()])
    manager = DroneConnectionManager(fleet_config, settings.connection, settings.telemetry_rates,
                                     bus)
    await manager.start()
    fleet = FleetManager(manager, fleet_config, settings)
    commands = CommandService(fleet, EventService(bus), bus, settings)
    commands.require_execution_authorization = lambda _command, _mission: None  # type: ignore[method-assign]
    store = MemoryStore()
    service = SectorReassignmentService(fleet, commands, Fence(), store, bus, settings,
                                        energy_model)
    service.system_principal = PRINCIPAL
    # Since D3 the service refuses to execute without the D2 handover check
    # (fail closed; tested in test_orchestrator.py). This suite exercises the
    # protocol side, so D2 approves -- and every consultation is recorded.
    handover_calls: list[tuple[Any, ...]] = []

    async def d2_approves(mission, sector_ids, drone):
        handover_calls.append((mission, sector_ids, drone))
        return OwnershipOutcome(True, "ELIGIBLE", "synthetic D2 verdict (test)", drone)

    d2_approves.calls = handover_calls  # type: ignore[attr-defined]
    service.handover_check = d2_approves
    mission_id = str(uuid.uuid4())
    assert await _until(lambda: all(
        manager.states[d].identity_verified and manager.states[d].position.value
        and manager.states[d].in_air.value is False for d in vehicles), 15)
    # D1 and D2 fly their own sectors; D3 holds on station for delivery
    for drone in ("D1", "D2"):
        wps = _plan(drone)
        adapter = manager.require_adapter(drone)
        items = [MissionItemSpec(w.latitude, w.longitude, w.relative_altitude_m,
                                 speed_mps=w.speed_mps, acceptance_radius_m=2.0) for w in wps]
        assert (await adapter.upload_mission(items)).success
        assert (await adapter.arm()).success and (await adapter.takeoff(30)).success
        store.sectors[drone] = [SectorWork(str(uuid.uuid4()), f"S-{drone}", mission_id, drone,
                                           wps, None, None)]
    d3 = manager.require_adapter("D3")
    assert (await d3.arm()).success and (await d3.takeoff(20)).success
    for drone in ("D1", "D2"):
        assert await _until(lambda d=drone: vehicles[d].rel_alt >= 29.5, 10)
        assert (await manager.require_adapter(drone).start_mission()).success
    # The read-only ArduPilot safety-config read (FS_GCS_ENABLE etc.) runs in the
    # background after connect; reassignment decisions depend on it.
    assert await _until(lambda: all(manager.states[d].autopilot_config for d in vehicles), 30)
    try:
        yield World(manager, fleet, commands, store, service, vehicles, mission_id)
    finally:
        await service.stop()
        await manager.stop()


def _sync_progress(w: World) -> None:
    """What SearchSectorManager.sync_progress does from live telemetry."""
    for drone, sectors in w.store.sectors.items():
        p = w.manager.states[drone].mission_progress.value
        if p is not None and w.manager.states[drone].is_connected and sectors:
            sectors[0].progress = p.current / p.total
            sectors[0].progress_observed_at = datetime.now(UTC)


async def _run(w: World, until: Any, timeout_s: float = 20.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        _sync_progress(w)
        await w.service.tick()
        if until():
            return True
        await asyncio.sleep(0.2)
    return bool(until())


async def test_d1_lost_d2_takes_over_autonomously_in_sitl_mode(world: World) -> None:
    w = world
    assert await _run(w, lambda: (w.manager.states["D1"].mission_progress.value or
                                  type("P", (), {"current": 0})).current >= 3, 20)
    w.sims["D1"].drop_link()
    # passes through DEGRADED and SUSPECTED_FAILURE before it is confirmed
    assert await _run(w, lambda: w.service.tracker("D1").state
                      is Availability.SUSPECTED_FAILURE, 5)
    assert await _run(w, lambda: any(p.state is ProposalState.HANDOVER_CONFIRMED
                                     for p in w.service.proposals.values()), 40)
    p = next(iter(w.service.proposals.values()))
    assert p.failed_drone_id == "D1" and p.replacement_drone_id == "D2"
    assert p.decision == "AUTONOMOUS_SITL"
    assert all(c["status"] == "PASS" for c in p.checks), p.checks
    d1 = p.sectors[0]
    assert d1["confirmed_waypoints"] >= 3 and d1["resume_index"] == d1["confirmed_waypoints"] - 1
    # D2's aircraft holds its own remaining work followed by D1's
    nav = [i for i in w.sims["D2"].missions[0] if i.command == 16][1:]
    assert len(nav) == len(p.plan)
    assert w.sims["D2"].mode == MODES["AUTO"]
    assert w.service.tracker("D1").state is Availability.REASSIGNED
    assert w.store.handovers and w.store.handovers[0].id == p.id
    # D3 untouched: no search plan, still holding for delivery
    assert w.sims["D3"].missions[0] == [] and w.sims["D3"].mode == MODES["GUIDED"]
    actions = [a["action"] for a in p.audit]
    assert actions[:3] == ["FAILURE_CONFIRMED", "PROGRESS_FROZEN", "PROPOSED"]
    assert actions[-5:] == ["APPROVED", "D2_HANDOVER_CHECK", "UPLOAD", "START",
                            "HANDOVER_CONFIRMED"], "D2 is consulted before any upload"
    assert [c[2] for c in w.service.handover_check.calls] == ["D2"]  # type: ignore[union-attr]


async def test_propose_mode_waits_for_operator_approval(world: World) -> None:
    w = world
    w.service._cfg = w.service._cfg.model_copy(update={"mode": "propose"})
    assert await _run(w, lambda: (w.manager.states["D1"].mission_progress.value or
                                  type("P", (), {"current": 0})).current >= 2, 20)
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: bool(w.service.proposals), 10)
    p = next(iter(w.service.proposals.values()))
    await asyncio.sleep(0.5)
    assert p.state is ProposalState.PROPOSED, "nothing executes without approval"
    assert len(w.sims["D2"].missions[0]) == 14, "D2 still holds only its own plan"
    await w.service.approve(p.id, PRINCIPAL)
    assert p.decision == "OPERATOR" and p.decided_by == PRINCIPAL.username
    assert await _run(w, lambda: p.state is ProposalState.HANDOVER_CONFIRMED, 20)


async def test_both_scouts_lost_blocks_and_preserves_the_work(world: World) -> None:
    w = world
    await _run(w, lambda: False, 1.0)
    w.sims["D1"].drop_link()
    w.sims["D2"].drop_link()
    assert await _run(w, lambda: len(w.service.proposals) >= 1 and all(
        p.state is ProposalState.BLOCKED for p in w.service.proposals.values()), 10)
    p = next(iter(w.service.proposals.values()))
    assert "operator decision required" in (p.detail or "")
    assert w.store.handovers == [] and w.store.sectors["D1"], "work preserved"
    assert w.sims["D3"].missions[0] == [], "D3 is never drafted into search"


async def test_upload_refused_fails_without_changing_ownership(world: World) -> None:
    w = world
    await _run(w, lambda: False, 1.0)
    w.sims["D2"].faults.reject_upload = 4  # MAV_MISSION_NO_SPACE
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: any(p.state is ProposalState.FAILED
                                     for p in w.service.proposals.values()), 15)
    p = next(iter(w.service.proposals.values()))
    assert "not accepted" in (p.detail or "") or "refused" in (p.detail or "")
    assert w.store.handovers == [] and w.store.sectors["D1"]
    assert w.service.tracker("D1").state is Availability.REASSIGNMENT_PENDING


async def test_scout_that_comes_back_is_recovered_not_restored(world: World) -> None:
    w = world
    w.service._cfg = w.service._cfg.model_copy(update={"mode": "propose"})
    await _run(w, lambda: False, 1.0)
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: w.service.tracker("D1").state
                      is Availability.REASSIGNMENT_PENDING, 10)
    w.sims["D1"].restore_link()
    assert await _run(w, lambda: w.service.tracker("D1").state is Availability.RECOVERED, 20)
    assert w.service.tracker("D1").state is not Availability.AVAILABLE
    w.service.accept_recovery("D1", "op")
    assert w.service.tracker("D1").state is Availability.AVAILABLE


async def test_restart_during_execution_is_interrupted_not_resumed(world: World) -> None:
    w = world
    p = Proposal("restart1", w.mission_id, "D1", "link lost", ProposalState.AWAITING_HANDOVER,
                 datetime.now(UTC), replacement_drone_id="D2")
    await w.store.save(p)
    fresh = SectorReassignmentService(w.fleet, w.commands, Fence(), w.store, EventBus(),
                                      w.service._settings, w.service._energy)
    w.service._cfg = w.service._cfg.model_copy(update={"enabled": False})
    fresh._cfg = fresh._cfg.model_copy(update={"enabled": False})
    await fresh.start()
    assert fresh.proposals["restart1"].state is ProposalState.INTERRUPTED
    assert "re-evaluated" in (fresh.proposals["restart1"].detail or "")


def test_check_statuses_are_ordered_fail_worst() -> None:
    from app.services.sector_reassignment import Check, worst

    assert worst([Check("a", CheckStatus.PASS, ""), Check("b", CheckStatus.WARN, "")]) \
        is CheckStatus.WARN
    assert worst([Check("a", CheckStatus.BLOCKED, ""), Check("b", CheckStatus.FAIL, "")]) \
        is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# edge cases added in the software review (2026-11-26)
# ---------------------------------------------------------------------------
from app.services.sector_reassignment import FailedScout, failed_scout_clear  # noqa: E402


def _failed(**kw: Any) -> FailedScout:
    # Lost 10 min ago at 30 m, 200 m from home: long enough for every expected
    # exit at the default slow rates (descent 60 s, return 67+60 s, margin 30 s).
    base = dict(drone_id="D1", trigger="no telemetry for 21s", in_air=True, flight_mode="AUTO",
                fs_gcs_enable=1.0, fs_gcs_status="NOT_VALIDATED", gcs_heartbeat_sent=True,
                contact_age_s=600.0, altitude_m=30.0, distance_home_m=200.0)
    base.update(kw)
    return FailedScout(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(("kw", "status"), [
    ({"in_air": False}, "PASS"),                                  # observed on the ground
    ({"in_air": False, "contact_age_s": 0.0}, "PASS"),            # ...clears at once
    ({"flight_mode": "LAND"}, "PASS"),                            # landing, long enough ago
    ({"flight_mode": "SMART_RTL"}, "PASS"),                       # returning, long enough ago
    ({}, "PASS"),                                                 # GCS failsafe, long enough ago
    ({"gcs_heartbeat_sent": False}, "WARN"),                      # real D1 today: no heartbeat
    ({"fs_gcs_status": "MISMATCH"}, "WARN"),                      # watches another GCS id
    ({"fs_gcs_enable": 0.0}, "WARN"),                             # failsafe off
    ({"fs_gcs_enable": None, "fs_gcs_status": None}, "WARN"),     # never read
    ({"trigger": "autopilot switched to LOITER"}, "WARN"),        # not a link loss
])
def test_lost_scout_airspace_is_clear_only_on_evidence(kw, status) -> None:
    assert str(failed_scout_clear(_failed(**kw)).status) == status


# remediation R-3 (W-4): an expectation clears only once it has had time
@pytest.mark.parametrize(("mode", "needed_s"), [
    ("LAND", 30 / 0.5 + 30),                       # descent + margin
    ("SMART_RTL", 200 / 3.0 + 30 / 0.5 + 30),      # return + descent + margin
    ("AUTO", 5 + 200 / 3.0 + 30 / 0.5 + 30),       # FS_GCS_TIMEOUT + return + descent + margin
])
def test_an_expected_exit_clears_only_after_the_time_it_needs(mode, needed_s) -> None:
    early = failed_scout_clear(_failed(flight_mode=mode, contact_age_s=needed_s - 1))
    late = failed_scout_clear(_failed(flight_mode=mode, contact_age_s=needed_s + 1))
    assert str(early.status) == "WARN" and "may still be over the area" in early.reason
    assert str(late.status) == "PASS" and "expectation, not an observation" in late.reason
    assert late.observed["needed_s"] == pytest.approx(needed_s, abs=0.1)


@pytest.mark.parametrize("missing", ["contact_age_s", "altitude_m", "distance_home_m"])
def test_an_expected_exit_that_cannot_be_timed_never_clears(missing) -> None:
    for mode in ("SMART_RTL", "AUTO"):
        check = failed_scout_clear(_failed(flight_mode=mode, **{missing: None}))
        assert str(check.status) == "WARN" and "cannot be timed" in check.reason
    landing = failed_scout_clear(_failed(flight_mode="LAND", **{missing: None}))
    expected = "PASS" if missing == "distance_home_m" else "WARN"  # landing needs no distance
    assert str(landing.status) == expected


def test_the_aircrafts_own_failsafe_timeout_is_used_when_read() -> None:
    from app.services.sector_reassignment import ClearanceTiming

    timing = ClearanceTiming(descent_mps=1.0, return_mps=10.0, margin_s=0.0,
                             fs_gcs_timeout_s=5.0)
    f = _failed(altitude_m=10.0, distance_home_m=100.0, timing=timing,
                fs_gcs_timeout_s=60.0, contact_age_s=75.0)   # 60 + 10 + 10 = 80 s
    assert str(failed_scout_clear(f).status) == "WARN"
    f.contact_age_s = 81.0
    assert str(failed_scout_clear(f).status) == "PASS"


def test_tracker_records_when_contact_was_last_seen() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=0.4), at(10))
    assert t.last_contact_at == at(10) - timedelta(seconds=0.4)
    t.update(ev(connected=False, contact_age_s=30.0), at(40))      # lost: unchanged
    assert t.last_contact_at == at(10) - timedelta(seconds=0.4)


def test_reassignment_only_while_searching(energy_model) -> None:
    for state, expected in (("SEARCHING", "PASS"), ("PAUSED", "FAIL"), ("RTL", "FAIL"),
                            ("ABORTING", "FAIL"), ("UNKNOWN", "FAIL")):
        limits = MissionLimits(300, 3600, inside_fence=lambda la, lo: True, mission_state=state)
        checks, *_ = assess(_candidate(), [remaining_work(_sector())], limits, _settings(),
                            energy_model)
        assert _codes(checks)["MISSION_PHASE"] == expected, state


def test_tracker_reports_when_it_last_evaluated() -> None:
    t = ScoutTracker("D1", CFG)
    assert t.as_dict()["evaluated_at"] is None
    t.update(ev(), at(0))
    assert t.as_dict()["evaluated_at"] == at(0).isoformat()


async def test_handover_needs_progress_reported_after_the_new_plan_started(settings,
                                                                          energy_model) -> None:
    """An old MISSION_CURRENT with the same plan length must not confirm a handover."""
    import time
    from types import SimpleNamespace

    from app.core.freshness import TimedValue
    from app.drone.types import MissionProgress

    progress: TimedValue[MissionProgress] = TimedValue()
    progress.set(MissionProgress(0, 5))            # reported BEFORE the start
    replacement = SimpleNamespace(mission_progress=progress, is_connected=True,
                                  flight_mode=SimpleNamespace(value="AUTO"))
    fleet = SimpleNamespace(state=lambda d: replacement, states={})
    store = MemoryStore()
    svc = SectorReassignmentService(fleet, None, Fence(), store, EventBus(), settings,
                                    energy_model)
    p = Proposal("h1", str(uuid.uuid4()), "D1", "link lost", ProposalState.AWAITING_HANDOVER,
                 datetime.now(UTC), replacement_drone_id="D2",
                 plan=[{"latitude": 0, "longitude": 0, "relative_altitude_m": 30}] * 5)
    p.started_at = datetime.now(UTC)
    svc.proposals[p.id] = p
    await asyncio.sleep(0.05)  # Windows' monotonic clock ticks every ~15.6 ms
    svc._started_mono[p.id] = time.monotonic()
    await svc._check_handovers()
    assert p.state is ProposalState.AWAITING_HANDOVER and store.handovers == []
    await asyncio.sleep(0.05)
    progress.set(MissionProgress(1, 5))            # reported AFTER the start
    await svc._check_handovers()
    assert p.state is ProposalState.HANDOVER_CONFIRMED and store.handovers == [p]


async def test_paused_mission_blocks_reassignment(world: World) -> None:
    w = world
    w.store.mission_state_value = "PAUSED"
    await _run(w, lambda: False, 1.0)
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: bool(w.service.proposals), 10)
    p = next(iter(w.service.proposals.values()))
    assert p.state is ProposalState.BLOCKED and "SEARCHING" in (p.detail or "")
    assert len(w.sims["D2"].missions[0]) == 14, "D2's plan untouched"


@pytest.mark.parametrize("case", ["failsafe off", "4.7, watching another GCS"])
async def test_no_gcs_failsafe_means_no_autonomous_takeover(world: World, case: str) -> None:
    """D1 lost while flying, with no failsafe that would notice losing this
    GCS: it may still be up there."""
    w = world
    if case == "failsafe off":
        w.sims["D1"].params["FS_GCS_ENABLE"] = 0.0
    else:
        del w.sims["D1"].params["SYSID_MYGCS"]
        w.sims["D1"].params.update(MAV_GCS_SYSID=255.0, MAV_GCS_SYSID_HI=0.0)
    config = await w.manager.get("D1").read_autopilot_config()
    assert config is not None
    row = next(r for r in config["items"] if r["param"] == "FS_GCS_ENABLE")
    assert row["status"] == ("DISABLED" if case == "failsafe off" else "MISMATCH")
    await _run(w, lambda: False, 1.0)
    w.sims["D1"].drop_link()
    assert await _run(w, lambda: bool(w.service.proposals), 10)
    p = next(iter(w.service.proposals.values()))
    clear = next(c for c in p.checks if c["code"] == "FAILED_SCOUT_CLEAR")
    assert clear["status"] == "WARN" and "airspace" in clear["reason"]
    await asyncio.sleep(0.5)
    assert p.state is ProposalState.PROPOSED, "a WARN is never executed autonomously"
    assert len(w.sims["D2"].missions[0]) == 14


async def test_lost_scout_reappearing_on_its_old_plan_raises_a_conflict(world: World,
                                                                       bus: EventBus) -> None:
    w = world
    seen: list[Any] = []

    async def collect(event: Any) -> None:
        seen.append(event)

    bus.on_any(collect)
    await _run(w, lambda: False, 1.0)
    w.sims["D1"].drop_link()
    ok = await _run(w, lambda: any(p.state is ProposalState.HANDOVER_CONFIRMED
                                   for p in w.service.proposals.values()), 40)
    assert ok, [(p.state, [c for c in p.checks if c["status"] != "PASS"])
                for p in w.service.proposals.values()]
    # The simulated D1 kept flying its AUTO plan while the link was down.
    w.sims["D1"].restore_link()
    p = next(iter(w.service.proposals.values()))
    assert await _run(w, lambda: any(a["action"] == "RECOVERED_SCOUT_STILL_ON_OLD_PLAN"
                                     for a in p.audit), 20)
    await asyncio.sleep(0.2)
    assert any("CONFLICT" in str(e.payload.get("message", "")) for e in seen)


def test_decisions_about_a_lost_scout_use_its_last_in_contact_state() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(in_air=True, flight_mode="AUTO"), at(0))
    # link drops: the GCS clears live telemetry to NO DATA
    t.update(ev(connected=False, contact_age_s=25, in_air=None, flight_mode=None), at(25))
    assert t.state is Availability.UNAVAILABLE
    assert t.last_evidence.in_air is None
    assert t.last_contact_evidence is not None
    assert t.last_contact_evidence.in_air is True and t.last_contact_evidence.flight_mode == "AUTO"


# ---------------------------------------------------------------------------
# remediation M-1: availability survives a GCS restart
# ---------------------------------------------------------------------------
def test_a_scout_lost_before_a_restart_must_earn_its_way_back() -> None:
    t = ScoutTracker("D1", CFG)                       # fresh after the restart
    assert t.restore(Availability.REASSIGNED, at(-600)) is not None
    assert t.state is Availability.UNAVAILABLE and "restored after a GCS restart" in t.reason
    # it reconnects healthy at once: still not available
    assert t.update(ev(), at(0)) is None and t.state is Availability.UNAVAILABLE
    t.update(ev(), at(CFG.recovery_stable_s - 1))
    assert t.state is Availability.UNAVAILABLE
    t.update(ev(), at(CFG.recovery_stable_s))
    assert t.state is Availability.RECOVERED, "the normal stable period applies"
    t.update(ev(), at(2 * CFG.recovery_stable_s))
    assert t.state is Availability.AVAILABLE, "auto-rejoin after a second stable period"


@pytest.mark.parametrize(("recorded", "expected"), [
    (Availability.UNAVAILABLE, Availability.UNAVAILABLE),
    (Availability.REASSIGNMENT_PENDING, Availability.UNAVAILABLE),
    (Availability.REASSIGNED, Availability.UNAVAILABLE),
    (Availability.RECOVERED, Availability.RECOVERED),
    (Availability.AVAILABLE, Availability.AVAILABLE),           # nothing to restore
    (Availability.SUSPECTED_FAILURE, Availability.AVAILABLE),   # fresh evidence decides
])
def test_restore_maps_the_recorded_state(recorded, expected) -> None:
    t = ScoutTracker("D1", CFG)
    t.restore(recorded, at(0))
    assert t.state is expected


async def test_the_service_restores_trackers_from_the_recorded_history(settings,
                                                                     energy_model) -> None:
    from types import SimpleNamespace

    class _History(MemoryStore):
        def __init__(self, records):
            super().__init__()
            self.records = records

        async def last_availability(self):
            return self.records

    bus = EventBus()
    seen: list[Any] = []

    async def record(event: Any) -> None:
        seen.append(event)

    bus.on(EventType.SCOUT_AVAILABILITY_CHANGED, record)
    await bus.start()
    store = _History({"D1": ("REASSIGNED", at(-60)), "D2": ("AVAILABLE", at(-60)),
                      "D9": ("NOT_A_STATE", at(-60))})
    svc = SectorReassignmentService(SimpleNamespace(states={}), None, Fence(), store, bus,
                                    settings.model_copy(update={"reassignment":
                                        settings.reassignment.model_copy(update={
                                            "enabled": False})}), energy_model)
    await svc.start()
    assert svc.tracker("D1").state is Availability.UNAVAILABLE
    assert svc.tracker("D2").state is Availability.AVAILABLE
    await asyncio.sleep(0.05)  # the bus delivers asynchronously
    assert [e.drone_id for e in seen] == ["D1"], "shown on the timeline"
    await svc.stop()

    store.records = None                              # history unreadable: fresh start
    svc2 = SectorReassignmentService(SimpleNamespace(states={}), None, Fence(), store, bus,
                                     svc._settings, energy_model)
    await svc2._restore_availability()
    assert svc2.tracker("D1").state is Availability.AVAILABLE
    await bus.stop()


# ---------------------------------------------------------------------------
# remediation M-6 (W-9): auto-rejoin needs the autopilot's own health report
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("report", [None, False])
def test_auto_rejoin_needs_a_good_autopilot_health_report(report) -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=30, connected=False), at(0))
    t.update(ev(autopilot_healthy=report), at(1))
    t.update(ev(autopilot_healthy=report), at(11.5))
    assert t.state is Availability.RECOVERED, "link-level recovery is still reported"
    t.update(ev(autopilot_healthy=report), at(60))
    assert t.state is Availability.RECOVERED, "never rejoins on the link alone"
    t.update(ev(), at(61))                         # a good report arrives
    t.update(ev(), at(61 + CFG.recovery_stable_s - 1))
    assert t.state is Availability.RECOVERED, "the good report must last the stable period"
    t.update(ev(), at(61 + CFG.recovery_stable_s))
    assert t.state is Availability.AVAILABLE


def test_an_operator_can_still_return_a_scout_without_the_report() -> None:
    t = ScoutTracker("D1", CFG)
    t.update(ev(contact_age_s=30, connected=False), at(0))
    t.update(ev(autopilot_healthy=None), at(1))
    t.update(ev(autopilot_healthy=None), at(11.5))
    t.accept_recovery("op")
    assert t.state is Availability.AVAILABLE

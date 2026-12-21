"""Validate the GCS's ArduPilot command path against three ArduPilot SITL vehicles.

    python -m scripts.sitl_validate                     # D1/D2/D3 on tcp 5760/5770/5780
    python -m scripts.sitl_validate --fleet config/fleet.sitl.yaml --out run/

SIMULATION ONLY. Start the simulators first (deploy/sitl/start_sitl_fleet.ps1).

Safety guards -- the script refuses to run unless all of these hold:
  * every aircraft in the fleet file is ``commands: sitl`` (the config itself
    only allows that for loopback tcpout:// / udpin:// endpoints);
  * every vehicle answers ``SIM_SPEEDUP``, a parameter that exists only in
    ArduPilot SITL -- a real flight controller has no SIM_* parameters, so a
    real aircraft on a loopback route (e.g. via MAVProxy) is detected and the
    run stops before any command is sent.

It drives the real GCS stack (identity probe, connection manager, pymavlink
adapter, command service, mission workflows) and records what each simulated
vehicle actually did. A scenario passes only on observed telemetry, never on
a command having been sent. Preflight and the search-sector database are
stubbed (they need PostgreSQL); that is recorded in the evidence file.

Evidence: run/sitl_evidence_<UTC timestamp>.json, plus a summary on stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.config import (  # noqa: E402
    CommandConfig,
    ConnectionConfig,
    DroneRole,
    FleetConfig,
    Settings,
    validate_sitl_fleet,
)
from app.core.enums import CommandState, CommandType, MissionState, OperatorRole  # noqa: E402
from app.core.security import TokenPrincipal  # noqa: E402
from app.drone.manager import DroneConnectionManager  # noqa: E402
from app.drone.types import GeofencePolygonSpec, MissionItemSpec  # noqa: E402
from app.models.mission import Mission  # noqa: E402
from app.realtime.event_bus import EventBus  # noqa: E402
from app.services.command_service import CommandService  # noqa: E402
from app.services.event_service import EventService  # noqa: E402
from app.services.fleet_manager import FleetManager  # noqa: E402
from app.services.geofence_service import GeofenceService  # noqa: E402
from app.services.mission_manager import MissionManager  # noqa: E402
from app.services.preflight import PreflightReport  # noqa: E402
from app.services.safety_engine import SafetyEngine  # noqa: E402

PRINCIPAL = TokenPrincipal(operator_id=uuid.uuid4(), username="sitl-validation",
                           role=OperatorRole.OPERATOR, token_id="sitl",
                           expires_at=datetime(2099, 1, 1, tzinfo=UTC))
SEARCH_ALT_M = 25.0
WAYPOINTS = 6


@dataclass
class Scenario:
    name: str
    status: str = "NOT_RUN"
    observed: dict[str, Any] = field(default_factory=dict)
    note: str | None = None


class _Session:
    def add(self, _row: Any) -> None:
        pass

    async def flush(self) -> None:
        pass


class _StubPreflight:
    """Real preflight queries PostgreSQL; its per-aircraft checks are unit-tested."""

    async def run(self, session: Any, mission: Mission, drone_ids: list[str]) -> PreflightReport:
        return PreflightReport(mission_id=mission.id)


class _Fence:
    def __init__(self, homes: dict[str, tuple[float, float]]) -> None:
        lats = [h[0] for h in homes.values()]
        lons = [h[1] for h in homes.values()]
        m = 0.003  # ~300 m margin around the three homes
        self.ring = [(min(lats) - m, min(lons) - m), (min(lats) - m, max(lons) + m),
                     (max(lats) + m, max(lons) + m), (max(lats) + m, min(lons) - m)]

    def upload_specs(self, mission_id: Any) -> list[GeofencePolygonSpec]:
        return [GeofencePolygonSpec(points=self.ring, inclusion=True)]

    async def load_for_mission(self, session: Any, mission_id: Any) -> None:
        return None

    def clear_mission(self, mission_id: Any) -> None:
        return None

    def has_fences(self, mission_id: Any) -> bool:
        return True


@dataclass
class _Sector:
    sector_code: str
    drone_id: str
    id: uuid.UUID = field(default_factory=uuid.uuid4)


class _Search:
    def __init__(self, homes: dict[str, tuple[float, float]], scouts: list[str]) -> None:
        self.homes, self.sectors = homes, [_Sector(f"S-{d}", d) for d in scouts]
        self.started: list[str] = []

    async def startable_sectors(self, session: Any, mission_id: Any, drone_ids: list[str]):
        return [s for s in self.sectors if s.drone_id in drone_ids]

    async def mission_items(self, session: Any, sector: _Sector):
        lat, lon = self.homes[sector.drone_id]
        # a short lawnmower east of each scout's own home, 25 m apart
        items = []
        for i in range(WAYPOINTS):
            row = i // 2
            east = 0.0003 if i % 2 == 0 else 0.0009
            items.append(MissionItemSpec(lat + 0.00022 * row, lon + east, SEARCH_ALT_M,
                                         speed_mps=6.0, acceptance_radius_m=2.0))
        return sector.drone_id, items

    async def record_upload(self, session: Any, sector: _Sector, count: int) -> None:
        return None

    async def mark_started(self, session: Any, sector: _Sector, drone_id: str) -> None:
        self.started.append(drone_id)


async def _until(predicate: Any, timeout_s: float, poll: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(poll)
    return bool(predicate())


def _settings(manifest: Path, executable: Path, executable_sha256: str) -> Settings:
    return Settings(
        environment="development", enable_drone_connections=False,
        enable_safety_engine=False,
        connection=ConnectionConfig(require_identity_probe=True, fail_closed_on_identity=True,
                                    identity_probe_timeout_s=10.0, connect_timeout_s=15.0,
                                    sitl_manifest_file=str(manifest),
                                    sitl_executable_path=str(executable),
                                    sitl_executable_sha256=executable_sha256),
        command=CommandConfig(verification_timeout_s=30.0, verification_poll_s=0.2),
    )


async def run(fleet_file: Path, out_dir: Path, manifest: Path,
              executable: Path, executable_sha256: str) -> int:
    import yaml

    text = await asyncio.to_thread(fleet_file.read_text, encoding="utf-8")
    fleet = FleetConfig.model_validate(yaml.safe_load(text))
    try:
        validate_sitl_fleet(fleet)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 2
    drones = [d for d in fleet.drones if d.enabled]
    if not drones or any(d.commands != "sitl" for d in drones):
        print("REFUSED: every enabled aircraft must be `commands: sitl` (simulator only).")
        return 2
    settings = _settings(manifest, executable, executable_sha256)
    bus = EventBus()
    await bus.start()
    manager = DroneConnectionManager(FleetConfig(drones=drones), settings.connection,
                                     settings.telemetry_rates, bus)
    scenarios: list[Scenario] = []
    evidence: dict[str, Any] = {
        "kind": "ArduPilot SITL", "started_at": datetime.now(UTC).isoformat(),
        "fleet_file": str(fleet_file), "stubbed": ["preflight (needs PostgreSQL)",
                                                   "search sectors (needs PostgreSQL)"],
        "scenarios": scenarios,
    }

    def scenario(name: str) -> Scenario:
        s = Scenario(name)
        scenarios.append(s)
        print(f"-- {name}")
        return s

    def done(s: Scenario, ok: bool, **observed: Any) -> bool:
        s.status = "PASS" if ok else "FAIL"
        s.observed.update(observed)
        print(f"   {s.status} {json.dumps(observed, default=str)[:300]}")
        return ok

    ids = [d.drone_id for d in drones]
    try:
        await manager.start()
        states = manager.states
        fm = FleetManager(manager, FleetConfig(drones=drones), settings)
        events = EventService(bus)
        commands = CommandService(fm, events, bus, settings)

        # 1-2: connect, identities
        s = scenario("connect and verify identities independently")
        ok = await _until(lambda: all(states[d].identity_verified for d in ids), 60)
        done(s, ok and len({states[d].identity.system_id for d in ids if states[d].identity})
             == len(ids), identities={d: (states[d].identity.system_id if states[d].identity
                                          else None, str(states[d].connection_state))
                                      for d in ids})
        if not ok:
            return _finish(evidence, out_dir)

        # guard: SITL only
        s = scenario("guard: every vehicle is ArduPilot SITL (SIM_SPEEDUP present)")
        sim_params = {}
        for d in ids:
            adapter = manager.require_adapter(d)
            sim_params[d] = (await adapter.read_parameters(["SIM_SPEEDUP"]))["SIM_SPEEDUP"]
        if not done(s, all(v is not None for v in sim_params.values()), SIM_SPEEDUP=sim_params):
            print("REFUSED: a vehicle without SIM_* parameters is not a simulator.")
            return _finish(evidence, out_dir)

        evidence["firmware"] = {d: states[d].identity.firmware_version for d in ids}

        # 3: telemetry and health
        s = scenario("telemetry and health per vehicle")
        ok = await _until(lambda: all(states[d].position.value and states[d].health.value
                                      for d in ids), 60)
        homes = {d: (states[d].position.value.latitude, states[d].position.value.longitude)
                 for d in ids if states[d].position.value}
        done(s, ok and len(set(homes.values())) == len(ids), homes=homes,
             modes={d: states[d].flight_mode.value for d in ids},
             gps={d: getattr(states[d].gps.value, "fix_type_name", None) for d in ids},
             battery={d: getattr(states[d].battery.value, "remaining_percent", None)
                      for d in ids},
             prearm={d: states[d].prearm_failures() for d in ids})

        # 4: safety parameters (read-only)
        s = scenario("read safety parameters (read-only)")
        ok = await _until(lambda: all(states[d].autopilot_config for d in ids), 60)
        done(s, ok, blocking={d: (states[d].autopilot_config or {}).get("blocking")
                              for d in ids},
             counts={d: (states[d].autopilot_config or {}).get("counts") for d in ids})

        # wait until ArduPilot itself says each vehicle is armable (EKF/GPS settle)
        s = scenario("wait for ArduPilot pre-arm checks to pass")
        ok = await _until(lambda: all(states[d].health.value and states[d].health.value.armable
                                      and states[d].health.value.global_position_ok
                                      and states[d].health.value.home_position_ok
                                      for d in ids), 180)
        done(s, ok, health={d: states[d].health.value.as_dict() if states[d].health.value
                            else None for d in ids})
        if not ok:
            return _finish(evidence, out_dir)

        # 5: flight-mode change on the ground, verified from the heartbeat
        s = scenario("mode change verified from telemetry (HOLD -> LOITER)")
        outs = [await commands.execute(drone_id=d, command_type=CommandType.HOLD,
                                       principal=PRINCIPAL) for d in ids]
        done(s, all(o.state is CommandState.COMPLETED for o in outs),
             results={o.drone_id: (str(o.state), o.verification.get("flight_mode"))
                      for o in outs})

        # 13a: rejections -- takeoff while disarmed (ArduPilot), start on the ground (GCS)
        s = scenario("rejections: ArduPilot refuses takeoff disarmed; GCS refuses AUTO on ground")
        adapter = manager.require_adapter(ids[0])
        takeoff = await adapter.takeoff(10.0)
        try:
            await commands.execute(drone_id=ids[0], command_type=CommandType.START_MISSION,
                                   principal=PRINCIPAL)
            refused = False
        except Exception as exc:
            refused = "AIRBORNE" in str(getattr(exc, "details", exc))
        done(s, (not takeoff.success and takeoff.acknowledged) and refused,
             takeoff=(takeoff.result_code, takeoff.detail), start_on_ground_refused=refused)

        # 6-8: one-click start (fence + plan upload with read-back, arm, takeoff, AUTO)
        scouts = [d for d in ids if states[d].role is DroneRole.SCOUT] or ids[:1]
        missions = MissionManager(fm, commands, _StubPreflight(), _Fence(homes),
                                  SafetyEngine(fm, GeofenceService(settings), bus, settings),
                                  events, bus, settings)

        async def mission_ids(session: Any, mission_id: Any) -> list[str]:
            return ids

        missions.mission_drone_ids = mission_ids  # type: ignore[method-assign]
        search = _Search(homes, scouts)
        missions.bind_search(search)
        mission = Mission(id=uuid.uuid4(), name="sitl", state=MissionState.READY,
                          search_altitude_m=SEARCH_ALT_M, delivery_altitude_m=20.0,
                          max_duration_s=1200)
        s = scenario("one-click start: fence + plan (read back), arm, takeoff, search")
        result, _ = await missions.start(_Session(), mission, PRINCIPAL)
        done(s, mission.state is MissionState.SEARCHING, mission_state=str(mission.state),
             detail=result.detail,
             results=[(r.drone_id, r.requested, r.state, r.verified) for r in result.results],
             altitudes={d: getattr(states[d].position.value, "relative_altitude_m", None)
                        for d in ids})

        if mission.state is MissionState.SEARCHING:
            # 8: progress
            s = scenario("waypoint progress tracking")
            ok = await _until(lambda: all((p := states[d].mission_progress.value) is not None
                                          and p.current >= 2 for d in scouts), 120)
            done(s, ok, progress={d: str(states[d].mission_progress.value) for d in scouts})

            # 9: pause / resume
            s = scenario("pause (LOITER) and resume (AUTO from the current item)")
            paused = await missions.pause(_Session(), mission, PRINCIPAL)
            before = {d: states[d].mission_progress.value for d in scouts}
            await asyncio.sleep(5)
            held = all(states[d].mission_progress.value == before[d] for d in scouts)
            resumed = await missions.resume(_Session(), mission, PRINCIPAL)
            done(s, paused.all_ok and held and mission.state is MissionState.SEARCHING,
                 paused=[(r.drone_id, r.state) for r in paused.results], progress_held=held,
                 resumed=[(r.drone_id, r.requested, r.state) for r in resumed.results])

            # ArduPilot refuses to disarm an airborne vehicle (no force)
            s = scenario("ArduPilot refuses DISARM in flight")
            d3 = ids[-1]
            refusal = await manager.require_adapter(d3).disarm()
            done(s, refusal.acknowledged and not refusal.success,
                 result=(refusal.result_code, refusal.detail))

            s = scenario("search plans completed (progress = total)")
            ok = await _until(lambda: all((p := states[d].mission_progress.value) is not None
                                          and p.current == p.total for d in scouts), 300)
            done(s, ok, progress={d: str(states[d].mission_progress.value) for d in scouts})

            # 10: return all and land
            s = scenario("return-all (RTL) then landed and disarmed")
            home = await missions.rtl_all(_Session(), mission, PRINCIPAL)
            landed = await _until(lambda: all(states[d].armed.value is False
                                              and states[d].in_air.value is False
                                              for d in ids), 300)
            done(s, home.all_ok and landed,
                 rtl=[(r.drone_id, r.state, r.verified) for r in home.results], landed=landed)

            # 11-12, 14: second launch, lose one link, abort
            s = scenario("abort with one vehicle's link lost: others RTL, nothing mixed")
            mission2 = Mission(id=uuid.uuid4(), name="sitl-abort", state=MissionState.READY,
                               search_altitude_m=SEARCH_ALT_M, delivery_altitude_m=20.0,
                               max_duration_s=1200)
            await _until(lambda: all(states[d].health.value and states[d].health.value.armable
                                     for d in ids), 120)
            await missions.start(_Session(), mission2, PRINCIPAL)
            lost = scouts[-1]
            conn = manager.require_adapter(lost)._conn
            if conn is not None:
                conn.close()  # the GCS side of the link drops
            await _until(lambda: not states[lost].is_connected, 15)
            abort = await missions.abort(_Session(), mission2, PRINCIPAL, reason="sitl test")
            others = [d for d in ids if d != lost]
            others_ok = all(r.ok for r in abort.results if r.drone_id in others)
            lost_result = next((r for r in abort.results if r.drone_id == lost), None)
            isolated = all(states[d].identity and states[d].identity.system_id ==
                           next(x.system_id for x in drones if x.drone_id == d) for d in others)
            done(s, others_ok and isolated and (lost_result is None or not lost_result.ok
                                                or lost_result.verified),
                 mission_state=str(mission2.state),
                 results=[(r.drone_id, r.requested, r.state, r.verified, r.detail)
                          for r in abort.results])
            await _until(lambda: all(states[d].armed.value is False for d in others), 300)
        return _finish(evidence, out_dir)
    finally:
        await manager.stop()
        await bus.stop()


def _finish(evidence: dict[str, Any], out_dir: Path) -> int:
    evidence["finished_at"] = datetime.now(UTC).isoformat()
    scenarios = evidence["scenarios"]
    evidence["scenarios"] = [s.__dict__ for s in scenarios]
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"sitl_evidence_{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(evidence, indent=2, default=str), encoding="utf-8")
    failed = [s.name for s in scenarios if s.status != "PASS"]
    print(f"\n{len(scenarios) - len(failed)}/{len(scenarios)} scenarios passed. Evidence: {path}")
    for name in failed:
        print(f"  NOT PASSED: {name}")
    return 0 if not failed else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fleet", type=Path, default=ROOT / "config" / "fleet.sitl.yaml")
    parser.add_argument("--out", type=Path, default=ROOT / "run")
    parser.add_argument("--manifest", type=Path, required=True,
                        help="sitl_fleet.json printed by start_sitl_fleet.ps1")
    parser.add_argument("--trusted-executable", type=Path, required=True,
                        help="admin-approved ArduCopter.elf path")
    parser.add_argument("--trusted-sha256", required=True,
                        help="SHA-256 from verified build provenance")
    args = parser.parse_args()
    if len(args.trusted_sha256) != 64 or any(
        char not in "0123456789abcdefABCDEF" for char in args.trusted_sha256
    ):
        parser.error("--trusted-sha256 must contain exactly 64 hexadecimal characters")
    sys.exit(asyncio.run(run(args.fleet, args.out, args.manifest,
                             args.trusted_executable, args.trusted_sha256)))


if __name__ == "__main__":
    main()

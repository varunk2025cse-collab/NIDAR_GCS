"""Where the stage G tests get their aircraft (docs/STAGE_G_SITL_TEST_PLAN.md).

Default: the in-process protocol simulators of tests/mavlink_sim.py.
With ``RESCUESWARM_SITL_STAGE=G1``..``G4``: ArduPilot SITL, already started by
deploy/sitl/sitl_fleet.py for that approved stage. Then nothing in the SITL
safety gate is replaced, and tests of later stages are skipped.

Never a real aircraft: both ways refuse any endpoint that is not a simulator
on this machine.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from app.core.config import SITL_FLEET_PROFILES, ConnectionConfig, DroneConfig, FleetConfig
from app.core.energy import CalibrationRecord, EnergyModelConfig
from app.drone.command_policy import SITL_SCOPE
from tests.mavlink_sim import SimulatedArduCopter, allow_only_these_simulators
from tests.unit.test_ardupilot_fleet_sim import HOMES

STAGE = os.environ.get("RESCUESWARM_SITL_STAGE", "")
REAL_SITL = bool(STAGE)
SCENARIO = os.environ.get("RESCUESWARM_SITL_SCENARIO", "")
SETTINGS = Path(__file__).parents[2] / "deploy" / "sitl"


def needs_stage(stage: str) -> pytest.MarkDecorator:
    if STAGE not in ("", "G1", "G2", "G3", "G4"):
        raise pytest.UsageError(f"unknown test stage {STAGE!r}")
    return pytest.mark.skipif(REAL_SITL and STAGE < stage,
                              reason=f"stage {stage} is not approved for this run")


def needs_scenario(name: str) -> pytest.MarkDecorator:
    """The simulators must have been started with exactly this one ("" = none)."""
    return pytest.mark.skipif(REAL_SITL and name != SCENARIO,
                              reason=f"needs simulators started with scenario {name or 'none'!r}")


def one_flight_per_fleet() -> None:
    """Real SITL: each flight gets simulators just started, so nothing (an open
    gripper, a failsafe) is left over and each log holds one test."""
    if REAL_SITL:
        flown = Path(os.environ["CONNECTION__SITL_MANIFEST_FILE"]).parent / "flown"
        if flown.exists():
            pytest.fail("this fleet has already flown a test; start another run")
        flown.touch()


def file_settings(*, delivery: bool) -> dict[str, float]:
    """The values our own settings files give a simulated aircraft."""
    names = ["rescueswarm-sitl.parm"] + ["rescueswarm-sitl-delivery.parm"] * delivery
    out: dict[str, float] = {}
    for name in names:
        for line in (SETTINGS / name).read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                key, value = line.split()
                out[key] = float(value)
    return out


def synthetic_battery_model() -> EnergyModelConfig:
    """P7. SYNTHETIC: invented provenance, for simulated aircraft only. It lets
    the delivery rules run; it says nothing about a real battery and is never
    written to ``config/``."""
    return EnergyModelConfig(calibration=CalibrationRecord(
        calibrated=True, calibrated_on=date(2026, 12, 21), calibrated_by="SYNTHETIC test",
        airframe="SYNTHETIC", method="SYNTHETIC — SIMULATION ONLY", sample_count=1))


def fleet_config(sims: dict[str, SimulatedArduCopter] | None) -> FleetConfig:
    """One scout, two delivery aircraft: the approved "delivery" profile."""
    return FleetConfig(drones=[
        DroneConfig(drone_id=d, role=role, system_id=system_id, commands="sitl",
                    connection_endpoint=sims[d].endpoint if sims else endpoint,
                    payload_capacity_g=1000 if role == "DELIVERY" else None)
        for d, (system_id, role, endpoint) in SITL_FLEET_PROFILES["delivery"].items()])


def start_protocol_sims(monkeypatch: pytest.MonkeyPatch) -> dict[str, SimulatedArduCopter]:
    out = {f"D{i}": SimulatedArduCopter(i, home=HOMES[i], speed_mps=25.0) for i in (1, 2, 3)}
    for drone_id, sim in out.items():
        sim.params.update(file_settings(delivery=drone_id != "D1"))
        sim.start()
    allow_only_these_simulators(monkeypatch, out)
    return out


def connection_config(fast: ConnectionConfig) -> ConnectionConfig:
    """Real SITL: the application's own timing, and the launcher's evidence."""
    if not REAL_SITL:
        return fast
    return ConnectionConfig(
        sitl_manifest_file=os.environ["CONNECTION__SITL_MANIFEST_FILE"],
        sitl_executable_path=os.environ["CONNECTION__SITL_EXECUTABLE_PATH"],
        sitl_executable_sha256=os.environ["CONNECTION__SITL_EXECUTABLE_SHA256"])


def open_gate_for_simulators_only(commands: Any, manager: Any) -> None:
    """TEST-ONLY. The application refuses every flight command in this build.
    This lets them through only while *every* aircraft of the fleet is a
    confirmed simulator; otherwise the application's own refusal stands. One
    with no link now (a test cut it) must have been confirmed before."""
    refuse = commands.require_execution_authorization
    confirmed: set[str] = set()

    def look() -> bool:
        for drone_id in manager.states:
            link = manager.get(drone_id).adapter
            if link is None:
                if drone_id not in confirmed:
                    return False
            elif link.simulator_verified and link.command_scope == SITL_SCOPE:
                confirmed.add(drone_id)
            else:
                return False
        return bool(manager.states)

    look()

    def gate(command_type: Any, mission_id: Any) -> None:
        if not look():
            refuse(command_type, mission_id)

    commands.require_execution_authorization = gate


def keep_evidence(test: str, sent: list[tuple[str, str, bool]]) -> None:
    """Every message a test sent, beside the simulators' own logs."""
    name = "".join(c if c.isalnum() else "_" for c in test)
    (Path(os.environ["CONNECTION__SITL_MANIFEST_FILE"]).parent / f"sent-{name}.json").write_text(
        json.dumps(sent), encoding="utf-8")


def gripper_openings(drone_id: str) -> list[tuple[float, float, float]]:
    """From the simulator's own flight log: (lat, lon, height above home) at
    each time the gripper opened."""
    from pymavlink import DFReader

    run = Path(os.environ["CONNECTION__SITL_MANIFEST_FILE"]).parent / drone_id
    logs = sorted((run / "logs").glob("*.BIN"))
    if not logs:                               # it never armed
        return []
    log = DFReader.DFReader_binary(str(logs[-1]))
    home, last, out = None, None, []
    while (m := log.recv_match(type=["SIM", "EV"])) is not None:
        if m.get_type() == "SIM":
            home = m.Alt if home is None else home
            last = (m.Lat, m.Lng, m.Alt - home)
        elif m.Id == 47:                       # LogEvent::GRIPPER_RELEASE
            assert last is not None, "the simulator's position was not logged"
            out.append(last)
    return out

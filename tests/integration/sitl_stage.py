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
#: The approved fleet profile the simulators were started with (entry.sh).
FLEET = os.environ.get("RESCUESWARM_SITL_FLEET", "delivery")
SETTINGS = Path(__file__).parents[2] / "deploy" / "sitl"
#: Where deploy/sitl/sitl_fleet.py puts the pads: D1 at its default home, the
#: others north of it, 20 m apart (5 m with the "pads-5" scenario).
SITL_HOME = (11.0400, 77.0600, 900.0)
PAD_SPACING_DEG = {"": 0.00018, "pads-5": 0.000045, "pads-1.5": 0.0000135}
#: The G stages run in order (an approved G3 run may run G1-G3 tests). LQ
#: (Stage 1A, the launch area) stands alone: an LQ run runs LQ tests only.
G_STAGES = ("G1", "G2", "G3", "G4")


def needs_stage(stage: str) -> pytest.MarkDecorator:
    if STAGE not in ("", *G_STAGES, "LQ") or stage not in (*G_STAGES, "LQ"):
        raise pytest.UsageError(f"unknown test stage {STAGE!r} / {stage!r}")
    if not REAL_SITL:
        skip = False
    elif "LQ" in (STAGE, stage):
        skip = STAGE != stage
    else:
        skip = G_STAGES.index(STAGE) < G_STAGES.index(stage)
    return pytest.mark.skipif(skip, reason=f"stage {stage} is not approved for this run")


def needs_scenario(name: str) -> pytest.MarkDecorator:
    """The simulators must have been started with exactly this one ("" = none)."""
    return pytest.mark.skipif(REAL_SITL and name != SCENARIO,
                              reason=f"needs simulators started with scenario {name or 'none'!r}")


def needs_fleet(name: str) -> pytest.MarkDecorator:
    """The simulators must have been started with this fleet profile."""
    if name not in SITL_FLEET_PROFILES:
        raise pytest.UsageError(f"unknown fleet profile {name!r}")
    return pytest.mark.skipif(REAL_SITL and name != FLEET,
                              reason=f"needs simulators started with fleet {name!r}")


def sitl_pads(scenario: str = "") -> dict[int, tuple[float, float, float]]:
    """The pads of the SITL fleet, by system id."""
    spacing = PAD_SPACING_DEG[scenario]
    return {i: (SITL_HOME[0] + spacing * (i - 1), SITL_HOME[1], SITL_HOME[2])
            for i in (1, 2, 3)}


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


def fleet_config(sims: dict[str, SimulatedArduCopter] | None,
                 fleet: str = "delivery") -> FleetConfig:
    """An approved profile: "delivery" is one scout and two delivery aircraft,
    "search" two scouts and one delivery aircraft."""
    return FleetConfig(drones=[
        DroneConfig(drone_id=d, role=role, system_id=system_id, commands="sitl",
                    connection_endpoint=sims[d].endpoint if sims else endpoint,
                    payload_capacity_g=1000 if role == "DELIVERY" else None)
        for d, (system_id, role, endpoint) in SITL_FLEET_PROFILES[fleet].items()])


def start_protocol_sims(monkeypatch: pytest.MonkeyPatch, *, fleet: str = "delivery",
                        pads: str | None = None) -> dict[str, SimulatedArduCopter]:
    """``pads``: None for the spread-out homes of the protocol tests, or laid
    out as the SITL launcher does with that scenario ("" for its default)."""
    homes = HOMES if pads is None else sitl_pads(pads)
    roles = {d: str(role) for d, (_, role, _) in SITL_FLEET_PROFILES[fleet].items()}
    out = {f"D{i}": SimulatedArduCopter(i, home=homes[i], speed_mps=25.0) for i in (1, 2, 3)}
    for drone_id, sim in out.items():
        sim.params.update(file_settings(delivery=roles[drone_id] == "DELIVERY"))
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


def simulator_track(drone_id: str) -> list[tuple[float, float, float, float]]:
    """From the simulator's own flight log: (time s, lat, lon, height above
    home) of each of its true positions. The time is the simulated GPS time,
    the same clock for every aircraft of the fleet, so two tracks line up."""
    from statistics import median

    from pymavlink import DFReader

    run = Path(os.environ["CONNECTION__SITL_MANIFEST_FILE"]).parent / drone_id
    logs = sorted((run / "logs").glob("*.BIN"))
    if not logs:                               # it never armed
        return []
    log = DFReader.DFReader_binary(str(logs[-1]))
    offsets, raw, home = [], [], None
    while (m := log.recv_match(type=["SIM", "GPS"])) is not None:
        if m.get_type() == "GPS":
            if m.GWk:
                offsets.append(m.GWk * 604_800.0 + m.GMS / 1000.0 - m.TimeUS / 1e6)
        else:
            home = m.Alt if home is None else home
            raw.append((m.TimeUS / 1e6, m.Lat, m.Lng, m.Alt - home))
    assert offsets, f"no GPS time in {drone_id}'s log"
    offset = median(offsets)
    return [(t + offset, lat, lon, height) for t, lat, lon, height in raw]


def together(a: list[tuple[float, float, float, float]],
             b: list[tuple[float, float, float, float]],
             *, up_m: float = 0.5, within_s: float = 0.15) -> list[tuple[float, float]]:
    """(distance across m, height between m) at each moment both were in the
    air, pairing each position of ``a`` with ``b``'s nearest in time."""
    from bisect import bisect_left

    from app.core.geo import haversine_m

    times = [p[0] for p in b]
    out = []
    for t, lat, lon, height in a:
        i = bisect_left(times, t)
        near = [b[j] for j in (i - 1, i) if 0 <= j < len(b)]
        if not near or height <= up_m:
            continue
        other = min(near, key=lambda p: abs(p[0] - t))
        if abs(other[0] - t) <= within_s and other[3] > up_m:
            out.append((haversine_m(lat, lon, other[1], other[2]), abs(height - other[3])))
    return out

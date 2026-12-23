"""Start or stop the three-vehicle ArduPilot SITL fleet on Linux. SIMULATION ONLY.

The Linux counterpart of start_sitl_fleet.ps1, for the closed container in
deploy/sitl/container. It starts only the approved ``arducopter``, only where
loopback is the one network interface up, and writes the manifest the GCS's
safety gate checks once each process owns its expected port. If anything is
not as expected, whatever it started is stopped again. Stopping first proves
that every recorded process is still the one that was started.

``start`` does not return while the fleet runs: ArduPilot SITL exits as soon
as the program that started it has gone.

Each run needs the approved test stage (docs/STAGE_G_SITL_TEST_PLAN.md). This
program only records it: the approval is the operator's.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import SITL_FLEET_PROFILES, DroneRole
from app.drone import sitl_linux
from app.drone.sitl_guard import (
    _canonical_file,
    _FleetAttestation,
    _sha256,
    _VehicleAttestation,
    _verify_linux_process,
)

HERE = Path(__file__).resolve().parent
STAGES = ("G1", "G2", "G3", "G4", "LQ")    # LQ: Stage 1A, the shared launch area
#: A test's own simulator setup, and its stage: extra settings loaded last
#: (deploy/sitl/scenarios/<name>.parm), or pads closer together than usual.
SCENARIOS = {"wind-5": "G3", "wind-8": "G3", "pads-5": "G4", "pads-1.5": "LQ"}
LISTEN_TIMEOUT_S = 30.0
PAD_SPACING_DEG = 0.00018     # 20 m of latitude
#: Scenarios that only move the pads: degrees of latitude between them.
PAD_SCENARIOS = {"pads-5": 0.000045,     # 5 m
                 "pads-1.5": 0.0000135}  # 1.5 m: the NIDAR 3.7 m launch area

Arguments = Callable[[Path, int, str, list[Path]], list[str]]


class LauncherError(RuntimeError):
    pass


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise LauncherError(reason)


def approved_executable(executable: str, sha256: str) -> Path:
    path = _canonical_file(executable, "SITL executable")
    _require(str(path) == executable, "the executable's path is not canonical")
    _require(path.name == "arducopter", "unexpected simulator executable")
    _require(_sha256(path) == sha256.lower(), "SHA-256 differs from the approved digest")
    return path


def arducopter_arguments(executable: Path, system_id: int, home: str,
                         defaults: list[Path]) -> list[str]:
    return [str(executable), "--model", "+", "--speedup", "1",
            "--instance", str(system_id - 1), "--sysid", str(system_id), "--home", home,
            "--defaults", ",".join(str(p) for p in defaults)]


def start(*, executable: str, sha256: str, copter_parm: str, run_dir: str, fleet: str,
          stage: str, home: tuple[float, float, float], scenario: str = "",
          arguments: Arguments = arducopter_arguments,
          started: list[subprocess.Popen[bytes]] | None = None) -> Path:
    """Returns the manifest. ``started`` receives the processes, to hold()."""
    _require(stage in STAGES, "name the approved test stage, G1 to G4 or LQ")
    _require(not scenario or SCENARIOS.get(scenario) == stage,
             f"no scenario {scenario!r} for stage {stage}")
    sitl_linux.require_isolated_network()
    path = approved_executable(executable, sha256)
    profile = SITL_FLEET_PROFILES[fleet]
    base = [Path(copter_parm).resolve(), HERE / "rescueswarm-sitl.parm"]
    delivery = HERE / "rescueswarm-sitl-delivery.parm"
    spacing = PAD_SCENARIOS.get(scenario, PAD_SPACING_DEG)
    extra = ([HERE / "scenarios" / f"{scenario}.parm"]
             if scenario and scenario not in PAD_SCENARIOS else [])
    for file in (*base, delivery, *extra):
        _require(file.is_file(), f"missing settings file {file}")
    ports = {int(endpoint.rsplit(":", 1)[1]) for _, _, endpoint in profile.values()}
    busy = sorted(ports & {row[2] for row in sitl_linux.tcp_rows()
                           if row[0] == sitl_linux.LISTEN})
    _require(not busy, f"already listening: {busy}; nothing was started")
    run = Path(run_dir)
    run.mkdir(parents=True)       # a new folder each run; earlier evidence stays

    started = [] if started is None else started
    vehicles = []
    try:
        for drone_id, (system_id, role, endpoint) in profile.items():
            cwd = run / drone_id
            cwd.mkdir()
            where = f"{home[0] + spacing * (system_id - 1):.7f},{home[1]:.7f},{home[2]:g},0"
            defaults = [*base, *[delivery] * (role is DroneRole.DELIVERY), *extra]
            _require(_sha256(path) == sha256.lower(), "the executable changed")
            with (cwd / "sitl.log").open("wb") as log:
                process = subprocess.Popen(
                    arguments(path, system_id, where, defaults), cwd=cwd, stdout=log,
                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/bin"}, start_new_session=True)
            started.append(process)
            port = int(endpoint.rsplit(":", 1)[1])
            _wait_for_listener(process, port, drone_id)
            identity = sitl_linux.process_identity(process.pid)
            vehicles.append({
                "drone_id": drone_id, "role": str(role), "system_id": system_id,
                "component_id": 1, "instance": system_id - 1, "endpoint": endpoint,
                "pid": process.pid, "process_path": identity.path,
                "process_started_at": identity.started_at.isoformat(),
                "process_start_ticks": identity.start_ticks})
        text = json.dumps({
            "version": 1, "kind": "ArduPilot SITL", "created_at": datetime.now(UTC).isoformat(),
            "executable": str(path), "executable_sha256": sha256.lower(), "gcs_system_id": 245,
            "vehicles": vehicles}, indent=2)
        # The GCS's own reader and checks must accept it before it is written.
        for vehicle in _FleetAttestation.model_validate_json(text).vehicles:
            _verify_linux_process(vehicle, path)
        (run / "stage.txt").write_text(f"{stage}\nscenario: {scenario or 'none'}\n")
        manifest = run / "sitl_fleet.json"
        partial = manifest.with_suffix(".partial")
        partial.write_text(text)
        partial.rename(manifest)
        return manifest
    except BaseException:
        for process in started:
            process.kill()
        for process in started:
            process.wait(10)
        raise


def hold(processes: list[subprocess.Popen[bytes]]) -> list[int | None]:
    """Stay as the simulators' parent until they end. When one has ended the
    others follow: a fleet with a member missing is not the approved one."""
    try:
        while all(p.poll() is None for p in processes):
            time.sleep(0.2)
        deadline = time.monotonic() + 6.0      # a normal stop ends them together
        while time.monotonic() < deadline and any(p.poll() is None for p in processes):
            time.sleep(0.1)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(10)
    return [p.returncode for p in processes]


def _wait_for_listener(process: subprocess.Popen[bytes], port: int, drone_id: str) -> None:
    deadline = time.monotonic() + LISTEN_TIMEOUT_S
    while time.monotonic() < deadline:
        _require(process.poll() is None, f"{drone_id} exited with code {process.returncode}")
        owners = {row[5] for row in sitl_linux.tcp_rows()
                  if row[0] == sitl_linux.LISTEN and row[2] == port}
        if owners:
            _require(owners == {process.pid}, f"port {port} belongs to another process")
            return
        time.sleep(0.1)
    raise LauncherError(f"{drone_id} did not listen on port {port}")


def stop(*, run_dir: str, executable: str, sha256: str) -> None:
    path = approved_executable(executable, sha256)
    text = (Path(run_dir) / "sitl_fleet.json").read_text()
    manifest = _FleetAttestation.model_validate_json(text)
    _require(manifest.executable == str(path) and manifest.executable_sha256 == sha256.lower(),
             "the manifest names another executable; nothing was stopped")
    # A pidfd stays with one process, so what is checked is what is stopped.
    handles: list[tuple[_VehicleAttestation, int]] = []
    try:
        for vehicle in manifest.vehicles:
            handles.append((vehicle, os.pidfd_open(vehicle.pid)))
            _verify_linux_process(vehicle, path)
        for _, handle in handles:
            signal.pidfd_send_signal(handle, signal.SIGTERM)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and any(_running(v) for v, _ in handles):
            time.sleep(0.1)
        for vehicle, handle in handles:
            if _running(vehicle):
                signal.pidfd_send_signal(handle, signal.SIGKILL)
        time.sleep(0.5)
        _require(not any(_running(v) for v, _ in handles), "a simulator did not stop")
    finally:
        for _, handle in handles:
            os.close(handle)


def _running(vehicle: _VehicleAttestation) -> bool:
    try:
        return (sitl_linux.process_identity(vehicle.pid).start_ticks
                == vehicle.process_start_ticks)
    except PermissionError:       # gone, or only waiting to be collected
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("start", "stop"))
    parser.add_argument("--executable", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--copter-parm")
    parser.add_argument("--fleet", choices=sorted(SITL_FLEET_PROFILES), default="search")
    parser.add_argument("--approved-stage", choices=STAGES)
    # From the environment, so that the container's entry point need not know it.
    parser.add_argument("--scenario", default=os.environ.get("RESCUESWARM_SITL_SCENARIO", ""))
    parser.add_argument("--home", type=float, nargs=3, metavar=("LAT", "LON", "ALT"),
                        default=(11.0400, 77.0600, 900.0))
    a = parser.parse_args()
    try:
        if a.command == "stop":
            stop(run_dir=a.run_dir, executable=a.executable, sha256=a.sha256)
            print("stopped the fleet")
        else:
            _require(a.copter_parm and a.approved_stage,
                     "start needs --copter-parm and --approved-stage")
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
            processes: list[subprocess.Popen[bytes]] = []
            print(start(executable=a.executable, sha256=a.sha256, copter_parm=a.copter_parm,
                        run_dir=a.run_dir, fleet=a.fleet, stage=a.approved_stage,
                        scenario=a.scenario,
                        home=tuple(a.home), started=processes), flush=True)
            print(f"the fleet has ended; exit codes {hold(processes)}")
    except (LauncherError, OSError, ValueError) as exc:   # PermissionError is an OSError
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The Linux side of the SITL gate, and the Linux launcher (plan P2, P4).

The parsing tests run anywhere. The rest run on Linux against real processes
and real sockets, in the closed container (deploy/sitl/container): the
"simulator" is a copy of the Python interpreter named ``arducopter`` that only
listens on a port. ArduPilot is not started.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import SITL_FLEET_PROFILES, ConnectionConfig, DroneConfig, FleetConfig
from app.core.config import validate_sitl_fleet as validate_fleet
from app.drone import sitl_guard, sitl_linux

ROOT = Path(__file__).parents[2]


def _fleet(profile: str) -> list[DroneConfig]:
    return [DroneConfig(drone_id=d, role=role, system_id=sid, commands="sitl",
                        connection_endpoint=endpoint)
            for d, (sid, role, endpoint) in SITL_FLEET_PROFILES[profile].items()]


# -- anywhere ---------------------------------------------------------------
def test_stat_line_with_brackets_and_spaces_in_the_name() -> None:
    line = "77 (a) b (c) S 1 77 77 0 -1 4 0 0 0 0 0 0 0 0 20 0 1 0 987654 1 2 3"
    assert sitl_linux.parse_stat(line) == ("S", 987654)


def test_tcp_table_rows() -> None:
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt uid\n"
    tail = "00000000:00000000 00:00000000 00000000  1000        0 {} 1 0 100 0 0 10 0\n"
    v4 = (header + "   0: 0100007F:1680 00000000:0000 0A " + tail.format(11)
          + "   1: 0100007F:1680 0100007F:D431 01 " + tail.format(12)
          + "   2: 0100007F:1680 0100007F:D432 06 " + tail.format(0))   # TIME_WAIT: dropped
    if sys.byteorder == "little":
        assert sitl_linux.parse_tcp_table(v4) == [
            (sitl_linux.LISTEN, "127.0.0.1", 5760, "0.0.0.0", 0, 11),
            (sitl_linux.ESTABLISHED, "127.0.0.1", 5760, "127.0.0.1", 54321, 12)]
    any6 = header + f"   0: {'0' * 32}:1680 {'0' * 32}:0000 0A " + tail.format(13)
    assert sitl_linux.parse_tcp_table(any6)[0][1:3] == ("::", 5760)


@pytest.mark.parametrize("profile", sorted(SITL_FLEET_PROFILES))
def test_each_approved_fleet_is_accepted(profile: str) -> None:
    validate_fleet(FleetConfig(drones=_fleet(profile)))


@pytest.mark.parametrize("roles", [
    ("DELIVERY", "SCOUT", "DELIVERY"), ("SCOUT", "SCOUT", "SCOUT"),
    ("SCOUT", "DELIVERY", "SCOUT"), ("DELIVERY", "DELIVERY", "DELIVERY")])
def test_any_other_mix_of_roles_is_refused(roles: tuple[str, ...]) -> None:
    drones = [d.model_copy(update={"role": r}) for d, r in
              zip(_fleet("search"), roles, strict=True)]
    with pytest.raises(ValueError, match="approved SITL identity"):
        validate_fleet(SimpleNamespace(drones=drones))  # type: ignore[arg-type]


# -- Linux, real processes --------------------------------------------------
linux = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux (SITL container)")

LISTENER = """
import os, socket, sys, threading, time
def end_with_parent(parent=os.getppid()):      # as ArduPilot SITL does
    while os.getppid() == parent: time.sleep(0.05)
    os._exit(1)
threading.Thread(target=end_with_parent, daemon=True).start()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", int(sys.argv[1]))); s.listen()
held = []
while True: held.append(s.accept())
"""


@pytest.fixture
def launcher():
    spec = importlib.util.spec_from_file_location("sitl_fleet",
                                                  ROOT / "deploy" / "sitl" / "sitl_fleet.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def stand_in():
    """A real program named arducopter, on a file system that can execute it."""
    base = Path(os.environ.get("SITL_TEST_EXEC_DIR", "/exec"))
    if not os.access(base, os.W_OK):
        pytest.fail(f"{base} is not writable: run this in the SITL container")
    folder = base / f"t{time.monotonic_ns()}"
    folder.mkdir()
    program = folder / "arducopter"
    shutil.copy(Path(sys.executable).resolve(), program)
    program.chmod(0o500)
    (folder / "copter.parm").write_text("BATT_MONITOR 4\n")
    yield program
    shutil.rmtree(folder)


def _listen(executable, system_id, _home, _defaults, port=None):
    return [str(executable), "-S", "-c", LISTENER, str(port or 5750 + 10 * system_id)]


@pytest.fixture
def run(launcher, stand_in, tmp_path):
    digest = hashlib.sha256(stand_in.read_bytes()).hexdigest()
    runs = []

    def go(*, sha256=digest, stage="G1", fleet="search", arguments=_listen, scenario=""):
        folder = tmp_path / f"run{len(runs)}"
        runs.append(folder)
        manifest = launcher.start(
            executable=str(stand_in), sha256=sha256, copter_parm=str(stand_in.parent
                                                                     / "copter.parm"),
            run_dir=str(folder), fleet=fleet, stage=stage, home=(11.04, 77.06, 900.0),
            arguments=arguments, scenario=scenario)
        return manifest, ConnectionConfig(sitl_manifest_file=str(manifest),
                                          sitl_executable_path=str(stand_in),
                                          sitl_executable_sha256=digest)

    go.stop = lambda i=-1: launcher.stop(run_dir=str(runs[i]), executable=str(stand_in),
                                         sha256=digest)
    yield go
    for i, folder in enumerate(runs):
        if (folder / "sitl_fleet.json").exists():
            try:
                go.stop(i)
            except (PermissionError, OSError):
                pass      # already stopped, or its manifest was changed by the test
    for pid in _stand_ins(stand_in):
        os.kill(pid, 9)


def _stand_ins(program):
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if os.readlink(entry / "exe") == str(program):
                    found.append(int(entry.name))
            except OSError:
                pass
    return found


@linux
@pytest.mark.parametrize("profile", sorted(SITL_FLEET_PROFILES))
def test_a_started_fleet_passes_the_gate_and_stops(run, stand_in, profile) -> None:
    manifest, config = run(fleet=profile)
    for drone in _fleet(profile):
        vehicle = sitl_guard.validate_sitl_process(drone, config)
        client = socket.create_connection(("127.0.0.1", 5750 + 10 * drone.system_id))
        try:
            sitl_guard.validate_sitl_socket_owner(SimpleNamespace(port=client), drone, vehicle)
            other = vehicle.model_copy(update={"pid": os.getpid()})
            with pytest.raises(PermissionError, match="not owned"):
                sitl_guard.validate_sitl_socket_owner(SimpleNamespace(port=client), drone, other)
        finally:
            client.close()
    run.stop()
    assert not _stand_ins(stand_in)
    with pytest.raises(PermissionError):   # the manifest is stale now
        sitl_guard.validate_sitl_process(_fleet(profile)[0], config)


HOLDER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("sitl_fleet", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
listener = open(sys.argv[5]).read()
args = lambda exe, i, home, defaults: [str(exe), "-S", "-c", listener, str(5750 + 10 * i)]
processes = []
m.start(executable=sys.argv[2], sha256=sys.argv[3], copter_parm=sys.argv[5], run_dir=sys.argv[4],
        fleet="search", stage="G1", home=(11.04, 77.06, 900.0), arguments=args, started=processes)
m.hold(processes)
"""


@linux
@pytest.mark.parametrize("ending", ["stop", "one dies", "launcher dies"])
def test_the_fleet_lives_as_long_as_its_launcher(launcher, stand_in, tmp_path, ending) -> None:
    digest = hashlib.sha256(stand_in.read_bytes()).hexdigest()
    script = tmp_path / "listener.py"
    script.write_text(LISTENER)
    folder = tmp_path / "run"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(ROOT / "deploy" / "sitl" / "sitl_fleet.py"),
         str(stand_in), digest, str(folder), str(script)], env={**os.environ,
                                                               "PYTHONPATH": str(ROOT)})
    try:
        manifest = folder / "sitl_fleet.json"
        deadline = time.monotonic() + 30
        while not manifest.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(1.0)
        config = ConnectionConfig(sitl_manifest_file=str(manifest),
                                  sitl_executable_path=str(stand_in),
                                  sitl_executable_sha256=digest)
        vehicle = sitl_guard.validate_sitl_process(_fleet("search")[0], config)
        if ending == "stop":
            launcher.stop(run_dir=str(folder), executable=str(stand_in), sha256=digest)
        elif ending == "one dies":
            os.kill(vehicle.pid, 9)
        else:
            holder.kill()
        holder.wait(15)
        time.sleep(0.5)
        assert not _stand_ins(stand_in)
    finally:
        holder.kill()
        holder.wait()
        for pid in _stand_ins(stand_in):
            os.kill(pid, 9)


@linux
def test_the_fleet_that_was_started_must_be_the_fleet_configured(run) -> None:
    _, config = run(fleet="search")
    with pytest.raises(PermissionError, match="was started as SCOUT"):
        sitl_guard.validate_sitl_process(_fleet("delivery")[1], config)


@linux
@pytest.mark.parametrize("change,reason", [
    (lambda v: v.update(process_start_ticks=v["process_start_ticks"] - 1), "PID reuse"),
    (lambda v: v.update(process_start_ticks=None), "no start ticks"),
    (lambda v: v.update(process_started_at="2020-01-01T00:00:00+00:00"), "PID reuse"),
    (lambda v: v.update(pid=os.getpid()), "differs from the approved executable"),
    (lambda v: v.update(pid=4_000_000), "cannot identify process"),
])
def test_a_stale_or_edited_manifest_is_refused(run, change, reason) -> None:
    manifest, config = run()
    data = json.loads(manifest.read_text())
    change(data["vehicles"][0])
    manifest.write_text(json.dumps(data))
    with pytest.raises(PermissionError, match=reason):
        sitl_guard.validate_sitl_process(_fleet("search")[0], config)


@linux
def test_a_port_held_by_someone_else_is_refused_and_nothing_is_left(run, launcher,
                                                                    stand_in) -> None:
    with socket.socket() as mine:
        mine.bind(("127.0.0.1", 5770))
        mine.listen()
        with pytest.raises(launcher.LauncherError, match="already listening"):
            run()
        assert not _stand_ins(stand_in)


@linux
def test_two_programs_on_one_port_are_refused(run) -> None:
    _, config = run()
    rows = sitl_linux.tcp_rows()
    [row] = [r for r in rows if r[0] == sitl_linux.LISTEN and r[2] == 5760]
    assert row[5] != os.getpid() and row[1] == "0.0.0.0"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sitl_linux, "tcp_rows", lambda: [*rows, (*row[:5], os.getpid())])
        with pytest.raises(PermissionError, match="does not own"):
            sitl_guard.validate_sitl_process(_fleet("search")[0], config)


@linux
def test_failures_while_starting_stop_everything(run, launcher, stand_in) -> None:
    def third_dies(executable, system_id, home, defaults):
        if system_id == 3:
            return [str(executable), "-S", "-c", "raise SystemExit(3)"]
        return _listen(executable, system_id, home, defaults)

    with pytest.raises(launcher.LauncherError, match="D3 exited with code 3"):
        run(arguments=third_dies)
    assert not _stand_ins(stand_in)


@linux
def test_a_wind_scenario_is_loaded_last_by_every_aircraft_of_its_stage(run, launcher,
                                                                       stand_in) -> None:
    loaded = []

    def listen(executable, system_id, home, defaults):
        loaded.append([p.name for p in defaults])
        return _listen(executable, system_id, home, defaults)

    manifest, _ = run(stage="G3", fleet="delivery", scenario="wind-8", arguments=listen)
    assert [names[-1] for names in loaded] == ["wind-8.parm"] * 3
    assert (manifest.parent / "stage.txt").read_text() == "G3\nscenario: wind-8\n"
    run.stop()
    for stage, scenario in (("G2", "wind-8"), ("G3", "../rescueswarm-sitl")):
        with pytest.raises(launcher.LauncherError, match="no scenario"):
            run(stage=stage, scenario=scenario)
    assert not _stand_ins(stand_in)


@linux
def test_the_pads_scenario_moves_the_pads_5_m_apart_and_loads_no_settings(run, launcher,
                                                                         stand_in) -> None:
    seen = []

    def listen(executable, system_id, home, defaults):
        seen.append((home, [p.name for p in defaults]))
        return _listen(executable, system_id, home, defaults)

    manifest, _ = run(stage="G4", fleet="delivery", scenario="pads-5", arguments=listen)
    lats = [float(home.split(",")[0]) for home, _ in seen]
    assert [round((b - a) * 111_195, 2) for a, b in zip(lats, lats[1:])] == [5.0, 5.0]
    assert all("pads-5.parm" not in names for _, names in seen)
    assert (manifest.parent / "stage.txt").read_text() == "G4\nscenario: pads-5\n"
    run.stop()
    with pytest.raises(launcher.LauncherError, match="no scenario"):
        run(stage="G3", scenario="pads-5")
    assert not _stand_ins(stand_in)


@linux
def test_the_lq_scenario_puts_the_pads_1_5_m_apart_for_stage_lq_only(run, launcher,
                                                                    stand_in) -> None:
    """Stage 1A: the three pads inside the NIDAR 3.7 m launch area."""
    seen = []

    def listen(executable, system_id, home, defaults):
        seen.append((home, [p.name for p in defaults]))
        return _listen(executable, system_id, home, defaults)

    manifest, _ = run(stage="LQ", fleet="search", scenario="pads-1.5", arguments=listen)
    lats = [float(home.split(",")[0]) for home, _ in seen]
    assert [round((b - a) * 111_195, 1) for a, b in zip(lats, lats[1:], strict=False)] == [1.5, 1.5]
    assert all("pads-1.5.parm" not in names for _, names in seen)
    assert (manifest.parent / "stage.txt").read_text() == "LQ\nscenario: pads-1.5\n"
    run.stop()
    for stage in ("G3", "G4"):
        with pytest.raises(launcher.LauncherError, match="no scenario"):
            run(stage=stage, scenario="pads-1.5")
    assert not _stand_ins(stand_in)


def test_scenarios_change_nothing_but_the_simulated_wind() -> None:
    files = sorted((Path(__file__).parents[2] / "deploy/sitl/scenarios").glob("*.parm"))
    assert [f.stem for f in files] == ["wind-5", "wind-8"]
    for f in files:
        lines = [x for x in f.read_text(encoding="utf-8").splitlines()
                 if x.strip() and not x.startswith("#")]
        assert lines and all(x.startswith("SIM_WIND_") for x in lines)


@linux
def test_wrong_program_no_stage_and_open_network_start_nothing(run, launcher, stand_in,
                                                               monkeypatch) -> None:
    with pytest.raises(launcher.LauncherError, match="SHA-256"):
        run(sha256="0" * 64)
    with pytest.raises(launcher.LauncherError, match="approved test stage"):
        run(stage="")

    def open_network():
        raise PermissionError("SITL on Linux needs a machine with no network but loopback")

    monkeypatch.setattr(sitl_linux, "require_isolated_network", open_network)
    with pytest.raises(PermissionError, match="no network but loopback"):
        run()
    assert not _stand_ins(stand_in)


@linux
def test_stopping_refuses_a_process_it_did_not_start(run, stand_in) -> None:
    manifest, _ = run()
    data = json.loads(manifest.read_text())
    data["vehicles"][2]["process_start_ticks"] += 1
    manifest.write_text(json.dumps(data))
    with pytest.raises(PermissionError, match="PID reuse"):
        run.stop()
    assert len(_stand_ins(stand_in)) == 3, "none was stopped"


@linux
def test_the_wall_clock_may_move_a_little_but_the_ticks_may_not(run) -> None:
    _, config = run()
    vehicle = sitl_guard.validate_sitl_process(_fleet("search")[0], config)
    moved = vehicle.model_copy(update={
        "process_started_at": vehicle.process_started_at + timedelta(seconds=2)})
    sitl_guard._verify_linux_process(moved, Path(config.sitl_executable_path))

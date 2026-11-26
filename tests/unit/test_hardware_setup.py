"""USB/serial hardware setup: ports, config, link states, bench tools, launcher.

SOFTWARE TESTS ONLY. Serial ports, pyserial and the MAVLink probe are mocked;
aircraft are FakeDroneAdapters. Nothing here is PX4 hardware validation.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import ConnectionConfig, DroneConfig, DroneRole, FleetConfig, Settings
from app.drone import serial_ports
from app.drone.connection import DroneConnection
from app.drone.identity import ProbeResult
from app.drone.serial_ports import PortProblem, SerialPortError
from app.drone.types import VehicleIdentity

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# serial endpoint parsing and port checks (pyserial mocked)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("endpoint", "device", "baud"),
    [("serial://COM3:57600", "COM3", 57600), ("serial://com12:115200", "com12", 115200),
     ("serial:///dev/ttyACM0:57600", "/dev/ttyACM0", 57600), ("serial://COM4", "COM4", None)],
)
def test_parse_serial_endpoint(endpoint: str, device: str, baud: int | None) -> None:
    parsed = serial_ports.parse_serial_endpoint(endpoint)
    assert parsed is not None and (parsed.device, parsed.baud) == (device, baud)


def test_non_serial_endpoints_are_not_ports() -> None:
    assert serial_ports.parse_serial_endpoint("udpin://0.0.0.0:14541") is None


@pytest.mark.parametrize(
    ("message", "problem"),
    [("could not open port 'COM3': PermissionError(13, 'Access is denied.', None, 5)",
      PortProblem.BUSY),
     ("could not open port 'COM9': FileNotFoundError(2, 'The system cannot find the file "
      "specified.', None, 2)", PortProblem.NOT_FOUND),
     ("something odd", PortProblem.OPEN_FAILED)],
)
def test_open_errors_are_explained(message: str, problem: PortProblem) -> None:
    err = serial_ports.explain_open_error("COM3", OSError(message))
    assert err.problem is problem
    if problem is PortProblem.BUSY:
        assert "QGroundControl" in str(err)


def _fake_ports(monkeypatch: pytest.MonkeyPatch, devices: list[tuple[str, int | None]]) -> None:
    import serial.tools.list_ports as lp

    monkeypatch.setattr(lp, "comports", lambda: [
        SimpleNamespace(device=d, description=f"desc {d}", hwid="USB", vid=vid, pid=0x0011,
                        manufacturer=None, serial_number=None) for d, vid in devices
    ])


def test_list_ports_labels_but_never_selects(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ports(monkeypatch, [("COM5", 0x10C4), ("COM3", 0x26AC)])
    ports = serial_ports.list_ports()
    assert [p.device for p in ports] == ["COM3", "COM5"]
    assert "Pixhawk" in ports[0].kind and "radio" in ports[1].kind


def test_check_port_missing_busy_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    import serial

    _fake_ports(monkeypatch, [("COM3", 0x26AC)])
    assert serial_ports.check_port("COM7").problem is PortProblem.NOT_FOUND

    def busy(*a: Any, **k: Any) -> Any:
        raise serial.SerialException("could not open port 'COM3': PermissionError(13, "
                                     "'Access is denied.', None, 5)")

    monkeypatch.setattr(serial, "Serial", busy)
    assert serial_ports.check_port("COM3").problem is PortProblem.BUSY

    closed: list[bool] = []
    monkeypatch.setattr(serial, "Serial",
                        lambda *a, **k: SimpleNamespace(close=lambda: closed.append(True)))
    assert serial_ports.check_port("COM3") is None and closed == [True]


def test_identity_probe_reports_busy_port(monkeypatch: pytest.MonkeyPatch) -> None:
    from pymavlink import mavutil

    from app.drone import identity

    def refuse(*a: Any, **k: Any) -> Any:
        raise OSError("could not open port 'COM3': PermissionError(13, 'Access is denied.')")

    monkeypatch.setattr(mavutil, "mavlink_connection", refuse)
    with pytest.raises(SerialPortError) as err:
        identity._probe_blocking("COM3,57600", 1.0, 1)
    assert err.value.problem is PortProblem.BUSY


# ---------------------------------------------------------------------------
# configuration: .env overrides, enabling, one aircraft per port
# ---------------------------------------------------------------------------
FLEET_YAML = """
drones:
  - {drone_id: D1, role: SCOUT, system_id: 1, connection_endpoint: "udpin://0.0.0.0:14541",
     mavsdk_server_port: 50051}
  - {drone_id: D2, role: SCOUT, system_id: 2, connection_endpoint: "udpin://0.0.0.0:14542",
     mavsdk_server_port: 50052}
  - {drone_id: D3, role: DELIVERY, system_id: 3, connection_endpoint: "udpin://0.0.0.0:14543",
     mavsdk_server_port: 50053}
"""


@pytest.fixture
def env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "fleet.yaml").write_text(FLEET_YAML, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for key in [k for k in __import__("os").environ if k.startswith("DRONE_")]:
        monkeypatch.delenv(key)
    return tmp_path


def _fleet(env_dir: Path, env: str) -> FleetConfig:
    (env_dir / ".env").write_text(env, encoding="utf-8")
    return Settings(fleet_config_file=str(env_dir / "fleet.yaml")).load_fleet()


def test_env_file_maps_d1_to_its_com_port_and_disables_others(env_dir: Path) -> None:
    fleet = _fleet(env_dir, "DRONE_D1_CONNECTION=serial://COM3:57600\n"
                            "DRONE_D2_ENABLED=false\nDRONE_D3_ENABLED=false\n")
    d1, d2, d3 = fleet.drones
    assert d1.connection_endpoint == "serial://COM3:57600" and d1.enabled
    assert (d2.enabled, d3.enabled) == (False, False)
    assert d1.system_id == 1  # identity still comes from fleet.yaml


def test_process_environment_wins_over_env_file(env_dir: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRONE_D1_CONNECTION", "serial://COM8:57600")
    fleet = _fleet(env_dir, "DRONE_D1_CONNECTION=serial://COM3:57600\n")
    assert fleet.drones[0].connection_endpoint == "serial://COM8:57600"


def test_two_aircraft_can_never_share_a_com_port(env_dir: Path) -> None:
    with pytest.raises(ValueError, match="share one port"):
        _fleet(env_dir, "DRONE_D1_CONNECTION=serial://COM3:57600\n"
                        "DRONE_D2_CONNECTION=serial://com3:115200\n")


def test_enabled_flag_must_be_a_boolean(env_dir: Path) -> None:
    with pytest.raises(ValueError, match="true or false"):
        _fleet(env_dir, "DRONE_D2_ENABLED=maybe\n")


# ---------------------------------------------------------------------------
# link states, as the operator sees them
# ---------------------------------------------------------------------------
def _connection(bus: Any, adapters: Any) -> DroneConnection:
    return DroneConnection(
        config=DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                           connection_endpoint="serial://COM3:57600", mavsdk_server_port=50051),
        connection_config=ConnectionConfig(require_identity_probe=True,
                                           fail_closed_on_identity=True,
                                           identity_probe_timeout_s=0.5, connect_timeout_s=2.0),
        telemetry_rates=__import__("app.core.config", fromlist=["x"]).TelemetryRatesConfig(),
        event_bus=bus,
        adapter_factory=adapters,
    )


def _probe(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> None:
    async def fake(*a: Any, **k: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr("app.drone.connection.probe_identity", fake)


@pytest.mark.parametrize(
    ("outcome", "problem", "identity_status"),
    [(SerialPortError(PortProblem.BUSY, "COM3", "COM3 busy: close QGroundControl"),
      "PORT_BUSY", "UNVERIFIED"),
     (SerialPortError(PortProblem.NOT_FOUND, "COM3", "COM3 does not exist"),
      "PORT_NOT_FOUND", "UNVERIFIED"),
     (None, "NO_HEARTBEAT", "UNVERIFIED"),
     (ProbeResult(VehicleIdentity(system_id=2, component_id=1), 3),
      "IDENTITY_REJECTED", "REJECTED")],
)
async def test_failed_links_say_why_and_never_show_connected(
    monkeypatch, bus, adapters, policy, outcome, problem, identity_status
) -> None:
    _probe(monkeypatch, outcome)
    conn = _connection(bus, adapters)
    assert await conn._establish() is False
    card = conn.state.card(policy)
    assert card["link_problem"] == problem
    assert card["connection_state"] == "ERROR" and card["online"] is False
    assert card["identity_status"] == identity_status
    assert card["endpoint"] == "serial://COM3:57600" and card["configured_system_id"] == 1
    assert card["battery_percent"] is None and card["altitude_relative_m"] is None


async def test_verified_link_reports_observed_identity(monkeypatch, bus, adapters, policy) -> None:
    _probe(monkeypatch, ProbeResult(VehicleIdentity(system_id=1, component_id=1,
                                                    autopilot="MAV_AUTOPILOT_ARDUPILOTMEGA"), 2))
    conn = _connection(bus, adapters)
    try:
        assert await conn._establish() is True
        card = conn.state.card(policy)
        assert card["connection_state"] == "CONNECTED" and card["link_problem"] is None
        assert card["identity_status"] == "VERIFIED" and card["observed_system_id"] == 1
    finally:
        await conn.stop()


def test_disabled_aircraft_are_listed_as_not_configured(
    connection_manager, fleet_config, settings
) -> None:
    from app.drone.manager import DroneConnectionManager
    from app.realtime.event_bus import EventBus
    from app.services.fleet_manager import FleetManager

    config = FleetConfig(drones=[d.model_copy(update={"enabled": d.drone_id == "D1"})
                                 for d in fleet_config.drones])
    manager = DroneConnectionManager(fleet_config=config, connection_config=settings.connection,
                                     telemetry_rates=settings.telemetry_rates,
                                     event_bus=EventBus())
    payload = FleetManager(manager, config, settings).fleet_payload()
    assert [c["drone_id"] for c in payload["drones"]] == ["D1"]
    assert [n["drone_id"] for n in payload["not_configured"]] == ["D2", "D3"]
    assert "DRONE_D2_ENABLED=true" in payload["not_configured"][0]["reason"]


# ---------------------------------------------------------------------------
# bench_env: configuration checks, init, port report
# ---------------------------------------------------------------------------
STRONG = "s" * 48
GOOD_ENV = (f"ENVIRONMENT=bench\nSECRET_KEY={STRONG}\nENABLE_DRONE_CONNECTIONS=true\n"
            "DATABASE_URL=postgresql+asyncpg://gcs:pw@localhost:5432/rescueswarm_bench\n"
            "DRONE_D1_CONNECTION=serial://COM3:57600\nDRONE_D2_ENABLED=false\n"
            "DRONE_D3_ENABLED=false\n")


@pytest.fixture
def bench(env_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from scripts import bench_env

    monkeypatch.setattr(bench_env, "ENV_FILE", env_dir / ".env")
    monkeypatch.setenv("FLEET_CONFIG_FILE", str(env_dir / "fleet.yaml"))
    return bench_env


@pytest.mark.parametrize(
    ("env", "expected"),
    [(GOOD_ENV.replace("bench\n", "development\n", 1), "ENVIRONMENT=development"),
     (GOOD_ENV.replace("rescueswarm_bench", "nidar_gcs"), "development database"),
     (GOOD_ENV.replace(STRONG, "CHANGE-ME-IN-PRODUCTION"), "SECRET_KEY"),
     (GOOD_ENV + "CONNECTION__REQUIRE_IDENTITY_PROBE=false\n", "IDENTITY_PROBE")],
)
def test_bench_check_refuses_unsafe_configuration(bench, env_dir, env, expected) -> None:
    (env_dir / ".env").write_text(env, encoding="utf-8")
    report = bench.Report()
    bench.check_configuration(report)
    assert any(expected in e for e in report.errors), report.errors


def test_bench_check_accepts_a_safe_configuration(bench, env_dir) -> None:
    (env_dir / ".env").write_text(GOOD_ENV, encoding="utf-8")
    report = bench.Report()
    settings = bench.check_configuration(report)
    bench.check_fleet(settings, report)
    assert report.passed, report.errors
    assert "pw" not in str(report.data["database_url"])
    assert any("hardware UID not pinned" in w for w in report.warnings)


def test_init_writes_secrets_without_printing_and_never_overwrites(bench, env_dir, capsys) -> None:
    url_file = env_dir / "db.txt"
    url_file.write_text("postgresql+asyncpg://gcs:pw@localhost:5432/rescueswarm_bench",
                        encoding="utf-8")
    args = SimpleNamespace(d1_port="com3", baud=57600, database_url_file=str(url_file))
    assert bench.cmd_init(args) == 0
    written = (env_dir / ".env").read_text(encoding="utf-8")
    secret = next(line.split("=", 1)[1] for line in written.splitlines()
                  if line.startswith("SECRET_KEY="))
    out = capsys.readouterr().out
    assert len(secret) >= 32 and secret not in out and "pw@" not in out
    assert "DRONE_D1_CONNECTION=serial://COM3:57600" in written
    assert "DRONE_D2_ENABLED=false" in written
    before = written
    assert bench.cmd_init(args) == 1
    assert (env_dir / ".env").read_text(encoding="utf-8") == before


def test_init_refuses_a_development_database(bench, env_dir) -> None:
    url_file = env_dir / "db.txt"
    url_file.write_text("postgresql+asyncpg://gcs:gcs@localhost:5432/nidar_gcs", encoding="utf-8")
    args = SimpleNamespace(d1_port="COM3", baud=57600, database_url_file=str(url_file))
    assert bench.cmd_init(args) == 1 and not (env_dir / ".env").exists()


def test_port_report(bench, monkeypatch) -> None:
    fleet = FleetConfig(drones=[
        DroneConfig(drone_id="D1", system_id=1, connection_endpoint="serial://COM3:57600"),
        DroneConfig(drone_id="D2", system_id=2, connection_endpoint="serial://COM4:57600"),
        DroneConfig(drone_id="D3", system_id=3, connection_endpoint="serial://COM5:57600",
                    enabled=False),
    ])
    _fake_ports(monkeypatch, [("COM3", 0x26AC), ("COM9", 0x0403)])
    report = bench.port_report(fleet, serial_ports.list_ports(), open_check=False)
    assert any(line.startswith("D1 -> COM3 found") for line in report.ok)
    assert any("D2 -> COM4: PORT NOT FOUND" in e for e in report.errors)
    assert any("COM9" in w and "will NOT be used" in w for w in report.warnings)
    assert not any("COM5" in line for line in report.ok + report.errors)  # D3 disabled


# ---------------------------------------------------------------------------
# hw_diagnose verdicts (no serial port involved)
# ---------------------------------------------------------------------------
def _listen(**kw: Any) -> Any:
    from scripts.hw_diagnose import Listen

    base = Listen(drone_id=kw.pop("drone_id", "D1"), device=kw.pop("device", "COM3"),
                  expected_system_id=kw.pop("expected", 1))
    for k, v in kw.items():
        setattr(base, k, v)
    base.duration_s = 10.0
    return base


def test_diagnose_verdicts() -> None:
    from scripts.hw_diagnose import judge

    ok, _, fail = judge([_listen(heartbeats={1: 10}, last_seen={"battery": 1, "gps": 1,
                                                                "position": 1, "attitude": 1})])
    assert not fail and any("system id 1 heard" in o for o in ok)
    assert any("NO MAVLink heartbeat" in f for f in judge([_listen()])[2])
    assert any("IDENTITY REJECTED" in f for f in judge([_listen(heartbeats={2: 9})])[2])
    assert any("not isolated" in f for f in judge([_listen(heartbeats={1: 9, 3: 4})])[2])
    both = judge([_listen(heartbeats={1: 9}),
                  _listen(drone_id="D2", device="COM4", expected=2, heartbeats={1: 9})])[2]
    assert any("heard on both D1 and D2" in f for f in both)
    _, warn, _ = judge([_listen(heartbeats={1: 9}, armed=True)])
    assert any("ARMED" in w for w in warn)


# ---------------------------------------------------------------------------
# one-click launcher: parses, and never commands an aircraft
# ---------------------------------------------------------------------------
LAUNCHERS = ["START_RESCUESWARM.ps1", "STOP_RESCUESWARM.ps1"]


@pytest.mark.parametrize("name", LAUNCHERS)
def test_launcher_never_sends_commands(name: str) -> None:
    text = (ROOT / name).read_text(encoding="utf-8-sig").lower()
    for forbidden in ("/arm", "/takeoff", "/land", "/rtl", "/goto", "/start", "/release",
                      "/upload", "-method post", "invoke-restmethod"):
        assert forbidden not in text, forbidden
    assert "password" not in text and "secret_key=" not in text


@pytest.mark.skipif(sys.platform != "win32" or shutil.which("powershell") is None,
                    reason="Windows PowerShell parser not available")
@pytest.mark.parametrize("name", LAUNCHERS)
def test_launcher_parses(name: str) -> None:
    script = (
        "$t=$null;$e=$null;[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{ROOT / name}',[ref]$t,[ref]$e)|Out-Null;$e.Count"
    )
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                         capture_output=True, text=True, timeout=60, check=True)
    assert out.stdout.strip() == "0", out.stdout + out.stderr


def test_windows_application_control_block_is_named() -> None:
    from app.drone.connection import classify_connect_failure

    problem, message = classify_connect_failure(
        OSError("[WinError 4551] An Application Control policy has blocked this file"))
    assert problem == "MAVSDK_BLOCKED" and "Smart App Control" in message
    assert classify_connect_failure(TimeoutError("no vehicle"))[0] == "CONNECT_FAILED"


async def test_replugged_port_is_retried_at_once(monkeypatch, bus, adapters) -> None:
    """After an unplug the backoff grows to 30 s; a replug must not wait it out."""
    from types import SimpleNamespace

    conn = _connection(bus, adapters)
    conn._running = True
    present: list[str] = []
    monkeypatch.setattr("app.drone.serial_ports.list_ports",
                        lambda: [SimpleNamespace(device=d) for d in present])
    import asyncio

    waiter = asyncio.create_task(conn._wait_for_port(30.0))
    await asyncio.sleep(1.2)
    assert not waiter.done()
    present.append("COM3")
    assert await asyncio.wait_for(waiter, 2.5) is True

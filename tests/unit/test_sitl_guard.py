"""Offline tests for the SITL profile and attestation gate.

Windows process/socket behavior is mocked here; these tests do not establish
equivalence to the real Windows process boundary and do not open connections.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import app.drone.sitl_guard as sitl_guard
from app.core.config import (
    ConnectionConfig,
    DroneConfig,
    DroneRole,
    FleetConfig,
    TelemetryRatesConfig,
    validate_sitl_fleet,
)
from app.drone.manager import DroneConnectionManager
from app.realtime.event_bus import EventBus


def _sitl_fleet() -> FleetConfig:
    path = Path(__file__).parents[2] / "config" / "fleet.sitl.yaml"
    return FleetConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _attested_fixture(tmp_path: Path) -> tuple[dict[str, Any], ConnectionConfig, DroneConfig]:
    # The approved program's name on the system the test runs on.
    executable = tmp_path / ("ArduCopter.elf" if os.name == "nt" else "arducopter")
    executable.write_bytes(b"offline unit fixture; not a trusted build")
    (tmp_path / "Other.elf").write_bytes(b"another offline fixture")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    now = datetime.now(UTC)
    endpoints = {"D1": 5760, "D2": 5770, "D3": 5780}
    vehicles = []
    for system_id in (1, 2, 3):
        drone_id = f"D{system_id}"
        vehicles.append({
            "drone_id": drone_id,
            "role": "DELIVERY" if system_id == 3 else "SCOUT",
            "system_id": system_id,
            "component_id": 1,
            "instance": system_id - 1,
            "endpoint": f"tcpout://127.0.0.1:{endpoints[drone_id]}",
            "pid": 1000 + system_id,
            "process_path": str(executable),
            "process_started_at": (now - timedelta(minutes=1)).isoformat(),
        })
    manifest = {
        "version": 1,
        "kind": "ArduPilot SITL",
        "created_at": now.isoformat(),
        "executable": str(executable),
        "executable_sha256": digest,
        "gcs_system_id": 245,
        "vehicles": vehicles,
    }
    manifest_file = tmp_path / "sitl_fleet.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    config = ConnectionConfig(
        sitl_manifest_file=str(manifest_file),
        sitl_executable_path=str(executable),
        sitl_executable_sha256=digest,
    )
    drone = _sitl_fleet().by_id("D1")
    assert drone is not None
    return manifest, config, drone


def _offline_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sitl_guard, "_verify_process", lambda *_: None)


def test_approved_sitl_fleet_has_exact_three_identities() -> None:
    validate_sitl_fleet(_sitl_fleet())


@pytest.mark.parametrize("mutate", ["missing", "extra", "override", "identity", "commands"])
def test_sitl_profile_rejects_incomplete_or_overridden_fleet(mutate: str) -> None:
    data = _sitl_fleet().model_dump()
    if mutate == "missing":
        data["drones"] = data["drones"][:2]
    elif mutate == "extra":
        data["drones"].append({"drone_id": "D4", "system_id": 4,
                               "connection_endpoint": "tcpout://127.0.0.1:5790",
                               "enabled": False})
    elif mutate == "override":
        data["drones"][0]["connection_endpoint"] = "serial://COM12:115200"
    elif mutate == "identity":
        data["drones"][1]["system_id"] = 1
    else:
        data["drones"][2]["commands"] = "disabled"
    with pytest.raises(ValueError):
        validate_sitl_fleet(FleetConfig.model_validate(data))


@pytest.mark.parametrize("field,value", [
    ("kind", "ArduPilot SITL-ish"),
    ("created_at", "not-a-timestamp"),
])
def test_manifest_rejects_kind_and_creation_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str,
) -> None:
    manifest, config, drone = _attested_fixture(tmp_path)
    _offline_processes(monkeypatch)
    manifest[field] = value
    Path(config.sitl_manifest_file).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PermissionError, match="invalid SITL manifest"):
        sitl_guard.validate_sitl_process(drone, config)


@pytest.mark.parametrize("mutate,reason", [
    (lambda m: m["vehicles"][0].update(role="DELIVERY"), "invalid SITL manifest"),
    (lambda m: m["vehicles"][0].update(component_id=42), "invalid SITL manifest"),
    (lambda m: m["vehicles"][1].update(pid=m["vehicles"][0]["pid"]), "invalid SITL manifest"),
    (lambda m: m["vehicles"][0].update(endpoint="tcpout://127.0.0.1:14550"),
     "invalid SITL manifest"),
    (lambda m: m["vehicles"][0].update(
        process_path=str(Path(m["executable"]).with_name("Other.elf"))),
     "process path differs"),
    (lambda m: m.update(executable_sha256="0" * 64), "SHA-256"),
    (lambda m: m.update(created_at=(datetime.now(UTC) + timedelta(days=1)).isoformat()),
     "invalid SITL manifest"),
    (lambda m: m["vehicles"].pop(), "invalid SITL manifest"),
])
def test_manifest_rejects_identity_and_integrity_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate: Any, reason: str,
) -> None:
    manifest, config, drone = _attested_fixture(tmp_path)
    _offline_processes(monkeypatch)
    mutate(manifest)
    Path(config.sitl_manifest_file).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PermissionError, match=reason):
        sitl_guard.validate_sitl_process(drone, config)


def test_manifest_rejects_unknown_schema_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, config, drone = _attested_fixture(tmp_path)
    _offline_processes(monkeypatch)
    manifest["untrusted_override"] = "serial://COM12"
    Path(config.sitl_manifest_file).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PermissionError, match="invalid SITL manifest"):
        sitl_guard.validate_sitl_process(drone, config)


def test_admin_approved_executable_is_required_and_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, config, drone = _attested_fixture(tmp_path)
    _offline_processes(monkeypatch)
    config.sitl_executable_sha256 = "f" * 64
    with pytest.raises(PermissionError, match="SHA-256"):
        sitl_guard.validate_sitl_process(drone, config)


@pytest.mark.parametrize("api", ["kernel32", "iphlpapi"])
def test_missing_windows_native_api_fails_closed(
    monkeypatch: pytest.MonkeyPatch, api: str,
) -> None:
    monkeypatch.setattr(sitl_guard.os, "name", "nt")
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("mock API unavailable")

    monkeypatch.setattr(sitl_guard.ctypes, "WinDLL", unavailable, raising=False)
    with pytest.raises(PermissionError, match="unavailable"):
        if api == "kernel32":
            sitl_guard._windows_process_identity(1234)
        else:
            sitl_guard._windows_tcp_rows()


@pytest.mark.parametrize("change", [
    "stale_pid", "pid_reuse", "missing_listener", "wrong_listener_owner", "public_listener",
])
def test_windows_process_and_listener_identity_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    manifest, config, _ = _attested_fixture(tmp_path)
    monkeypatch.setattr(sitl_guard.os, "name", "nt")
    vehicle = sitl_guard._FleetAttestation.model_validate_json(
        json.dumps(manifest)
    ).vehicles[0]
    started_at = vehicle.process_started_at.isoformat().replace("+00:00", "Z")
    observed = {
        "ProcessId": vehicle.pid,
        "ExecutablePath": str(Path(config.sitl_executable_path)),
        "ProcessStartedAt": started_at,
        "Listeners": [{
            "OwningProcess": vehicle.pid,
            "LocalAddress": "127.0.0.1",
            "LocalPort": 5760,
        }],
    }
    if change == "stale_pid":
        observed["ProcessId"] = vehicle.pid + 1
    elif change == "pid_reuse":
        observed["ProcessStartedAt"] = "2020-01-01T00:00:00Z"
    elif change == "missing_listener":
        observed["Listeners"] = []
    elif change == "wrong_listener_owner":
        observed["Listeners"][0]["OwningProcess"] = vehicle.pid + 1
    elif change == "public_listener":
        observed["Listeners"][0]["LocalAddress"] = "0.0.0.0"
    started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    if change == "stale_pid":
        def stale_pid(_pid: int) -> Any:
            raise PermissionError("stale pid")

        monkeypatch.setattr(sitl_guard, "_windows_process_identity", stale_pid)
    else:
        monkeypatch.setattr(
            sitl_guard, "_windows_process_identity",
            lambda _pid: (observed["ExecutablePath"],
                          started if change != "pid_reuse" else datetime(2020, 1, 1, tzinfo=UTC)),
        )
    listeners = [(2, "127.0.0.1", 5760, "0.0.0.0", 0, vehicle.pid)]
    if change == "missing_listener":
        listeners = []
    elif change == "wrong_listener_owner":
        listeners[0] = (*listeners[0][:5], vehicle.pid + 1)
    elif change == "public_listener":
        listeners[0] = (2, "0.0.0.0", 5760, "0.0.0.0", 0, vehicle.pid)
    monkeypatch.setattr(sitl_guard, "_windows_tcp_rows", lambda: listeners)
    with pytest.raises(PermissionError):
        sitl_guard._verify_windows_process(vehicle, Path(config.sitl_executable_path))


@pytest.mark.parametrize("owner", [1001, 1002])
def test_established_socket_must_belong_to_attested_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: int,
) -> None:
    manifest, config, drone = _attested_fixture(tmp_path)
    monkeypatch.setattr(sitl_guard.os, "name", "nt")
    vehicle = sitl_guard._FleetAttestation.model_validate_json(
        json.dumps(manifest)
    ).vehicles[0]

    class Socket:
        def getsockname(self) -> tuple[str, int]:
            return "127.0.0.1", 54321

        def getpeername(self) -> tuple[str, int]:
            return "127.0.0.1", 5760

    connection = SimpleNamespace(port=Socket())
    monkeypatch.setattr(sitl_guard, "_windows_tcp_rows", lambda: [
        (5, "127.0.0.1", 5760, "127.0.0.1", 54321, owner),
    ])
    if owner == vehicle.pid:
        assert sitl_guard.validate_sitl_socket_owner(connection, drone, vehicle) is None
    else:
        with pytest.raises(PermissionError, match="not owned"):
            sitl_guard.validate_sitl_socket_owner(connection, drone, vehicle)


def test_sitl_adapter_refuses_before_transport_without_trusted_manifest() -> None:
    drone = DroneConfig(
        drone_id="D1", role=DroneRole.SCOUT, system_id=1, autopilot="ARDUPILOT",
        link="pymavlink", commands="sitl", connection_endpoint="tcpout://127.0.0.1:5760",
    )
    adapter = __import__("app.drone.pymavlink_adapter", fromlist=["PymavlinkArduPilotAdapter"])
    instance = adapter.PymavlinkArduPilotAdapter(drone, ConnectionConfig())
    with pytest.raises(PermissionError, match="SITL safety gate"):
        import asyncio
        asyncio.run(instance.connect(0.1))
    assert instance._conn is None


def test_manager_rejects_direct_partial_sitl_fleet() -> None:
    fleet = FleetConfig(drones=[_sitl_fleet().drones[0]])
    with pytest.raises(ValueError, match="exactly D1, D2 and D3"):
        DroneConnectionManager(
            fleet,
            ConnectionConfig(),
            TelemetryRatesConfig(),
            EventBus(),
        )


def test_manager_revalidates_sitl_fleet_before_start() -> None:
    manager = DroneConnectionManager(
        _sitl_fleet(),
        ConnectionConfig(),
        TelemetryRatesConfig(),
        EventBus(),
    )
    manager._fleet_config = FleetConfig(drones=manager._fleet_config.drones[:2])
    import asyncio

    with pytest.raises(ValueError, match="exactly D1, D2 and D3"):
        asyncio.run(manager.start())
    assert manager._started is False


def test_receive_only_default_remains_disabled() -> None:
    assert ConnectionConfig().receive_only is False

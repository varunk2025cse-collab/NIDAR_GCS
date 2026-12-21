"""Fail-closed identity checks for the local ArduPilot SITL fleet.

The manifest is not a trust root: it is writable local data. Trust is anchored
to an administrator-approved executable path and SHA-256 digest supplied in
process configuration. The operating system's process and socket tables
(Windows; Linux in ``app.drone.sitl_linux``) are additional consistency
checks, not cryptographic authentication of a local process.
"""

from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import json
import os
import socket
import struct
import sys
import time
from ctypes import wintypes
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.config import (
    SITL_FLEET_ENDPOINTS,
    SITL_FLEET_PROFILES,
    ConnectionConfig,
    DroneConfig,
    sitl_profile_for,
)
from app.drone import sitl_linux


class _VehicleAttestation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    drone_id: Literal["D1", "D2", "D3"]
    role: Literal["SCOUT", "DELIVERY"]
    system_id: StrictInt
    component_id: StrictInt
    instance: StrictInt
    endpoint: str
    pid: StrictInt = Field(gt=0)
    process_path: str
    process_started_at: datetime
    #: Linux only, and required there: see ``sitl_linux.ProcessIdentity``.
    process_start_ticks: StrictInt | None = Field(default=None, ge=0)

    @field_validator("process_path", "endpoint")
    @classmethod
    def _nonempty_strings(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("manifest strings must be nonempty and trimmed")
        return value

    @field_validator("process_started_at")
    @classmethod
    def _aware_process_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("process_started_at must include a timezone")
        return value.astimezone(UTC)


class _FleetAttestation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    kind: Literal["ArduPilot SITL"]
    created_at: datetime
    executable: str
    executable_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    gcs_system_id: Literal[245]
    vehicles: list[_VehicleAttestation] = Field(min_length=3, max_length=3)

    @field_validator("created_at")
    @classmethod
    def _aware_creation_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must include a timezone")
        value = value.astimezone(UTC)
        if value > datetime.now(UTC) + timedelta(seconds=30):
            raise ValueError("created_at is in the future")
        return value

    @model_validator(mode="after")
    def _exact_fleet(self) -> _FleetAttestation:
        expected_ids = set(SITL_FLEET_ENDPOINTS)
        ids = [vehicle.drone_id for vehicle in self.vehicles]
        pids = [vehicle.pid for vehicle in self.vehicles]
        if set(ids) != expected_ids or len(ids) != len(expected_ids):
            raise ValueError("manifest must contain exactly D1, D2 and D3")
        if len(pids) != len(set(pids)):
            raise ValueError("manifest process IDs must be distinct")
        by_id = {vehicle.drone_id: vehicle for vehicle in self.vehicles}
        profile = sitl_profile_for({d: v.role for d, v in by_id.items()})
        for drone_id, (system_id, role, endpoint) in profile.items():
            vehicle = by_id[drone_id]
            if (vehicle.role != role or vehicle.system_id != system_id
                    or vehicle.component_id != 1 or vehicle.instance != system_id - 1
                    or vehicle.endpoint != endpoint):
                raise ValueError(f"manifest identity/endpoint mismatch for {drone_id}")
            if vehicle.process_started_at > self.created_at:
                raise ValueError(f"{drone_id} process start is later than manifest creation")
        return self


def _fail(reason: str) -> None:
    raise PermissionError(f"SITL safety gate refused connection: {reason}")


def _is_linux() -> bool:
    return os.name == "posix" and sys.platform == "linux"


def _is_simulator_name(path: Path) -> bool:
    if _is_linux():
        return path.name == "arducopter"
    return path.name.casefold() == "arducopter.elf"


def _canonical_file(value: str, label: str) -> Path:
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        _fail(f"{label} is not an existing canonical file ({exc.__class__.__name__})")
    if not path.is_file():
        _fail(f"{label} is not a regular file")
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as file:
            for block in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        _fail(f"cannot hash SITL executable ({exc.__class__.__name__})")
    return digest.hexdigest()


def _read_manifest(config: ConnectionConfig, expected_path: Path,
                   expected_hash: str) -> _FleetAttestation:
    if not config.sitl_manifest_file:
        _fail("CONNECTION__SITL_MANIFEST_FILE is not set")
    try:
        payload = Path(config.sitl_manifest_file).expanduser().read_text(
            encoding="utf-8-sig")
        manifest = _FleetAttestation.model_validate_json(payload)
    except (OSError, json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
        _fail(f"invalid SITL manifest ({exc.__class__.__name__})")
    try:
        manifest_path = Path(manifest.executable).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        _fail(f"manifest executable path is invalid ({exc.__class__.__name__})")
    if manifest_path != expected_path or not _is_simulator_name(manifest_path):
        _fail("manifest executable differs from the administrator-approved path")
    if manifest.executable_sha256 != expected_hash or _sha256(manifest_path) != expected_hash:
        _fail("SITL executable SHA-256 does not match the administrator-approved digest")
    return manifest


def _windows_process_identity(pid: int) -> tuple[str, datetime]:
    """Read image path and creation time from a Windows process handle.

    No shell executable or environment-provided SystemRoot path is involved.
    This is still a point-in-time identity observation, not image signing or
    cryptographic attestation.
    """
    if os.name != "nt":
        _fail("Windows process/socket verification is unavailable on this platform")
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        _fail("Windows kernel process APIs are unavailable")
    access = 0x0400 | 0x1000  # PROCESS_QUERY_INFORMATION | LIMITED_INFORMATION
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    process = kernel32.OpenProcess(access, False, pid)
    if not process:
        _fail("Windows could not open the recorded process for identity verification")
    try:
        size = wintypes.DWORD(32768)
        image = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(size)):
            _fail("Windows could not query the process image path")

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetProcessTimes(
            process, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            _fail("Windows could not query the process creation time")
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        started = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks // 10)
        return image.value, started
    finally:
        kernel32.CloseHandle(process)


def _windows_tcp_rows() -> list[tuple[int, str, int, str, int, int]]:
    """Return IPv4 (state, local address/port, peer address/port, PID) rows."""
    if os.name != "nt":
        _fail("Windows process/socket verification is unavailable on this platform")
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    except (AttributeError, OSError):
        _fail("Windows IP Helper TCP APIs are unavailable")
    iphlpapi.GetExtendedTcpTable.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
        wintypes.ULONG, ctypes.c_int, wintypes.ULONG,
    ]
    iphlpapi.GetExtendedTcpTable.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    # AF_INET=2, TCP_TABLE_OWNER_PID_ALL=5, ERROR_INSUFFICIENT_BUFFER=122.
    status = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)
    if status not in (0, 122) or size.value < 4:
        _fail("Windows could not query the owner-PID TCP table")
    buffer = ctypes.create_string_buffer(size.value)
    status = iphlpapi.GetExtendedTcpTable(
        buffer, ctypes.byref(size), False, 2, 5, 0,
    )
    if status != 0:
        _fail("Windows TCP table changed or could not be read")
    count = struct.unpack_from("<I", buffer.raw)[0]
    row_size = 24
    if count > (size.value - 4) // row_size:
        _fail("Windows returned a malformed owner-PID TCP table")
    rows = []
    for index in range(count):
        state, local_addr, local_port, remote_addr, remote_port, pid = struct.unpack_from(
            "<6I", buffer.raw, 4 + index * row_size,
        )
        rows.append((
            state, socket.inet_ntoa(struct.pack("<I", local_addr)),
            socket.ntohs(local_port & 0xFFFF),
            socket.inet_ntoa(struct.pack("<I", remote_addr)),
            socket.ntohs(remote_port & 0xFFFF), pid,
        ))
    return rows


def _verify_windows_process(vehicle: _VehicleAttestation, expected_path: Path) -> None:
    port = int(vehicle.endpoint.rsplit(":", 1)[1])
    try:
        actual_path, actual_started = _windows_process_identity(vehicle.pid)
        actual_canonical = Path(actual_path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        actual_canonical = None
    if actual_canonical != expected_path:
        _fail(f"process image for {vehicle.drone_id} differs from the approved executable")
    if actual_started != vehicle.process_started_at:
        _fail(f"PID reuse or start-time mismatch for {vehicle.drone_id}")
    listeners = [row for row in _windows_tcp_rows() if row[0] == 2 and row[2] == port]
    if (not listeners or any(row[5] != vehicle.pid or row[1] not in ("127.0.0.1", "::1")
                             for row in listeners)):
        _fail(f"{vehicle.drone_id} does not own the expected loopback listener")


def _verify_linux_process(vehicle: _VehicleAttestation, expected_path: Path) -> None:
    sitl_linux.require_isolated_network()
    port = int(vehicle.endpoint.rsplit(":", 1)[1])
    actual = sitl_linux.process_identity(vehicle.pid)
    if actual.path != str(expected_path):  # "<path> (deleted)" once replaced
        _fail(f"process image for {vehicle.drone_id} differs from the approved executable")
    if vehicle.process_start_ticks is None:
        _fail(f"the manifest has no start ticks for {vehicle.drone_id}")
    # The wall time tells two boots apart; it may move a little with the clock.
    if (actual.start_ticks != vehicle.process_start_ticks
            or abs(actual.started_at - vehicle.process_started_at) > timedelta(seconds=5)):
        _fail(f"PID reuse or start-time mismatch for {vehicle.drone_id}")
    listeners = [row for row in sitl_linux.tcp_rows()
                 if row[0] == sitl_linux.LISTEN and row[2] == port]
    # 0.0.0.0 is reachable from this machine only: the network check above.
    if (not listeners or any(row[5] != vehicle.pid or row[1] not in ("127.0.0.1", "0.0.0.0")
                             for row in listeners)):
        _fail(f"{vehicle.drone_id} does not own the expected loopback listener")


def _verify_process(vehicle: _VehicleAttestation, expected_path: Path) -> None:
    if _is_linux():
        _verify_linux_process(vehicle, expected_path)
    else:
        _verify_windows_process(vehicle, expected_path)


def validate_sitl_process(drone: DroneConfig,
                          config: ConnectionConfig) -> _VehicleAttestation:
    """Validate the approved executable and its process/listener manifest."""
    expected = SITL_FLEET_ENDPOINTS.get(drone.drone_id)
    if expected is None:
        _fail("vehicle identity is outside the approved D1/D2/D3 fleet")
    system_id, _, endpoint = expected  # the same in every approved profile
    roles = {profile[drone.drone_id][1] for profile in SITL_FLEET_PROFILES.values()}
    if (drone.enabled is not True or drone.system_id != system_id or drone.role not in roles
            or drone.component_id != 1 or drone.autopilot != "ARDUPILOT"
            or drone.link != "pymavlink" or drone.commands != "sitl"
            or drone.connection_endpoint.rstrip("/").casefold() != endpoint):
        _fail(f"{drone.drone_id} does not match the approved SITL vehicle profile")
    if config.gcs_system_id != 245:
        _fail("the approved SITL GCS system identity is 245")
    if not config.sitl_executable_path or not config.sitl_executable_sha256:
        _fail("administrator-approved SITL executable path and SHA-256 are required")
    trusted_hash = config.sitl_executable_sha256.casefold()
    if len(trusted_hash) != 64 or any(c not in "0123456789abcdef" for c in trusted_hash):
        _fail("trusted SITL SHA-256 must be 64 hexadecimal characters")
    if os.name != "nt" and not _is_linux():
        _fail("the verified SITL process gate supports Windows and Linux only")
    expected_path = _canonical_file(config.sitl_executable_path, "trusted SITL executable")
    if not _is_simulator_name(expected_path):
        _fail("trusted SITL executable must be ArduCopter.elf (Linux: arducopter)")
    manifest = _read_manifest(config, expected_path, trusted_hash)
    rows = {row.drone_id: row for row in manifest.vehicles}
    if rows[drone.drone_id].role != drone.role:
        _fail(f"{drone.drone_id} was started as {rows[drone.drone_id].role}, but the fleet "
              f"has it as {drone.role}")
    for row in manifest.vehicles:
        process_path = _canonical_file(row.process_path, f"{row.drone_id} process path")
        if process_path != expected_path:
            _fail(f"manifest process path differs for {row.drone_id}")
        _verify_process(row, expected_path)
    return rows[drone.drone_id]


def validate_sitl_socket_owner(connection: Any, drone: DroneConfig,
                               vehicle: _VehicleAttestation) -> None:
    """Bind the accepted TCP session to the expected simulator PID."""
    sock = getattr(connection, "port", None)
    if sock is None or not hasattr(sock, "getsockname") or not hasattr(sock, "getpeername"):
        _fail("pymavlink did not expose the established SITL TCP socket")
    try:
        client_ip, client_port = sock.getsockname()[:2]
        server_ip, server_port = sock.getpeername()[:2]
        client_address = ipaddress.ip_address(client_ip)
        server_address = ipaddress.ip_address(server_ip)
    except (OSError, ValueError, TypeError) as exc:
        _fail(f"cannot inspect established SITL socket ({exc.__class__.__name__})")
    expected_port = int(vehicle.endpoint.rsplit(":", 1)[1])
    if (not client_address.is_loopback or not server_address.is_loopback
            or server_ip != "127.0.0.1" or server_port != expected_port):
        _fail("established MAVLink socket does not match the approved loopback endpoint")
    expected_row = (sitl_linux.ESTABLISHED, server_address.compressed, server_port,
                    client_address.compressed, client_port, vehicle.pid)
    # Linux gives a new connection no owner until the simulator accepts it.
    deadline = time.monotonic() + (2.0 if _is_linux() else 0.0)
    while expected_row not in (sitl_linux.tcp_rows() if _is_linux() else _windows_tcp_rows()):
        if time.monotonic() < deadline:
            time.sleep(0.05)
            continue
        _fail(f"established SITL socket is not owned by the attested {drone.drone_id} process")

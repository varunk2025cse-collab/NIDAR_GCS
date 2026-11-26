"""Serial (USB / telemetry-radio) port discovery and checks.

Read-only helpers used by the connection layer, the startup script and the
hardware diagnostics. Nothing here writes to a port or selects one: a COM
port is only ever used because ``fleet.yaml`` / ``.env`` maps an aircraft to
it explicitly. Guessing which USB device is D1 is how a command for one
aircraft reaches another.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

#: MAVSDK serial form: serial://COM3:57600 (Windows) or serial:///dev/ttyACM0:57600
_SERIAL_RE = re.compile(r"^serial://(?P<device>.+?)(?::(?P<baud>\d+))?$", re.IGNORECASE)

#: USB vendor ids commonly seen on flight controllers. Informational only:
#: it labels a port in the listing, it never selects one.
_AUTOPILOT_VIDS = {
    0x26AC: "Pixhawk-family flight controller (FMU)",
    0x2DAE: "CubePilot",
    0x3162: "Holybro",
    0x1209: "Generic open-hardware (ArduPilot ChibiOS boards use this)",
    0x35A7: "ARK Electronics",
}
_RADIO_VIDS = {
    0x0403: "FTDI USB-serial (often a telemetry radio)",
    0x10C4: "Silicon Labs USB-serial (often a SiK telemetry radio)",
    0x1A86: "CH340 USB-serial",
}


class PortProblem(StrEnum):
    """Why a configured serial port cannot be used."""

    NOT_FOUND = "PORT_NOT_FOUND"
    BUSY = "PORT_BUSY"
    OPEN_FAILED = "PORT_OPEN_FAILED"


@dataclass(frozen=True, slots=True)
class SerialEndpoint:
    device: str
    baud: int | None

    @property
    def key(self) -> str:
        """Comparison key: COM3 and com3 are the same port on Windows."""
        return self.device.upper() if self.device.upper().startswith("COM") else self.device


@dataclass(frozen=True, slots=True)
class PortInfo:
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None
    manufacturer: str | None
    serial_number: str | None
    kind: str

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["vid"] = f"{self.vid:04X}" if self.vid is not None else None
        out["pid"] = f"{self.pid:04X}" if self.pid is not None else None
        return out


class SerialPortError(RuntimeError):
    """A configured serial port is missing or cannot be opened."""

    def __init__(self, problem: PortProblem, device: str, detail: str) -> None:
        self.problem = problem
        self.device = device
        super().__init__(detail)


def parse_serial_endpoint(endpoint: str) -> SerialEndpoint | None:
    """The device and baud of a ``serial://`` endpoint, or None for other schemes."""
    match = _SERIAL_RE.match(endpoint.strip())
    if not match:
        return None
    device = match.group("device")
    # serial:///dev/ttyACM0 keeps its leading slash; serial://COM3 has none.
    baud = int(match.group("baud")) if match.group("baud") else None
    return SerialEndpoint(device=device, baud=baud)


def _kind(vid: int | None) -> str:
    if vid in _AUTOPILOT_VIDS:
        return _AUTOPILOT_VIDS[vid]
    if vid in _RADIO_VIDS:
        return _RADIO_VIDS[vid]
    return "unknown USB-serial device"


def list_ports() -> list[PortInfo]:
    """Every serial port the OS reports. Opens nothing."""
    from serial.tools import list_ports as lp

    ports = []
    for p in lp.comports():
        ports.append(
            PortInfo(
                device=p.device,
                description=p.description or "",
                hwid=p.hwid or "",
                vid=p.vid,
                pid=p.pid,
                manufacturer=p.manufacturer,
                serial_number=p.serial_number,
                kind=_kind(p.vid),
            )
        )
    return sorted(ports, key=lambda p: p.device)


def explain_open_error(device: str, exc: BaseException) -> SerialPortError:
    """Turn a pyserial/OS error into something an operator can act on."""
    text = str(exc)
    lowered = text.lower()
    if (
        "access is denied" in lowered
        or "permissionerror" in lowered
        or "resource busy" in lowered
        or "errno 16" in lowered
    ):
        return SerialPortError(
            PortProblem.BUSY,
            device,
            f"{device} exists but another program is holding it open. Close "
            "QGroundControl, Mission Planner, MAVProxy or a serial terminal (and any "
            "leftover mavsdk_server.exe from a crashed run), then wait for the GCS "
            "to retry.",
        )
    if (
        "filenotfounderror" in lowered
        or "cannot find the file" in lowered
        or "no such file" in lowered
        or ("could not open port" in lowered and "errno 2" in lowered)
    ):
        return SerialPortError(
            PortProblem.NOT_FOUND,
            device,
            f"{device} does not exist. Check the USB cable, that the flight controller "
            "is powered, and the port number in Device Manager > Ports (COM & LPT).",
        )
    return SerialPortError(PortProblem.OPEN_FAILED, device, f"{device} could not be opened: {text}")


def check_port(device: str, baud: int | None = None) -> SerialPortError | None:
    """Open and immediately close a port to see whether it is usable.

    Reads and writes nothing. Returns None when the port opened, else the
    explained error. Do not call this while the GCS itself holds the port.
    """
    present = {p.device.upper() for p in list_ports()}
    if device.upper().startswith("COM") and device.upper() not in present:
        return SerialPortError(
            PortProblem.NOT_FOUND,
            device,
            f"{device} is not among this computer's serial ports "
            f"({', '.join(sorted(present)) or 'none'}). Check the cable, power and "
            "Device Manager > Ports (COM & LPT).",
        )
    import serial

    try:
        port = serial.Serial(device, baudrate=baud or 57600, timeout=0)
    except Exception as exc:  # pyserial raises SerialException / OSError
        return explain_open_error(device, exc)
    port.close()
    return None

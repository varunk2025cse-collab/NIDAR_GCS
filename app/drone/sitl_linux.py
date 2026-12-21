"""What Linux says about a local process and its TCP sockets.

Read-only, from ``/proc`` and ``/sys``; used by the SITL safety gate
(``app.drone.sitl_guard``) and its launcher. Every doubt is a refusal: a
process that cannot be read, or a socket that more than one process holds, is
never reported as the expected one.
"""

from __future__ import annotations

import os
import socket
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

LISTEN, ESTABLISHED = 2, 5          # numbered as in the Windows TCP table
_STATES = {"0A": LISTEN, "01": ESTABLISHED}
#: Owner of a socket that no readable process, or more than one, holds.
UNKNOWN_OWNER = 0

TcpRow = tuple[int, str, int, str, int, int]


def _refuse(reason: str) -> PermissionError:
    return PermissionError(f"SITL safety gate refused connection: {reason}")


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    path: str
    #: Clock ticks from boot to the process start: exact, and unlike the wall
    #: time below not moved by clock corrections. With the PID it identifies
    #: one process within a boot.
    start_ticks: int
    started_at: datetime


def parse_stat(text: str) -> tuple[str, int]:
    """(state, start ticks) from ``/proc/<pid>/stat``. The program's name, in
    brackets, may itself contain spaces and brackets."""
    fields = text.rpartition(")")[2].split()
    return fields[0], int(fields[19])


def process_identity(pid: int) -> ProcessIdentity:
    base = Path("/proc") / str(pid)
    try:
        state, ticks = parse_stat((base / "stat").read_text())
        path = os.readlink(base / "exe")
        again = parse_stat((base / "stat").read_text())[1]
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        per_second = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration, AttributeError) as exc:
        raise _refuse(f"cannot identify process {pid} ({exc.__class__.__name__})") from exc
    if state in "ZXx" or ticks != again:
        raise _refuse(f"process {pid} has ended")
    started = datetime.fromtimestamp(boot, UTC) + timedelta(seconds=ticks / per_second)
    return ProcessIdentity(path, ticks, started)


def _address(text: str) -> tuple[str, int]:
    host, port = text.split(":")
    words = [int(host[i:i + 8], 16) for i in range(0, len(host), 8)]
    family = socket.AF_INET if len(words) == 1 else socket.AF_INET6
    return socket.inet_ntop(family, struct.pack(f"={len(words)}I", *words)), int(port, 16)


def parse_tcp_table(text: str) -> list[tuple[int, str, int, str, int, int]]:
    """Listening and established rows of ``/proc/net/tcp[6]``; last is the inode."""
    rows = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if fields and (state := _STATES.get(fields[3])) is not None:
            rows.append((state, *_address(fields[1]), *_address(fields[2]), int(fields[9])))
    return rows


def _socket_owners() -> dict[int, int]:
    owners: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            links = [os.readlink(fd) for fd in (entry / "fd").iterdir()]
        except OSError:
            continue  # another user's process, or one that has just ended
        for inode in {int(link[8:-1]) for link in links if link.startswith("socket:[")}:
            owners[inode] = UNKNOWN_OWNER if inode in owners else int(entry.name)
    return owners


def tcp_rows() -> list[TcpRow]:
    """(state, local address, port, peer address, port, PID), IPv4 and IPv6."""
    try:
        found = parse_tcp_table(Path("/proc/net/tcp").read_text())
        ipv6 = Path("/proc/net/tcp6")
        if ipv6.exists():
            found += parse_tcp_table(ipv6.read_text())
        owners = _socket_owners()
    except (OSError, ValueError, IndexError) as exc:
        raise _refuse(f"cannot read the TCP table ({exc.__class__.__name__})") from exc
    return [(*row[:5], owners.get(row[5], UNKNOWN_OWNER)) for row in found]


def require_isolated_network() -> None:
    """Refuse unless loopback is the only network interface that is up.

    ArduPilot SITL listens on every address and cannot be told not to. With no
    other interface up, nothing outside this machine can reach it.
    """
    try:
        up = {entry.name for entry in Path("/sys/class/net").iterdir()
              if (entry / "flags").exists() and int((entry / "flags").read_text(), 16) & 1}
    except (OSError, ValueError) as exc:
        raise _refuse(f"cannot list the network interfaces ({exc.__class__.__name__})") from exc
    if up != {"lo"}:
        raise _refuse("SITL on Linux needs a machine with no network but loopback; "
                      f"up: {', '.join(sorted(up)) or 'none'}")

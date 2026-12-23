"""The simulator's own side of a stage G3 test: what the GCS cannot see or do.

* ``Simulator``: is the aircraft armed, in which mode, and where was the kit
  let go -- also while the GCS's link is cut. One simulator-only fault: GPS off.
* ``cut_link``, ``lose_answers``: the radio's faults, made on the GCS's end.
  ``restore_link``: the radio comes back in range after a ``cut_link``.

On ArduPilot SITL the simulator is watched over its second port, loopback only,
after checking that the port belongs to the very process the launcher started.
Nothing is sent there except that one ``SIM_`` setting. The GCS itself never
writes a parameter.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.drone.flight_modes import arducopter_mode_name
from tests.integration import sitl_stage as stage
from tests.mavlink_sim import MODE_NAMES

SIMULATOR_FAULTS = {"SIM_GPS_DISABLE": 1.0}


class Simulator:
    """One aircraft: our protocol simulator (``sim``) or ArduPilot SITL (None)."""

    def __init__(self, drone_id: str, sim: Any | None) -> None:
        self.drone_id, self._sim = drone_id, sim
        self._armed: bool | None = None
        self._mode: str | None = None
        self._stop = threading.Event()
        self._conn: Any = None

    def watch(self) -> None:
        """Once the GCS is connected: ArduPilot waits for its first port's
        connection and opens the second one only then."""
        if self._sim is None and self._conn is None:
            self._conn = _second_port(self.drone_id)
            self._thread = threading.Thread(target=self._listen, daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._conn is not None:
            self._thread.join(3)
            self._conn.close()

    @property
    def armed(self) -> bool:
        if self._sim is not None:
            return self._sim.armed
        assert self._armed is not None, f"nothing heard from {self.drone_id}'s simulator"
        return self._armed

    @property
    def mode(self) -> str:
        if self._sim is not None:
            return MODE_NAMES[self._sim.mode]
        assert self._mode is not None, f"nothing heard from {self.drone_id}'s simulator"
        return self._mode

    def releases(self) -> list[tuple[float, float, float]]:
        """(lat, lon, height) of each opening of the gripper, from its own log."""
        if self._sim is not None:
            return [self._sim.released_at] if self._sim.released_at else []
        return stage.gripper_openings(self.drone_id)

    def lose_gps(self) -> None:
        if self._sim is not None:
            self._sim.gps_lost_at = time.monotonic()
        else:
            self._set("SIM_GPS_DISABLE")

    def _set(self, name: str) -> None:
        from pymavlink.dialects.v20 import ardupilotmega as mav

        self._conn.mav.param_set_send(int(self.drone_id[1:]), 1, name.encode(),
                                      SIMULATOR_FAULTS[name], mav.MAV_PARAM_TYPE_REAL32)

    def _listen(self) -> None:
        while not self._stop.is_set():
            m = self._conn.recv_match(type="HEARTBEAT", blocking=True, timeout=0.5)
            if m is not None and m.get_srcComponent() == 1:
                self._armed = bool(m.base_mode & 128)
                self._mode = arducopter_mode_name(int(m.custom_mode))


def _second_port(drone_id: str) -> Any:
    from pymavlink import mavutil

    from app.drone import sitl_linux

    manifest = json.loads(Path(os.environ["CONNECTION__SITL_MANIFEST_FILE"]).read_text())
    [vehicle] = [v for v in manifest["vehicles"] if v["drone_id"] == drone_id]
    port = int(vehicle["endpoint"].rsplit(":", 1)[1]) + 2
    owners = {row[5] for row in sitl_linux.tcp_rows()
              if row[0] == sitl_linux.LISTEN and row[2] == port}
    assert owners == {vehicle["pid"]}, f"port {port} is not {drone_id}'s simulator"
    # Not the GCS's id: ArduPilot must not take this for the GCS being there.
    return mavutil.mavlink_connection(f"tcp:127.0.0.1:{port}", source_system=251,
                                      dialect="ardupilotmega", autoreconnect=False)


# -- the radio ----------------------------------------------------------------
#: ``cut_link`` keeps on the connection what it replaced: (object, name, the
#: object's own value before, or ``_NONE`` when it used its class's).
_NONE = object()
_SAVED = "_test_cut_link_saved"


def cut_link(manager: Any, drone_id: str) -> None:
    """Silence both ways from now on, as when the radio is out of range.
    Reconnecting fails too, until ``restore_link``."""
    connection = manager.get(drone_id)
    adapter = connection.adapter

    async def out_of_range() -> bool:
        return False

    assert not hasattr(connection, _SAVED), f"{drone_id}: the link is already cut"
    saved = [
        (owner, name, vars(owner).get(name, _NONE)) for owner, name in (
            (connection, "_establish"), (adapter, "_handle"), (adapter, "_count"),
            (adapter._conn, "write"))]
    setattr(connection, _SAVED, saved)
    connection._establish = out_of_range
    adapter._handle = lambda _message: None
    adapter._count = lambda _name: None      # what is not sent is not counted
    adapter._conn.write = lambda _data: None


def restore_link(manager: Any, drone_id: str) -> None:
    """Back in range: the GCS's own reconnect loop finds the aircraft again on
    its next attempt, with a new link and the full identity check."""
    connection = manager.get(drone_id)
    saved = getattr(connection, _SAVED)
    delattr(connection, _SAVED)
    for owner, name, before in saved:
        if before is _NONE:
            vars(owner).pop(name, None)      # the class's own method again
        else:
            setattr(owner, name, before)     # e.g. a ``when_sent`` watch


def when_sent(manager: Any, drone_id: str, what: str, act: Callable[[], object]) -> None:
    """``act()`` right after the GCS has sent ``what`` to the aircraft."""
    adapter = manager.get(drone_id).adapter
    count = adapter._count

    def counted(name: str) -> None:
        count(name)
        if name == what:
            act()

    adapter._count = counted


def lose_answers(manager: Any, drone_id: str, command: int) -> None:
    """The aircraft gets the command and acts on it; its answer never arrives."""
    adapter = manager.get(drone_id).adapter
    answer = adapter._on_COMMAND_ACK
    adapter._on_COMMAND_ACK = lambda m: None if int(m.command) == command else answer(m)

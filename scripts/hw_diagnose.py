"""Read-only hardware diagnostics for ArduPilot or PX4 aircraft on serial (USB) links.

    python -m scripts.hw_diagnose                 # 10 s listen on every enabled aircraft
    python -m scripts.hw_diagnose --seconds 20
    python -m scripts.hw_diagnose --watch D1      # live link monitor: unplug/replug to test

What it does, per enabled aircraft with a serial:// endpoint:

  1. the configured COM port exists and can be opened;
  2. MAVLink heartbeats arrive, and from which system id(s);
  3. the system id matches fleet.yaml (D1=1, D2=2, D3=3);
  4. telemetry arrives (battery, GPS, position, mode/armed) and how old it is;
  5. no other aircraft is heard on this aircraft's port (isolation);
  6. no two ports carry the same system id.

It is PASSIVE: it opens the port and LISTENS. It transmits nothing -- no
heartbeat, no stream request, no parameter read, no command of any kind.
Run it with the GCS backend STOPPED (a COM port can be open in one program
only). It is a diagnostic, not hardware validation of the GCS itself.
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

#: Messages that count as "telemetry received", with a label.
TELEMETRY = {
    "SYS_STATUS": "battery",
    "BATTERY_STATUS": "battery",
    "GPS_RAW_INT": "gps",
    "GLOBAL_POSITION_INT": "position",
    "ATTITUDE": "attitude",
}


@dataclass
class Listen:
    drone_id: str
    device: str
    expected_system_id: int
    error: str | None = None
    heartbeats: dict[int, int] = field(default_factory=dict)
    autopilot: str | None = None
    vehicle_type: str | None = None
    armed: bool | None = None
    custom_mode: int | None = None
    last_seen: dict[str, float] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0

    @property
    def own_heartbeats(self) -> int:
        return self.heartbeats.get(self.expected_system_id, 0)

    @property
    def foreign_systems(self) -> list[int]:
        return sorted(s for s in self.heartbeats if s != self.expected_system_id)


def backend_running(url: str = "http://127.0.0.1:8000/api/v1/system/liveness") -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as response:  # noqa: S310 - localhost
            return response.status == 200
    except Exception:
        return False


def open_link(device: str, baud: int) -> Any:
    """Open a pymavlink serial connection that we never write to."""
    from pymavlink import mavutil

    from app.drone.serial_ports import explain_open_error

    try:
        return mavutil.mavlink_connection(device, baud=baud, source_system=255,
                                          dialect="common", autoreconnect=False)
    except Exception as exc:
        raise explain_open_error(device, exc) from exc


def listen(drone_id: str, device: str, baud: int, expected: int, seconds: float) -> Listen:
    from pymavlink import mavutil

    result = Listen(drone_id, device, expected)
    try:
        conn = open_link(device, baud)
    except Exception as exc:
        result.error = str(exc)
        return result
    start = time.monotonic()
    try:
        while time.monotonic() - start < seconds:
            msg = conn.recv_match(blocking=True, timeout=0.5)
            if msg is None or msg.get_type() == "BAD_DATA":
                continue
            now = time.monotonic()
            kind = msg.get_type()
            src = msg.get_srcSystem()
            if kind == "HEARTBEAT":
                if msg.autopilot == mavutil.mavlink.MAV_AUTOPILOT_INVALID:
                    continue  # a GCS, router or peripheral, not a vehicle
                result.heartbeats[src] = result.heartbeats.get(src, 0) + 1
                if src == expected:
                    ap = mavutil.mavlink.enums["MAV_AUTOPILOT"].get(msg.autopilot)
                    vt = mavutil.mavlink.enums["MAV_TYPE"].get(msg.type)
                    result.autopilot = ap.name if ap else str(msg.autopilot)
                    result.vehicle_type = vt.name if vt else str(msg.type)
                    result.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                    result.custom_mode = int(msg.custom_mode)
                    result.last_seen["heartbeat"] = now
                continue
            if src != expected or kind not in TELEMETRY:
                continue
            result.last_seen[TELEMETRY[kind]] = now
            if kind == "SYS_STATUS" and msg.battery_remaining >= 0:
                result.values["battery_percent"] = msg.battery_remaining
                result.values["battery_voltage_v"] = round(msg.voltage_battery / 1000, 2)
            elif kind == "GPS_RAW_INT":
                result.values["gps_fix_type"] = msg.fix_type
                result.values["satellites"] = msg.satellites_visible
            elif kind == "GLOBAL_POSITION_INT":
                result.values["relative_altitude_m"] = round(msg.relative_alt / 1000, 1)
    finally:
        result.duration_s = time.monotonic() - start
        conn.close()
    return result


def judge(results: list[Listen]) -> tuple[list[str], list[str], list[str]]:
    """(ok, warnings, failures) from the listens."""
    ok: list[str] = []
    warn: list[str] = []
    fail: list[str] = []
    for r in results:
        tag = f"{r.drone_id} on {r.device}"
        if r.error:
            fail.append(f"{tag}: {r.error}")
            continue
        if not r.heartbeats:
            fail.append(f"{tag}: port open but NO MAVLink heartbeat in {r.duration_s:.0f}s. "
                        "Wrong port or baud, flight controller not booted, or MAVLink not "
                        "enabled on this USB/serial port.")
            continue
        if r.own_heartbeats == 0:
            fail.append(f"{tag}: IDENTITY REJECTED -- heard system id(s) "
                        f"{r.foreign_systems}, expected {r.expected_system_id}. Set "
                        f"SYSID_THISMAV={r.expected_system_id} on this aircraft or fix the port "
                        "mapping. The GCS would refuse this link.")
            continue
        rate = r.own_heartbeats / max(r.duration_s, 0.1)
        ok.append(f"{tag}: system id {r.expected_system_id} heard ({r.own_heartbeats} "
                  f"heartbeats, {rate:.1f}/s), {r.autopilot} {r.vehicle_type}, "
                  f"armed={r.armed}")
        if r.foreign_systems:
            fail.append(f"{tag}: ALSO hears other vehicle system id(s) {r.foreign_systems} -- "
                        "this port is not isolated to one aircraft.")
        if r.armed:
            warn.append(f"{tag}: the aircraft reports ARMED. Disarm it with the RC "
                        "transmitter; props must be off.")
        missing = [k for k in ("battery", "gps", "position", "attitude") if k not in r.last_seen]
        if missing:
            warn.append(f"{tag}: no {', '.join(missing)} telemetry heard. The GCS requests "
                        "stream rates when it connects; a passive listen only sees what the "
                        "autopilot sends by default (ArduPilot over USB may send only "
                        "heartbeats until a GCS asks for data; that is normal).")
        if r.values:
            ok.append(f"{tag}: telemetry {r.values}")
        ok.append(f"{tag}: system id matches, but a system id is a setting -- pin the "
                  "hardware UID (DRONE_<ID>_HARDWARE_UID) to identify the physical board.")
    seen: dict[int, str] = {}
    for r in results:
        for sysid in r.heartbeats:
            if sysid in seen and seen[sysid] != r.drone_id:
                fail.append(f"system id {sysid} heard on both {seen[sysid]} and {r.drone_id}'s "
                            "ports: two links reach the same aircraft, or two aircraft share "
                            "a system id.")
            seen.setdefault(sysid, r.drone_id)
    return ok, warn, fail


def watch(drone_id: str, device: str, baud: int, expected: int, lost_after_s: float) -> None:
    """Print link transitions until Ctrl+C. Reopens the port after a drop."""
    print(f"Watching {drone_id} on {device} (expected system id {expected}). "
          "Unplug and replug to test. Ctrl+C to stop.")
    conn = None
    last_hb: float | None = None
    state = "WAITING"
    try:
        while True:
            if conn is None:
                try:
                    conn = open_link(device, baud)
                except Exception as exc:
                    if state != "PORT":
                        print(f"{time.strftime('%H:%M:%S')}  PORT UNAVAILABLE: {exc}")
                        state = "PORT"
                    time.sleep(1.0)
                    continue
            try:
                msg = conn.recv_match(type="HEARTBEAT", blocking=True, timeout=0.5)
            except Exception:
                conn.close()
                conn = None
                continue
            now = time.monotonic()
            if msg is not None and msg.get_srcSystem() == expected:
                if state != "LIVE":
                    gap = f" after {now - last_hb:.1f}s gap" if last_hb else ""
                    print(f"{time.strftime('%H:%M:%S')}  HEARTBEAT OK{gap}")
                    state = "LIVE"
                last_hb = now
            elif msg is not None and msg.get_srcSystem() != expected:
                print(f"{time.strftime('%H:%M:%S')}  WRONG SYSTEM ID {msg.get_srcSystem()}")
            if state == "LIVE" and last_hb and now - last_hb > lost_after_s:
                print(f"{time.strftime('%H:%M:%S')}  LINK LOST (no heartbeat for "
                      f"{now - last_hb:.1f}s)")
                state = "LOST"
                conn.close()
                conn = None
    except KeyboardInterrupt:
        print("stopped")
    finally:
        if conn is not None:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.hw_diagnose", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--watch", metavar="DRONE_ID")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.drone.serial_ports import parse_serial_endpoint

    if backend_running():
        print("The GCS backend is running and holds the COM ports. Stop it first "
              "(STOP_RESCUESWARM.ps1), then run this diagnostic.")
        return 1
    fleet = Settings(_env_file=str(ENV_FILE) if ENV_FILE.exists() else None).load_fleet()
    targets = []
    for d in fleet.drones:
        serial = parse_serial_endpoint(d.connection_endpoint)
        if not d.enabled:
            print(f"  [ -- ] {d.drone_id}: NOT CONFIGURED (disabled) -- skipped")
        elif serial is None:
            print(f"  [ -- ] {d.drone_id}: {d.connection_endpoint} is not a serial port -- "
                  "skipped")
        else:
            targets.append((d, serial))
    if args.watch:
        match = [(d, s) for d, s in targets if d.drone_id == args.watch.upper()]
        if not match:
            print(f"{args.watch} is not an enabled serial aircraft")
            return 2
        d, s = match[0]
        watch(d.drone_id, s.device, s.baud or 57600, d.system_id, lost_after_s=3.0)
        return 0
    if not targets:
        print("No enabled aircraft with a serial:// endpoint. Configure DRONE_D1_CONNECTION.")
        return 1

    print(f"Listening passively for {args.seconds:.0f}s per aircraft (nothing is sent)...")
    results = [listen(d.drone_id, s.device, s.baud or 57600, d.system_id, args.seconds)
               for d, s in targets]
    ok, warn, fail = judge(results)
    for line in ok:
        print(f"  [ OK ] {line}")
    for line in warn:
        print(f"  [WARN] {line}")
    for line in fail:
        print(f"  [FAIL] {line}")
    print("RESULT:", "PASS" if not fail else "FAIL",
          "(diagnostic only; not GCS hardware validation)")
    return 0 if not fail else 1


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())

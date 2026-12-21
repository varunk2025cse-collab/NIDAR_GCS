"""Judge simulated delivery flights by ArduPilot's own flight logs.

    python deploy/sitl/flight_report.py run/sitl/G2-<time> [...]
    python deploy/sitl/flight_report.py --faults run/sitl/G3-<time> [...]

Reads evidence only. Positions are the simulator's true ones (SIM), not the
GCS's telemetry and not ArduPilot's estimate. Limits: stage G2 of
docs/STAGE_G_SITL_TEST_PLAN.md. A value that is not in the log is a failure.

``--faults``, for stage G3: a flight may end early or never reach its drop
point, so only what must hold in every flight is judged: the height, each
release (none is fine), and coming down disarmed. The rest is shown.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from pymavlink import DFReader

HOLD_S, DROP_HEIGHT_M, TRANSIT_HEIGHT_M = 60.0, 10.0, 25.0
GRIPPER_RELEASE, WAYPOINT = 47, 16


Row = tuple[str, float, bool]


def metres(lat: float, lon: float, to_lat: float, to_lon: float) -> float:
    return math.hypot((lat - to_lat) * 111_195,
                      (lon - to_lon) * 111_195 * math.cos(math.radians(to_lat)))


def flights(path: Path, faults: bool = False) -> list[Row]:
    log = DFReader.DFReader_binary(str(path))
    track, items, reached, released, disarmed, modes = [], {}, {}, [], None, []
    while (m := log.recv_match(type=["SIM", "CMD", "EV", "MSG", "ARM", "MODE"])) is not None:
        t, kind = m.TimeUS / 1e6, m.get_type()
        if kind == "SIM":
            track.append((t, m.Lat, m.Lng, m.Alt))
        elif kind == "CMD":
            items[m.CNum] = m
        elif kind == "EV" and m.Id == GRIPPER_RELEASE:
            released.append(t)
        elif kind == "MSG" and m.Message.startswith("Reached command #"):
            reached[int(m.Message.split("#")[1])] = t
        elif kind == "ARM" and m.ArmState == 0:
            disarmed = t
        elif kind == "MODE" and (not modes or modes[-1] != m.ModeNum):
            modes.append(m.ModeNum)
    [(drop_seq, drop)] = [(n, c) for n, c in items.items() if c.CId == WAYPOINT and c.Prm1 > 0]
    _, home_lat, home_lon, home_alt = track[0]

    def at(when: float) -> tuple[float, float, float, float]:
        return min(track, key=lambda p: abs(p[0] - when))

    if faults:
        return _faults(track, drop, released, disarmed, modes)
    end = reached[drop_seq]                      # logged when the hold is over
    hold = [p for p in track if end - HOLD_S <= p[0] <= end]
    away = max(metres(p[1], p[2], drop.Lat, drop.Lng) for p in hold)
    heights = [p[3] - home_alt for p in hold]
    speed = max(metres(b[1], b[2], a[1], a[2]) / (b[0] - a[0])
                for a, b in zip(hold, hold[5:], strict=False))
    top = max(p[3] for p in track) - home_alt
    out = [("highest point, m", top, abs(top - TRANSIT_HEIGHT_M) <= 1.5),
           ("hold: farthest from the drop point, m", away, away <= 3.0),
           ("hold: lowest, m", min(heights), min(heights) >= DROP_HEIGHT_M - 2),
           ("hold: highest, m", max(heights), max(heights) <= DROP_HEIGHT_M + 2),
           ("hold: fastest over ground, m/s", speed, speed <= 0.5),
           ("gripper openings", len(released), len(released) == 1)]
    if released:
        p = at(released[0])
        d, h = metres(p[1], p[2], drop.Lat, drop.Lng), p[3] - home_alt
        out += [("release: distance from the drop point, m", d, d <= 3.0),
                ("release: height, m", h, abs(h - DROP_HEIGHT_M) <= 2.0),
                ("release: seconds before the hold ended", end - released[0], True)]
    last = track[-1]
    d = metres(last[1], last[2], home_lat, home_lon)
    out += [("landed: distance from home, m", d, d <= 3.0),
            ("disarmed by itself, s after the hold",
             disarmed - end if disarmed else math.nan, disarmed is not None),
            ("last flight mode (3 = AUTO, 6 = RTL)", modes[-1], True)]
    return out


def _faults(track: list, drop: object, released: list[float], disarmed: float | None,
            modes: list[int]) -> list[Row]:
    _, home_lat, home_lon, home_alt = track[0]
    top = max(p[3] for p in track) - home_alt
    out = [("highest point, m", top, top <= TRANSIT_HEIGHT_M + 1.5),
           ("gripper openings", len(released), len(released) <= 1)]
    for when in released:
        i = min(range(len(track)), key=lambda n: abs(track[n][0] - when))
        p, a, b = track[i], track[max(0, i - 3)], track[min(len(track) - 1, i + 3)]
        away, height = metres(p[1], p[2], drop.Lat, drop.Lng), p[3] - home_alt
        speed = metres(b[1], b[2], a[1], a[2]) / (b[0] - a[0])
        out += [("release: distance from the drop point, m", away, away <= 3.0),
                ("release: height, m", height, abs(height - DROP_HEIGHT_M) <= 2.0),
                ("release: speed over ground, m/s", speed, speed <= 0.5)]
    last = track[-1]
    out += [("came down: height at the end, m", last[3] - home_alt, last[3] - home_alt <= 1.0),
            ("came down: distance from home, m",
             metres(last[1], last[2], home_lat, home_lon), True),
            ("disarmed (seconds in the log)", disarmed if disarmed else math.nan,
             disarmed is not None),
            ("last flight mode (3 = AUTO, 6 = RTL, 9 = LAND)", modes[-1], True)]
    return out


def main(arguments: list[str]) -> int:
    faults = "--faults" in arguments
    folders = [a for a in arguments if a != "--faults"]
    ok = bool(folders)
    for folder in folders:
        logs = sorted(Path(folder).glob("sitl/D*/logs/*.BIN"))
        ok &= bool(logs)
        print(f"{folder}: {len(logs)} flight log(s)")
        for path in logs:
            for name, value, passed in flights(path, faults):
                ok &= passed
                print(f"  {path.parts[-3]} {'PASS' if passed else 'FAIL'}  {name}: {value:.2f}")
    print("ALL WITHIN LIMITS" if ok else "NOT ALL WITHIN LIMITS")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

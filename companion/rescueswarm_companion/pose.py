"""Vehicle pose at capture time, from the autopilot -- LISTEN ONLY.

The companion reads GLOBAL_POSITION_INT, ATTITUDE and GPS_RAW_INT from the
flight controller's companion port (or a MAVLink router output). It transmits
nothing: no heartbeat, no stream request, no command. Stream rates on that
port are configured on the autopilot (``SRn_*`` / ``MAV_x`` parameters) by the
hardware team -- the companion never changes them.

Poses are kept in a short ring buffer so each frame is matched to the sample
nearest its capture time; a frame with no pose within ``max_pose_age_s`` gets
no pose, and is reported as ungeolocated rather than placed somewhere.
"""

from __future__ import annotations

import bisect
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

GPS_FIX_3D = 3


@dataclass(frozen=True, slots=True)
class VehiclePose:
    monotonic: float
    latitude: float
    longitude: float
    relative_altitude_m: float
    roll_deg: float
    pitch_deg: float
    yaw_deg: float
    gps_fix_type: int | None = None
    satellites: int | None = None
    gps_horizontal_accuracy_m: float | None = None

    def as_message(self, frame_monotonic: float) -> dict[str, Any]:
        return {"latitude": self.latitude, "longitude": self.longitude,
                "relative_altitude_m": round(self.relative_altitude_m, 2),
                "roll_deg": round(self.roll_deg, 2), "pitch_deg": round(self.pitch_deg, 2),
                "yaw_deg": round(self.yaw_deg, 2), "gps_fix_type": self.gps_fix_type,
                "satellites": self.satellites,
                "gps_horizontal_accuracy_m": self.gps_horizontal_accuracy_m,
                "pose_age_s": round(abs(frame_monotonic - self.monotonic), 3)}


class PoseSource(Protocol):
    def pose_at(self, monotonic: float) -> VehiclePose | None: ...
    def health(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


class StaticPoseSource:
    """A fixed pose (tests, or ground evaluation with recorded imagery)."""

    def __init__(self, **fields: float) -> None:
        self._fields = fields

    def pose_at(self, monotonic: float) -> VehiclePose | None:
        if not self._fields:
            return None
        return VehiclePose(monotonic=monotonic, **self._fields)  # type: ignore[arg-type]

    def health(self) -> dict[str, Any]:
        return {"kind": "static", "available": bool(self._fields)}

    def close(self) -> None:
        pass


class MavlinkPoseSource:
    """Listen-only pymavlink reader with a ring buffer of poses."""

    def __init__(self, endpoint: str, system_id: int, max_pose_age_s: float,
                 buffer: int = 400) -> None:
        from pymavlink import mavutil

        self._mav = mavutil.mavlink_connection(endpoint, autoreconnect=True)
        self._system_id = system_id
        self._max_age = max_pose_age_s
        self._buffer = buffer
        self._times: list[float] = []
        self._poses: list[VehiclePose] = []
        self._att: tuple[float, float, float] | None = None
        self._gps: tuple[int, int, float | None] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._messages = 0
        self._thread = threading.Thread(target=self._run, daemon=True, name="pose")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            msg = self._mav.recv_match(blocking=True, timeout=0.5)
            if msg is None or msg.get_srcSystem() != self._system_id:
                continue
            self._messages += 1
            kind = msg.get_type()
            if kind == "ATTITUDE":
                self._att = (math.degrees(msg.roll), math.degrees(msg.pitch),
                             math.degrees(msg.yaw) % 360.0)
            elif kind == "GPS_RAW_INT":
                eph = None if msg.eph == 65535 else msg.eph / 100.0
                self._gps = (int(msg.fix_type), int(msg.satellites_visible), eph)
            elif kind == "GLOBAL_POSITION_INT" and self._att is not None:
                fix = self._gps[0] if self._gps else None
                if fix is not None and fix < GPS_FIX_3D:
                    continue  # no 3D fix: this is not a usable position
                pose = VehiclePose(time.monotonic(), msg.lat / 1e7, msg.lon / 1e7,
                                   msg.relative_alt / 1000.0, *self._att,
                                   gps_fix_type=fix,
                                   satellites=self._gps[1] if self._gps else None,
                                   gps_horizontal_accuracy_m=self._gps[2] if self._gps else None)
                with self._lock:
                    self._times.append(pose.monotonic)
                    self._poses.append(pose)
                    if len(self._times) > self._buffer:
                        del self._times[0], self._poses[0]

    def pose_at(self, monotonic: float) -> VehiclePose | None:
        with self._lock:
            if not self._times:
                return None
            i = bisect.bisect_left(self._times, monotonic)
            candidates = [j for j in (i - 1, i) if 0 <= j < len(self._times)]
            j = min(candidates, key=lambda k: abs(self._times[k] - monotonic))
            if abs(self._times[j] - monotonic) > self._max_age:
                return None
            return self._poses[j]

    def health(self) -> dict[str, Any]:
        with self._lock:
            age = time.monotonic() - self._times[-1] if self._times else None
        return {"kind": "mavlink", "messages": self._messages,
                "last_pose_age_s": round(age, 2) if age is not None else None,
                "gps": self._gps}

    def close(self) -> None:
        self._stop.set()
        self._mav.close()

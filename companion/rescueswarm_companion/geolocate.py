"""Pixel -> ground position, with an honest error estimate.

Method FLAT_EARTH_PINHOLE:

1. Pixel (u, v) -> ray in the camera frame with the pinhole intrinsics
   (fx, fy, cx, cy) from calibration, or derived from the FOV if uncalibrated.
2. Camera -> airframe with the mount calibration (pitch -90 = nadir).
3. Airframe -> local NED with the vehicle roll/pitch/yaw at capture.
4. Intersect with a flat ground plane at the aircraft's height above the
   *takeoff point* (relative altitude). No terrain model is used: ground that
   is higher or lower than takeoff shifts the result -- a terrain error term
   is added for that, and a DEM is the upgrade path.
5. Uncertainty: each input (attitude, mount, altitude, terrain, GPS) is
   perturbed by its 1-sigma error; the displacements are combined (RSS).

Never fabricated: no pose, no 3D fix, a ray at or above the horizon, or an
uncertainty above ``max_uncertainty_m`` -> ``None`` with the reason, and the
event is sent as UNGEOLOCATED (pixel and pose only) or not at all.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from rescueswarm_companion.config import CameraConfig
from rescueswarm_companion.pose import GPS_FIX_3D, VehiclePose

EARTH_R = 6_378_137.0
METHOD = "FLAT_EARTH_PINHOLE"


@dataclass(frozen=True, slots=True)
class ErrorBudget:
    attitude_deg: float = 2.0     # autopilot attitude estimate, 1 sigma
    altitude_m: float = 2.0       # barometric relative altitude, 1 sigma
    terrain_m: float = 3.0        # ground height vs takeoff point (no DEM)
    gps_m: float = 2.5            # used when the GPS reports no accuracy
    max_off_nadir_deg: float = 70.0
    max_uncertainty_m: float = 150.0


@dataclass(frozen=True, slots=True)
class GroundFix:
    latitude: float
    longitude: float
    uncertainty_m: float
    method: str
    ground_range_m: float
    off_nadir_deg: float


def _intrinsics(cam: CameraConfig, w: int, h: int) -> tuple[float, float, float, float, str]:
    if cam.fx and cam.fy:
        return cam.fx, cam.fy, cam.cx if cam.cx is not None else w / 2, \
            cam.cy if cam.cy is not None else h / 2, "calibrated"
    if not cam.horizontal_fov_deg:
        raise ValueError("camera has neither calibrated intrinsics nor a field of view")
    fx = (w / 2) / math.tan(math.radians(cam.horizontal_fov_deg) / 2)
    fy = ((h / 2) / math.tan(math.radians(cam.vertical_fov_deg) / 2)
          if cam.vertical_fov_deg else fx)
    return fx, fy, w / 2, h / 2, "fov"


def _rot(roll: float, pitch: float, yaw: float) -> list[list[float]]:
    """Body->NED rotation (ZYX), angles in radians."""
    cr, sr, cp, sp, cy, sy = (math.cos(roll), math.sin(roll), math.cos(pitch),
                              math.sin(pitch), math.cos(yaw), math.sin(yaw))
    return [[cp * cy, sr * sp * cy - cr * sy, cr * sp * cy + sr * sy],
            [cp * sy, sr * sp * sy + cr * cy, cr * sp * sy - sr * cy],
            [-sp, sr * cp, cr * cp]]


def _apply(m: list[list[float]], v: tuple[float, float, float]) -> tuple[float, float, float]:
    return (m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
            m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
            m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2])


def _ground_offset(u: float, v: float, w: int, h: int, cam: CameraConfig, roll: float,
                   pitch: float, yaw: float, mount: tuple[float, float, float],
                   height: float) -> tuple[float, float, float] | None:
    fx, fy, cx, cy, _ = _intrinsics(cam, w, h)
    # camera frame: x right, y down, z forward (optical axis)
    xc, yc, zc = (u - cx) / fx, (v - cy) / fy, 1.0
    # camera -> mount frame where a level, forward-looking camera has its optical
    # axis along body x: body = (z_c, x_c, y_c)
    ray_body0 = (zc, xc, yc)
    m_roll, m_pitch, m_yaw = mount
    ray_body = _apply(_rot(m_roll, m_pitch, m_yaw), ray_body0)
    n, e, d = _apply(_rot(roll, pitch, yaw), ray_body)
    if d <= 1e-6:
        return None  # at or above the horizon: never reaches the ground
    t = height / d
    norm = math.sqrt(n * n + e * e + d * d)
    off_nadir = math.degrees(math.acos(min(1.0, d / norm)))
    return n * t, e * t, off_nadir


def project(u: float, v: float, w: int, h: int, cam: CameraConfig, pose: VehiclePose | None,
            budget: ErrorBudget = ErrorBudget()) -> tuple[GroundFix | None, str]:
    """(fix, reason). ``fix`` is None when no defensible ground position exists."""
    if pose is None:
        return None, "no vehicle pose at capture"
    if pose.gps_fix_type is not None and pose.gps_fix_type < GPS_FIX_3D:
        return None, f"GPS fix type {pose.gps_fix_type} is below 3D"
    if pose.relative_altitude_m is None or pose.relative_altitude_m <= 1.0:
        return None, "aircraft height above takeoff is unknown or below 1 m"
    if not (0 <= u < w and 0 <= v < h):
        return None, "pixel outside the image"
    try:
        _intrinsics(cam, w, h)
    except ValueError as exc:
        return None, str(exc)
    r, p, y = (math.radians(pose.roll_deg), math.radians(pose.pitch_deg),
               math.radians(pose.yaw_deg))
    mount = (math.radians(cam.mount_roll_deg), math.radians(cam.mount_pitch_deg),
             math.radians(cam.mount_yaw_deg))
    hgt = pose.relative_altitude_m
    base = _ground_offset(u, v, w, h, cam, r, p, y, mount, hgt)
    if base is None:
        return None, "ray does not intersect the ground (at or above the horizon)"
    n0, e0, off_nadir = base
    if off_nadir > budget.max_off_nadir_deg:
        return None, f"{off_nadir:.0f} deg off nadir: too oblique to place reliably"

    att = math.radians(budget.attitude_deg)
    mnt = math.radians(cam.mount_error_deg)
    sq = 0.0
    for dr, dp, dy, dm, dh in ((att, 0, 0, 0, 0), (0, att, 0, 0, 0), (0, 0, att, 0, 0),
                               (0, 0, 0, mnt, 0), (0, 0, 0, 0, budget.altitude_m),
                               (0, 0, 0, 0, budget.terrain_m)):
        mount_p = (mount[0], mount[1] + dm, mount[2])
        alt = _ground_offset(u, v, w, h, cam, r + dr, p + dp, y + dy, mount_p, hgt + dh)
        if alt is None:
            return None, "position is unstable under attitude/altitude error"
        sq += (alt[0] - n0) ** 2 + (alt[1] - e0) ** 2
    gps = pose.gps_horizontal_accuracy_m or budget.gps_m
    uncertainty = math.sqrt(sq + gps ** 2)
    if uncertainty > budget.max_uncertainty_m:
        return None, f"uncertainty {uncertainty:.0f} m exceeds {budget.max_uncertainty_m:.0f} m"
    lat = pose.latitude + math.degrees(n0 / EARTH_R)
    lon = pose.longitude + math.degrees(e0 / (EARTH_R * math.cos(math.radians(pose.latitude))))
    return GroundFix(lat, lon, round(uncertainty, 1), METHOD, round(math.hypot(n0, e0), 1),
                     round(off_nadir, 1)), "ok"

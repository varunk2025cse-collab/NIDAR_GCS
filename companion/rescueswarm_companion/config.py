"""Companion configuration (YAML), with every hardware-specific value explicit."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


@dataclass
class CameraConfig:
    camera_id: str = "cam0"
    #: opencv (device index or RTSP/GStreamer URL), video (file), images (folder),
    #: synthetic (test pattern; for pipeline tests only -- never evidence).
    kind: str = "opencv"
    source: str = "0"
    fps_limit: float = 5.0
    #: Pinhole intrinsics from calibration (pixels). None -> derived from FOV.
    fx: float | None = None
    fy: float | None = None
    cx: float | None = None
    cy: float | None = None
    horizontal_fov_deg: float | None = None
    vertical_fov_deg: float | None = None
    #: Mount, relative to the airframe: pitch -90 = looking straight down.
    mount_pitch_deg: float = -90.0
    mount_roll_deg: float = 0.0
    mount_yaw_deg: float = 0.0
    #: 1-sigma uncertainty of the mount calibration (degrees).
    mount_error_deg: float = 1.0
    reconnect_s: float = 2.0


@dataclass
class DetectorConfig:
    kind: str = "yolox_onnx"          # yolox_onnx | scripted (tests)
    model_path: str = "models/yolox_nano.onnx"
    model_name: str = "yolox-nano-coco"
    model_version: str = "0.1.1rc0"
    input_size: int = 416
    #: Split large frames into overlapping tiles so small, distant people keep
    #: enough pixels for the model (0 = whole frame only).
    tile_size: int = 0
    tile_overlap: float = 0.2
    providers: list[str] = field(default_factory=lambda: ["CPUExecutionProvider"])
    nms_iou: float = 0.45
    person_class_id: int = 0


@dataclass
class FilterConfig:
    #: Below this the box is discarded.
    min_score: float = 0.25
    #: score >= possible_survivor_score -> POSSIBLE_SURVIVOR; between the two
    #: -> UNCERTAIN; the GCS decides about survivors, the companion never does.
    possible_survivor_score: float = 0.5
    min_box_px: int = 6
    max_box_fraction: float = 0.8   # boxes covering most of the frame are not people


@dataclass
class TrackerConfig:
    iou_match: float = 0.3
    max_missed_frames: int = 10
    #: Frames a track must be seen before an event is sent (suppresses flicker).
    min_hits: int = 3
    #: Re-send an update for a live track at most this often (s).
    update_interval_s: float = 10.0


@dataclass
class PoseConfig:
    kind: str = "mavlink"            # mavlink (listen only) | static (tests)
    endpoint: str = "/dev/ttyAMA0,921600"   # pymavlink "device,baud"
    system_id: int = 1
    max_pose_age_s: float = 0.5
    static: dict[str, float] = field(default_factory=dict)


@dataclass
class UplinkConfig:
    gcs_url: str = "https://gcs.local:8000"
    drone_id: str = "D1"
    api_key_file: str = "/etc/rescueswarm/companion.key"
    verify_tls: bool = True
    ca_file: str | None = None
    timeout_s: float = 5.0
    outbox_path: str = "/var/lib/rescueswarm/outbox.sqlite3"
    evidence_dir: str = "/var/lib/rescueswarm/evidence"
    retry_initial_s: float = 1.0
    retry_max_s: float = 60.0
    max_attempts: int = 1000


@dataclass
class CompanionConfig:
    camera: CameraConfig = field(default_factory=CameraConfig)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    filter: FilterConfig = field(default_factory=FilterConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)
    pose: PoseConfig = field(default_factory=PoseConfig)
    uplink: UplinkConfig = field(default_factory=UplinkConfig)
    health_interval_s: float = 10.0

    @classmethod
    def load(cls, path: str | Path) -> CompanionConfig:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CompanionConfig:
        def build(kind: type, data: dict[str, Any] | None) -> Any:
            data = data or {}
            known = {f.name for f in fields(kind)}
            unknown = set(data) - known
            if unknown:
                raise ValueError(f"unknown {kind.__name__} keys: {sorted(unknown)}")
            return kind(**data)

        return cls(
            camera=build(CameraConfig, raw.get("camera")),
            detector=build(DetectorConfig, raw.get("detector")),
            filter=build(FilterConfig, raw.get("filter")),
            tracker=build(TrackerConfig, raw.get("tracker")),
            pose=build(PoseConfig, raw.get("pose")),
            uplink=build(UplinkConfig, raw.get("uplink")),
            health_interval_s=float(raw.get("health_interval_s", 10.0)),
        )

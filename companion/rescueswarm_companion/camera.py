"""Camera input: one interface, replaceable sources.

Every source yields :class:`Frame` objects with a UTC capture timestamp and a
monotonic one, so the pose at capture can be matched later. A source that
loses its camera reports it (``connected`` false, ``disconnects`` counted) and
tries to reopen; it never invents frames.

``SyntheticCamera`` produces a test pattern for pipeline/latency tests. It is
never evidence of detection performance.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import numpy as np

from rescueswarm_companion.config import CameraConfig


@dataclass(slots=True)
class Frame:
    image: np.ndarray            # HxWx3, uint8, RGB
    captured_at: datetime        # UTC
    monotonic: float
    sequence: int
    camera_id: str
    source: str


@dataclass
class CameraHealth:
    connected: bool = False
    frames: int = 0
    disconnects: int = 0
    last_frame_at: float | None = None
    last_error: str | None = None
    extra: dict[str, object] = field(default_factory=dict)


class CameraSource(Protocol):
    health: CameraHealth

    def frames(self) -> Iterator[Frame]: ...
    def close(self) -> None: ...


class _Base:
    def __init__(self, config: CameraConfig) -> None:
        self.config = config
        self.health = CameraHealth()
        self._seq = 0
        self._last_yield = 0.0

    def _frame(self, rgb: np.ndarray) -> Frame:
        self._seq += 1
        now = time.monotonic()
        self.health.frames += 1
        self.health.last_frame_at = now
        self.health.connected = True
        return Frame(rgb, datetime.now(UTC), now, self._seq, self.config.camera_id,
                     self.config.kind)

    def _throttle(self) -> None:
        if self.config.fps_limit > 0:
            wait = 1.0 / self.config.fps_limit - (time.monotonic() - self._last_yield)
            if wait > 0:
                time.sleep(wait)
        self._last_yield = time.monotonic()

    def close(self) -> None:
        self.health.connected = False


class ImageFolderCamera(_Base):
    """Every JPEG/PNG in a folder, in name order (prerecorded imagery)."""

    def frames(self) -> Iterator[Frame]:
        from PIL import Image

        paths = sorted(p for p in Path(self.config.source).iterdir()
                       if p.suffix.lower() in (".jpg", ".jpeg", ".png"))
        if not paths:
            self.health.last_error = f"no images in {self.config.source}"
            return
        for path in paths:
            self._throttle()
            with Image.open(path) as img:
                yield self._frame(np.asarray(img.convert("RGB")))


class OpenCVCamera(_Base):
    """A V4L2 device index, RTSP URL, GStreamer pipeline or video file (OpenCV).

    Reconnects after a camera dropout; counts every disconnect.
    """

    def __init__(self, config: CameraConfig) -> None:
        super().__init__(config)
        self._cap = None

    def _open(self) -> bool:
        import cv2  # optional dependency: only needed on the aircraft

        src: int | str = int(self.config.source) if self.config.source.isdigit() \
            else self.config.source
        self._cap = cv2.VideoCapture(src)
        # Keep the driver queue short: a frame that waited in a 4-deep buffer
        # would be matched to a pose up to several frames newer than it.
        prop = getattr(cv2, "CAP_PROP_BUFFERSIZE", None)
        if prop is not None:
            self._cap.set(prop, 1)
        ok = bool(self._cap.isOpened())
        self.health.connected = ok
        if not ok:
            self.health.last_error = f"cannot open camera {self.config.source}"
        return ok

    def frames(self) -> Iterator[Frame]:
        import cv2

        is_file = self.config.kind == "video"
        while True:
            if self._cap is None or not self._cap.isOpened():
                if not self._open():
                    if is_file:
                        return
                    time.sleep(self.config.reconnect_s)
                    continue
            ok, bgr = self._cap.read()
            if not ok:
                if is_file:
                    return
                self.health.disconnects += 1
                self.health.connected = False
                self.health.last_error = "camera stopped delivering frames"
                self._cap.release()
                self._cap = None
                time.sleep(self.config.reconnect_s)
                continue
            self._throttle()
            yield self._frame(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()
        super().close()


class SyntheticCamera(_Base):
    """Moving rectangles on a grey field. Pipeline and latency testing only."""

    def __init__(self, config: CameraConfig, width: int = 1280, height: int = 720,
                 count: int | None = None) -> None:
        super().__init__(config)
        self.width, self.height, self.count = width, height, count

    def frames(self) -> Iterator[Frame]:
        i = 0
        while self.count is None or i < self.count:
            self._throttle()
            img = np.full((self.height, self.width, 3), 110, np.uint8)
            x = 100 + (i * 7) % (self.width - 200)
            img[300:340, x:x + 16] = (200, 60, 60)
            yield self._frame(img)
            i += 1


def open_camera(config: CameraConfig) -> CameraSource:
    match config.kind:
        case "images":
            return ImageFolderCamera(config)
        case "opencv" | "video":
            return OpenCVCamera(config)
        case "synthetic":
            return SyntheticCamera(config)
    raise ValueError(f"unknown camera kind {config.kind!r}")

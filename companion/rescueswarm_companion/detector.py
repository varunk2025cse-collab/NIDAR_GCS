"""Person detection: a replaceable detector interface and a YOLOX ONNX backend.

Model choice (docs/SURVIVOR_DETECTION_IMPLEMENTATION.md): YOLOX, Apache-2.0,
official ONNX exports, COCO-trained ("person" = class 0). Runs on ONNX Runtime
with CPU, CUDA/TensorRT (Jetson) or other execution providers without code
changes. It is a *general* person detector: it has not been trained or
validated on aerial, flood or water imagery, and its scores are not survivor
probabilities.

Coordinates: every box is in the *original frame's pixels* [x0, y0, x1, y1].
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np

from rescueswarm_companion.config import DetectorConfig


@dataclass(frozen=True, slots=True)
class Detection:
    x0: float
    y0: float
    x1: float
    y1: float
    score: float
    class_id: int

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def foot_point(self) -> tuple[float, float]:
        """Bottom centre: where a standing person meets the ground. This pixel,
        not the box centre, is projected to the ground -- and it is a pixel,
        never a GPS position."""
        return ((self.x0 + self.x1) / 2.0, self.y1)


class Detector(Protocol):
    name: str
    version: str

    def detect(self, rgb: np.ndarray) -> list[Detection]: ...


# ---------------------------------------------------------------------------
# preprocessing
# ---------------------------------------------------------------------------
def letterbox(rgb: np.ndarray, size: int) -> tuple[np.ndarray, float]:
    """Resize keeping aspect ratio into a size x size canvas padded with 114."""
    from PIL import Image

    h, w = rgb.shape[:2]
    scale = min(size / h, size / w)
    nh, nw = max(1, int(round(h * scale))), max(1, int(round(w * scale)))
    resized = np.asarray(Image.fromarray(rgb).resize((nw, nh), Image.BILINEAR))
    canvas = np.full((size, size, 3), 114, np.uint8)
    canvas[:nh, :nw] = resized
    return canvas, scale


def tiles(h: int, w: int, tile: int, overlap: float) -> list[tuple[int, int, int, int]]:
    """Overlapping (x0, y0, x1, y1) windows covering the frame."""
    if tile <= 0 or (h <= tile and w <= tile):
        return [(0, 0, w, h)]
    step = max(1, int(tile * (1.0 - overlap)))
    xs = list(range(0, max(w - tile, 0) + 1, step)) or [0]
    ys = list(range(0, max(h - tile, 0) + 1, step)) or [0]
    if xs[-1] + tile < w:
        xs.append(w - tile)
    if ys[-1] + tile < h:
        ys.append(h - tile)
    return [(x, y, min(x + tile, w), min(y + tile, h)) for y in ys for x in xs]


def nms(boxes: np.ndarray, scores: np.ndarray, iou: float) -> list[int]:
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx0 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy0 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx1 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy1 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        inter = np.clip(xx1 - xx0, 0, None) * np.clip(yy1 - yy0, 0, None)
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        areas = (boxes[order[1:], 2] - boxes[order[1:], 0]) * (
            boxes[order[1:], 3] - boxes[order[1:], 1])
        ious = inter / np.maximum(area_i + areas - inter, 1e-9)
        order = order[1:][ious <= iou]
    return keep


# ---------------------------------------------------------------------------
# YOLOX ONNX
# ---------------------------------------------------------------------------
class YoloxOnnxDetector:
    """YOLOX (Megvii, Apache-2.0) exported to ONNX, person class only."""

    STRIDES = (8, 16, 32)

    def __init__(self, config: DetectorConfig) -> None:
        import onnxruntime as ort

        self.config = config
        self.name = config.model_name
        self.version = config.model_version
        self._session = ort.InferenceSession(config.model_path, providers=config.providers)
        self._input = self._session.get_inputs()[0].name
        size = config.input_size
        grids, strides = [], []
        for stride in self.STRIDES:
            n = size // stride
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), stride))
        self._grids = np.concatenate(grids, 0).astype(np.float32)
        self._strides = np.concatenate(strides, 0).astype(np.float32)
        self.providers = self._session.get_providers()

    def _infer(self, rgb: np.ndarray, min_score: float) -> tuple[np.ndarray, np.ndarray]:
        img, scale = letterbox(rgb, self.config.input_size)
        bgr = img[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32)  # YOLOX: BGR 0..255
        out = self._session.run(None, {self._input: bgr})[0][0]
        xy = (out[:, :2] + self._grids) * self._strides
        wh = np.exp(out[:, 2:4]) * self._strides
        score = out[:, 4] * out[:, 5 + self.config.person_class_id]
        mask = score >= min_score
        xy, wh, score = xy[mask], wh[mask], score[mask]
        boxes = np.concatenate([xy - wh / 2, xy + wh / 2], 1) / scale
        return boxes, score

    def detect(self, rgb: np.ndarray, min_score: float = 0.1) -> list[Detection]:
        h, w = rgb.shape[:2]
        all_boxes, all_scores = [], []
        for x0, y0, x1, y1 in tiles(h, w, self.config.tile_size, self.config.tile_overlap):
            boxes, scores = self._infer(rgb[y0:y1, x0:x1], min_score)
            if len(boxes):
                boxes[:, [0, 2]] += x0
                boxes[:, [1, 3]] += y0
                all_boxes.append(boxes)
                all_scores.append(scores)
        if not all_boxes:
            return []
        boxes = np.concatenate(all_boxes)
        scores = np.concatenate(all_scores)
        boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, w)
        boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, h)
        keep = nms(boxes, scores, self.config.nms_iou)
        return [Detection(*map(float, boxes[i]), float(scores[i]),
                          self.config.person_class_id) for i in keep]


class ScriptedDetector:
    """Returns pre-set detections per frame number. Tests only."""

    def __init__(self, script: dict[int, list[Detection]], name: str = "scripted",
                 version: str = "test") -> None:
        self.script, self.name, self.version = script, name, version
        self._n = 0

    def detect(self, rgb: np.ndarray, min_score: float = 0.0) -> list[Detection]:
        self._n += 1
        return list(self.script.get(self._n, []))


def build_detector(config: DetectorConfig) -> Detector:
    if config.kind == "yolox_onnx":
        return YoloxOnnxDetector(config)
    raise ValueError(f"unknown detector kind {config.kind!r}")

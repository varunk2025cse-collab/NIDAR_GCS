"""The detection pipeline: frame in, queued detection events out.

Per frame: detect -> filter -> track -> for each track that is due: pose at
capture -> geolocate -> evidence -> message -> outbox. Uploading runs
separately (``GcsUplink.flush``) so a dead link never stalls the camera.

Every stage is timed; ``metrics`` is what the bench/latency report prints.
"""

from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rescueswarm_companion.camera import Frame
from rescueswarm_companion.config import CompanionConfig
from rescueswarm_companion.detector import Detector
from rescueswarm_companion.geolocate import project
from rescueswarm_companion.messages import build_message, new_detection_id, save_evidence
from rescueswarm_companion.outbox import Outbox
from rescueswarm_companion.pose import PoseSource
from rescueswarm_companion.tracking import IouTracker, classify, filter_detections

log = logging.getLogger("rescueswarm_companion.pipeline")


@dataclass
class Metrics:
    frames: int = 0
    raw_detections: int = 0
    kept_detections: int = 0
    events_queued: int = 0
    ungeolocated: int = 0
    evidence_failures: int = 0
    queue_failures: int = 0
    timings_ms: dict[str, list[float]] = field(
        default_factory=lambda: {"detect": [], "track": [], "geolocate": [], "total": []})

    def summary(self) -> dict[str, Any]:
        def stats(v: list[float]) -> dict[str, float] | None:
            if not v:
                return None
            s = sorted(v)
            return {"n": len(s), "mean": round(statistics.fmean(s), 2),
                    "p50": round(s[len(s) // 2], 2),
                    "p95": round(s[min(len(s) - 1, int(len(s) * 0.95))], 2),
                    "max": round(s[-1], 2)}
        return {"frames": self.frames, "raw_detections": self.raw_detections,
                "kept_detections": self.kept_detections, "events_queued": self.events_queued,
                "ungeolocated": self.ungeolocated,
                "evidence_failures": self.evidence_failures,
                "queue_failures": self.queue_failures,
                "timings_ms": {k: stats(v) for k, v in self.timings_ms.items()}}


class DetectionPipeline:
    def __init__(self, config: CompanionConfig, detector: Detector, pose: PoseSource,
                 outbox: Outbox, drone_id: str) -> None:
        self.config = config
        self.detector = detector
        self.pose = pose
        self.outbox = outbox
        self.drone_id = drone_id
        self.tracker = IouTracker(config.tracker, prefix=f"{drone_id}-T")
        self.metrics = Metrics()
        self.evidence_dir = Path(config.uplink.evidence_dir)

    def process(self, frame: Frame) -> list[dict[str, Any]]:
        t0 = time.perf_counter()
        h, w = frame.image.shape[:2]
        raw = self.detector.detect(frame.image, self.config.filter.min_score)
        t1 = time.perf_counter()
        kept = filter_detections(raw, w, h, self.config.filter)
        tracks = self.tracker.update(kept)
        t2 = time.perf_counter()
        queued: list[dict[str, Any]] = []
        geo_ms = 0.0
        for track in tracks:
            if track.missed or not self.tracker.due(track, frame.monotonic):
                continue
            det = track.last
            status = classify(det.score, self.config.filter)
            if status is None:
                continue
            if status == "UNCERTAIN" and track.hits < self.config.tracker.min_hits * 2:
                continue  # low scores need more frames before they are reported
            g0 = time.perf_counter()
            pose = self.pose.pose_at(frame.monotonic)
            u, v = det.foot_point
            fix, reason = project(min(u, w - 1), min(v, h - 1), w, h, self.config.camera, pose)
            geo_ms += (time.perf_counter() - g0) * 1000
            if fix is None:
                self.metrics.ungeolocated += 1
            detection_id = new_detection_id(self.drone_id)
            try:
                evidence = save_evidence(frame, det, self.evidence_dir, detection_id)
            except OSError as exc:  # disk full, card removed: still report the detection
                log.error("evidence not saved for %s: %s", detection_id, exc)
                self.metrics.evidence_failures += 1
                evidence = None
            msg = build_message(
                drone_id=self.drone_id, detection_id=detection_id, frame=frame, det=det,
                status=status, track_id=track.track_id, camera=self.config.camera, pose=pose,
                fix=fix, geo_reason=reason, model_name=self.detector.name,
                model_version=self.detector.version, evidence=evidence,
                track_frames=track.hits, track_best_confidence=track.best_score)
            try:
                queued_ok = self.outbox.put(msg, str(evidence.path) if evidence else None)
            except Exception as exc:  # sqlite: disk full / I/O error -- keep detecting
                log.error("detection %s not queued: %s", detection_id, exc)
                self.metrics.queue_failures += 1
                continue
            if queued_ok:
                track.last_sent_at = frame.monotonic
                track.events_sent += 1
                self.metrics.events_queued += 1
                queued.append(msg)
        t3 = time.perf_counter()
        m = self.metrics
        m.frames += 1
        m.raw_detections += len(raw)
        m.kept_detections += len(kept)
        m.timings_ms["detect"].append((t1 - t0) * 1000)
        m.timings_ms["track"].append((t2 - t1) * 1000)
        m.timings_ms["geolocate"].append(geo_ms)
        m.timings_ms["total"].append((t3 - t0) * 1000)
        return queued

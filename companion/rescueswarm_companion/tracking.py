"""Confidence filtering and lightweight multi-object tracking.

Filtering assigns the companion's *own* label, never "survivor":

    score >= possible_survivor_score  -> POSSIBLE_SURVIVOR
    min_score <= score < that          -> UNCERTAIN
    otherwise                          -> dropped

(PERSON_DETECTED is the label for a confirmed track before it has the score
for POSSIBLE_SURVIVOR.) The GCS decides about survivors with its own policy.

Tracking: greedy IoU association (SORT-style, no appearance model) with a
constant-velocity box prediction. A track must be seen ``min_hits`` times
before it produces an event; it then produces one event per
``update_interval_s`` while it persists. One person in view for a minute is
one track and a handful of events -- not hundreds of "survivors".
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from rescueswarm_companion.config import FilterConfig, TrackerConfig
from rescueswarm_companion.detector import Detection


def classify(score: float, f: FilterConfig) -> str | None:
    if score < f.min_score:
        return None
    return "POSSIBLE_SURVIVOR" if score >= f.possible_survivor_score else "UNCERTAIN"


def filter_detections(dets: list[Detection], w: int, h: int, f: FilterConfig) -> list[Detection]:
    out = []
    for d in dets:
        if d.score < f.min_score:
            continue
        if d.width < f.min_box_px or d.height < f.min_box_px:
            continue
        if d.width * d.height > f.max_box_fraction * w * h:
            continue
        out.append(d)
    return out


def iou(a: Detection, b: Detection) -> float:
    ix = max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))
    iy = max(0.0, min(a.y1, b.y1) - max(a.y0, b.y0))
    inter = ix * iy
    union = a.width * a.height + b.width * b.height - inter
    return inter / union if union > 0 else 0.0


_ids = itertools.count(1)


@dataclass
class Track:
    track_id: str
    last: Detection
    hits: int = 1
    missed: int = 0
    best_score: float = 0.0
    velocity: tuple[float, float] = (0.0, 0.0)
    last_sent_at: float | None = None
    events_sent: int = 0
    history: list[float] = field(default_factory=list)

    def predicted(self) -> Detection:
        vx, vy = self.velocity
        d = self.last
        return Detection(d.x0 + vx, d.y0 + vy, d.x1 + vx, d.y1 + vy, d.score, d.class_id)


class IouTracker:
    def __init__(self, config: TrackerConfig, prefix: str = "T") -> None:
        self.config = config
        self.prefix = prefix
        self.tracks: dict[str, Track] = {}

    def update(self, dets: list[Detection]) -> list[Track]:
        """Associate this frame's detections; return the tracks updated."""
        pairs = sorted(((iou(t.predicted(), d), tid, j)
                        for tid, t in self.tracks.items() for j, d in enumerate(dets)),
                       reverse=True)
        used_t: set[str] = set()
        used_d: set[int] = set()
        updated: list[Track] = []
        for score, tid, j in pairs:
            if score < self.config.iou_match or tid in used_t or j in used_d:
                continue
            t, d = self.tracks[tid], dets[j]
            t.velocity = ((d.x0 - t.last.x0) * 0.5 + t.velocity[0] * 0.5,
                          (d.y0 - t.last.y0) * 0.5 + t.velocity[1] * 0.5)
            t.last, t.hits, t.missed = d, t.hits + 1, 0
            t.best_score = max(t.best_score, d.score)
            used_t.add(tid)
            used_d.add(j)
            updated.append(t)
        for j, d in enumerate(dets):
            if j not in used_d:
                tid = f"{self.prefix}{next(_ids):06d}"
                t = Track(tid, d, best_score=d.score)
                self.tracks[tid] = t
                updated.append(t)
        for tid in list(self.tracks):
            if tid not in used_t and all(t.track_id != tid for t in updated):
                self.tracks[tid].missed += 1
                if self.tracks[tid].missed > self.config.max_missed_frames:
                    del self.tracks[tid]
        return updated

    def due(self, track: Track, now: float) -> bool:
        """Should this track produce an event now?"""
        if track.hits < self.config.min_hits:
            return False
        return track.last_sent_at is None or now - track.last_sent_at >= \
            self.config.update_interval_s

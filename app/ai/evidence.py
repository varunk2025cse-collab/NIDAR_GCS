"""Detection evidence: location quality and independent-sighting policy.

Two questions the survivor workflow asks of every detection, kept here as pure
functions so they are testable without a database:

* **How good is this location?** VALID / APPROXIMATE / UNCERTAIN / UNAVAILABLE,
  from the position error estimate -- never from the classifier confidence.
* **How many *independent* sightings support this survivor?** Thirty frames
  of the same person from one scout a second apart are one sighting, not
  thirty. Sightings are independent when they come from different aircraft,
  or from the same aircraft at least ``gap_s`` apart (a revisit).

Stage E1 (user decision 2026-12-20): only a detection backed by a companion
multi-frame track (``tracking_id`` and at least ``min_track_frames`` frames)
can count, and **one track is one sighting** however many updates it sends.
Per aircraft, tracks still count only ``gap_s`` apart, so a tracker that
splits one person into two tracks does not double the evidence.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class LocationQuality(StrEnum):
    VALID = "VALID"                # well enough located to fly to
    APPROXIMATE = "APPROXIMATE"    # usable for search, not for a delivery drop
    UNCERTAIN = "UNCERTAIN"        # error too large, or not known
    UNAVAILABLE = "UNAVAILABLE"    # no ground position at all


def location_quality(accuracy_m: float | None, *, has_position: bool,
                     valid_max_m: float, approximate_max_m: float) -> LocationQuality:
    if not has_position:
        return LocationQuality.UNAVAILABLE
    if accuracy_m is None:
        return LocationQuality.UNCERTAIN  # a position without an error bar is not trusted
    if accuracy_m <= valid_max_m:
        return LocationQuality.VALID
    if accuracy_m <= approximate_max_m:
        return LocationQuality.APPROXIMATE
    return LocationQuality.UNCERTAIN


def independent_sightings(sightings: Iterable[tuple[str, datetime]], gap_s: float) -> int:
    """Count independent sightings among (aircraft id, detected_at) pairs.

    Per aircraft, a sighting counts only if it is at least ``gap_s`` after
    that aircraft's previous *counted* sighting. Different aircraft always
    count separately. Track ids are deliberately not used: a tracker that
    splits one person into two tracks would otherwise double the evidence.
    """
    last_counted: dict[str, datetime] = {}
    count = 0
    for drone, at in sorted(sightings, key=lambda s: s[1]):
        previous = last_counted.get(drone)
        if previous is None or (at - previous).total_seconds() >= gap_s:
            last_counted[drone] = at
            count += 1
    return count


def sighting_track(payload: Mapping[str, Any] | None, min_frames: int) -> str | None:
    """The companion track a stored detection belongs to, if it may count.

    ``payload`` is the detection's stored payload (``{"event": {...}}``).
    None -- not countable -- when there is no tracking id, no frame count
    (older messages), or fewer than ``min_frames`` frames. Unknown stays
    unknown: missing track evidence is never treated as a valid track."""
    event = (payload or {}).get("event") or {}
    track = event.get("tracking_id")
    frames = event.get("track_frames")
    if not track or not isinstance(frames, int) or isinstance(frames, bool):
        return None
    return str(track) if frames >= min_frames else None


#: Policy recorded with every automatic confirmation (Stage E2).
CONFIRMATION_POLICY_VERSION = "E2-confirmation-1"


@dataclass(frozen=True, slots=True)
class Sighting:
    """One counted sighting: one companion track, dated by its first detection."""

    drone: str
    track: str
    first_at: datetime
    detection_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"drone": self.drone, "track": self.track,
                "first_detected_at": self.first_at.isoformat(),
                "detection_ids": list(self.detection_ids)}


def counted_sightings(
    rows: Iterable[tuple[str, str, datetime, str | None]], gap_s: float,
) -> list[Sighting]:
    """The sightings that count, from (aircraft, track, detected_at, detection id).

    One track is one sighting, dated by its first detection. Per aircraft, a
    track counts only if it began at least ``gap_s`` after that aircraft's
    previous *counted* track (a split track is not double evidence); a track
    that does not count adds nothing. Different aircraft count separately."""
    tracks: dict[tuple[str, str], list[tuple[datetime, str | None]]] = {}
    for drone, track, at, detection_id in rows:
        tracks.setdefault((drone, track), []).append((at, detection_id))
    ordered = sorted(((min(a for a, _ in v), key, v) for key, v in tracks.items()),
                     key=lambda item: (item[0], item[1]))
    last_counted: dict[str, datetime] = {}
    counted: list[Sighting] = []
    for first, (drone, track), detections in ordered:
        previous = last_counted.get(drone)
        if previous is not None and (first - previous).total_seconds() < gap_s:
            continue
        last_counted[drone] = first
        ids = tuple(sorted(d for _, d in detections if d))
        counted.append(Sighting(drone, track, first, ids))
    return counted


def independent_track_sightings(
    sightings: Iterable[tuple[str, str, datetime]], gap_s: float,
) -> int:
    """Count independent sightings among (aircraft id, track id, detected_at)."""
    return len(counted_sightings(((d, t, at, None) for d, t, at in sightings), gap_s))


# ---------------------------------------------------------------------------
# Stage E5: why each detection on a record counts, or does not
# ---------------------------------------------------------------------------
#: Status of one stored detection in a survivor's evidence chain.
COUNTED = "COUNTED"
NOT_COUNTED = "NOT_COUNTED"


@dataclass(frozen=True, slots=True)
class DetectionRow:
    """What the classifier needs from a stored detection (no ORM)."""

    detection_id: str
    drone: str
    detected_at: datetime
    accepted: bool
    payload: Mapping[str, Any] | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class DetectionVerdict:
    detection_id: str
    status: str
    code: str
    reason: str
    track: str | None = None
    #: Index into the counted sightings (0-based) when COUNTED.
    sighting: int | None = None


def _not_countable(row: DetectionRow, min_frames: int) -> tuple[str, str] | None:
    """The reason a detection cannot count by itself, or None if it may."""
    if not row.accepted:
        return ("REFUSED", f"refused at ingestion: {row.rejection_reason or 'no reason recorded'}")
    if (row.payload or {}).get("merged"):
        return ("MERGED", "moved here by an administrator's merge; a merge is never evidence")
    event = (row.payload or {}).get("event") or {}
    if not event.get("tracking_id"):
        return ("NO_TRACK", "no companion track id: kept as a detection, never a sighting")
    frames = event.get("track_frames")
    if not isinstance(frames, int) or isinstance(frames, bool):
        return ("NO_FRAME_COUNT", "no track frame count (older message): unknown stays unknown")
    if frames < min_frames:
        return ("TRACK_TOO_SHORT", f"track seen in {frames} frame(s), fewer than {min_frames}")
    return None


def classify_detections(
    rows: Iterable[DetectionRow], min_frames: int, gap_s: float,
) -> tuple[list[Sighting], list[DetectionVerdict]]:
    """The counted sightings and a verdict for every detection, by the same
    rules confirmation uses (``sighting_track`` + ``counted_sightings``), so the
    record shown can never disagree with the record acted on."""
    rows = list(rows)
    countable = [(r.drone, sighting_track(r.payload, min_frames), r.detected_at, r.detection_id)
                 for r in rows if _not_countable(r, min_frames) is None]
    sightings = counted_sightings(
        [(d, t, at, i) for d, t, at, i in countable if t is not None], gap_s)
    index = {(s.drone, s.track): n for n, s in enumerate(sightings)}
    verdicts: list[DetectionVerdict] = []
    for row in rows:
        blocked = _not_countable(row, min_frames)
        if blocked is not None:
            verdicts.append(DetectionVerdict(row.detection_id, NOT_COUNTED, *blocked))
            continue
        track = sighting_track(row.payload, min_frames)
        n = index.get((row.drone, track)) if track is not None else None
        if n is None:
            verdicts.append(DetectionVerdict(
                row.detection_id, NOT_COUNTED, "WITHIN_GAP",
                f"this aircraft's track began less than {gap_s:.0f} s after its previous "
                "counted track (a split track is not a second sighting)", track))
            continue
        first = sightings[n].first_at == row.detected_at
        verdicts.append(DetectionVerdict(
            row.detection_id, COUNTED, "SIGHTING_START" if first else "SAME_TRACK",
            f"sighting {n + 1}" + ("" if first else " (later frame of the same track; "
                                   "one track is one sighting)"), track, n))
    return sightings, verdicts


def missing_for_confirmation(
    counted: int, required: int, accuracy_m: float | None, max_accuracy_m: float,
) -> list[str]:
    """What the detection rules still need, in words (empty = nothing missing)."""
    missing = []
    if counted < required:
        missing.append(f"{required - counted} more counted sighting(s) "
                       f"(another aircraft, or a revisit after the gap)")
    if accuracy_m is None:
        missing.append("a known location accuracy")
    elif accuracy_m > max_accuracy_m:
        missing.append(f"location accuracy of {max_accuracy_m:.0f} m or better "
                       f"(now +/-{accuracy_m:.0f} m)")
    return missing

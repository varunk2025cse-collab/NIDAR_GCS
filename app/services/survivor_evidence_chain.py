"""Stage E5: the evidence chain of one survivor record (read-only).

One place that answers "why is this survivor in this state?" from what is
stored, with no new store and no writes:

* every detection on the record, and whether it counts (and if not, why), by
  the same rules confirmation uses (``app.ai.evidence.classify_detections``);
* the counted sightings, the confirmation policy and its thresholds, and
  what is still missing for an automatic confirmation;
* the automatic re-looks (Stage E4) with every attempt and its outcome;
* the kit deliveries (Stage F) with every flight, how it ended and what the
  release evidence shows;
* administrator merges in both directions (a merge is never evidence);
* refused detections near the record, which are never linked to it (shown as
  context so a misbehaving perception stack is visible);
* the timeline: every event and decision recorded against the record, and
  against records merged into it, in order.

Nothing here judges or changes anything. A survivor confirmed by an
administrator says so (``confirmation_source``); it is not made to look like
detection evidence.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.evidence import (
    CONFIRMATION_POLICY_VERSION,
    DetectionRow,
    classify_detections,
    missing_for_confirmation,
)
from app.core.enums import SurvivorState, TaskType
from app.core.geo import haversine_m
from app.models.event import MissionEvent
from app.models.mission_task import MissionTask
from app.models.survivor import Survivor, SurvivorDetection
from app.services.delivery_view import delivery_views
from app.services.relook import RELOOK_POLICY_VERSION

EVIDENCE_CHAIN_VERSION = "F6-evidence-chain-2"
#: Bounds on what one response carries (the record itself is not truncated:
#: detections and attempts are always complete).
MAX_TIMELINE = 500
MAX_REFUSED_NEARBY = 50


async def build_evidence_chain(
    session: AsyncSession, survivor: Survivor, *, config: Any, fleet: Any,
    relook_max_attempts: int | None = None,
) -> dict[str, Any]:
    """``config`` is the survivor configuration (``SurvivorConfig``)."""

    def drone_id(value: Any) -> str | None:
        try:
            key = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
        except (TypeError, ValueError):
            return None
        return fleet.drone_id_for_uuid(key)

    detections = list((await session.execute(
        select(SurvivorDetection).where(SurvivorDetection.survivor_id == survivor.id)
        .order_by(SurvivorDetection.detected_at, SurvivorDetection.id))).scalars().all())
    rows = [DetectionRow(str(d.id), str(d.drone_uuid), d.detected_at, bool(d.accepted),
                         d.payload or {}, d.rejection_reason) for d in detections]
    sightings, verdicts = classify_detections(rows, config.min_track_frames,
                                              config.independent_observation_gap_s)
    by_id = {str(d.id): d for d in detections}

    merged_from = list((await session.execute(
        select(Survivor).where(Survivor.duplicate_of_id == survivor.id)
        .order_by(Survivor.survivor_code))).scalars().all())
    merged_into = (await session.get(Survivor, survivor.duplicate_of_id)
                   if survivor.duplicate_of_id else None)
    codes = {survivor.id: survivor.survivor_code,
             **{s.id: s.survivor_code for s in merged_from}}

    point = to_shape(survivor.location)
    accuracy = survivor.location_accuracy_m
    counted = len(sightings)
    required = config.corroborations_for_confirm
    open_states = (SurvivorState.DETECTED, SurvivorState.VALIDATING)

    # ---------------------------------------------------------------- timeline
    events = list((await session.execute(
        select(MissionEvent).where(MissionEvent.survivor_id.in_(list(codes)))
        .order_by(MissionEvent.occurred_at, MissionEvent.id).limit(MAX_TIMELINE + 1)))
        .scalars().all())
    truncated = len(events) > MAX_TIMELINE
    timeline = []
    confirmation: dict[str, Any] | None = None
    for e in events[:MAX_TIMELINE]:
        data = e.data or {}
        decision = data.get("decision") if isinstance(data.get("decision"), dict) else None
        entry = {
            "at": e.occurred_at, "event_type": e.event_type,
            "subject": codes.get(e.survivor_id), "message": e.message,
            "from_state": data.get("from_state"), "to_state": data.get("to_state"),
            "reason": data.get("reason") or (decision or {}).get("reason"),
            "confirmation_source": data.get("confirmation_source"),
            "operator_id": e.operator_id, "drone_id": drone_id(e.drone_uuid)
            if e.drone_uuid else (decision or {}).get("drone_id"),
            "evidence": data.get("evidence") or (decision or {}).get("evidence") or {},
            "decision_kind": (decision or {}).get("kind"),
            "code": ((decision or {}).get("evidence") or {}).get("code"),
        }
        timeline.append(entry)
        if e.survivor_id == survivor.id and data.get("to_state") == "CONFIRMED":
            confirmation = {"at": e.occurred_at, "source": data.get("confirmation_source"),
                            "operator_id": e.operator_id, "reason": data.get("reason"),
                            "evidence": data.get("evidence") or {}}

    # ---------------------------------------------------------------- re-looks
    tasks = list((await session.execute(
        select(MissionTask).where(MissionTask.survivor_id == survivor.id,
                                  MissionTask.task_type == TaskType.VERIFY_DETECTION)
        .order_by(MissionTask.created_at, MissionTask.id))).scalars().all())
    relooks = []
    for t in tasks:
        info = (t.evidence or {}).get("relook") or {}
        attempts = [*info.get("history", []),
                    {k: info.get(k) for k in ("attempt", "outcome", "ended_at")}]
        relooks.append({
            "task_id": t.id, "state": str(t.state), "retries": t.attempt,
            "assigned_drone_id": drone_id(t.assigned_drone_uuid)
            if t.assigned_drone_uuid else None,
            "dispatch_state": ((t.evidence or {}).get("dispatch") or {}).get("state"),
            "blocked_reason": t.blocked_reason,
            "seen_by": [drone_id(s) or str(s) for s in info.get("seen_by", [])],
            "flown_at": info.get("flown_at"),
            "attempts": [a for a in attempts if a.get("attempt") is not None],
        })

    # ------------------------------------------------- refused, never linked
    window = timedelta(seconds=config.duplicate_window_s)
    start = survivor.first_detected_at - window
    end = (survivor.last_observed_at or survivor.first_detected_at) + window
    radius = config.duplicate_radius_m + (accuracy or 0.0)
    candidates = (await session.execute(
        select(SurvivorDetection).where(
            SurvivorDetection.mission_id == survivor.mission_id,
            SurvivorDetection.survivor_id.is_(None),
            SurvivorDetection.accepted.is_(False),
            SurvivorDetection.detected_at.between(start, end))
        .order_by(SurvivorDetection.detected_at.desc()))).scalars().all()
    refused = []
    for d in candidates:
        p = to_shape(d.detected_position)
        distance = haversine_m(point.y, point.x, p.y, p.x)
        if distance <= radius:
            refused.append({"detection_id": d.id,
                            "external_detection_id": d.external_detection_id,
                            "drone_id": drone_id(d.drone_uuid), "detected_at": d.detected_at,
                            "distance_m": round(distance, 1),
                            "rejection_reason": d.rejection_reason})
        if len(refused) >= MAX_REFUSED_NEARBY:
            break

    return {
        "version": EVIDENCE_CHAIN_VERSION,
        "survivor_id": survivor.id, "survivor_code": survivor.survivor_code,
        "mission_id": survivor.mission_id, "state": str(survivor.state),
        "latitude": point.y, "longitude": point.x, "location_accuracy_m": accuracy,
        "policy": {
            "confirmation_policy_version": CONFIRMATION_POLICY_VERSION,
            "relook_policy_version": RELOOK_POLICY_VERSION,
            "sightings_required": required,
            "independent_gap_s": config.independent_observation_gap_s,
            "min_track_frames": config.min_track_frames,
            "max_accuracy_m": config.max_auto_confirm_accuracy_m,
            "single_detection_confirmation": bool(config.auto_confirm_single_detection),
            "relook_max_attempts": relook_max_attempts,
        },
        "verdict": {
            "counted_sightings": counted,
            "sightings_required": required,
            # Only for a record still awaiting evidence; a closed record is
            # explained by its timeline, not by what it lacks.
            "missing": (missing_for_confirmation(counted, required, accuracy,
                                                 config.max_auto_confirm_accuracy_m)
                        if survivor.state in open_states else []),
            "confirmation": confirmation,
        },
        "sightings": [{"index": n, "drone_id": drone_id(s.drone), "track": s.track,
                       "first_detected_at": s.first_at,
                       # The ids the companion sent (as in the confirmation record).
                       "detection_ids": [by_id[i].external_detection_id
                                         for i in s.detection_ids]}
                      for n, s in enumerate(sightings)],
        "detections": [{
            "detection_id": by_id[v.detection_id].id,
            "external_detection_id": by_id[v.detection_id].external_detection_id,
            "drone_id": drone_id(by_id[v.detection_id].drone_uuid),
            "detected_at": by_id[v.detection_id].detected_at,
            "confidence": by_id[v.detection_id].confidence,
            "estimated_accuracy_m": by_id[v.detection_id].estimated_accuracy_m,
            "track": v.track, "status": v.status, "code": v.code, "reason": v.reason,
            "sighting": v.sighting,
        } for v in verdicts],
        "relooks": relooks,
        "deliveries": await delivery_views(session, survivor.mission_id, survivor.id),
        "merged_into": ({"survivor_id": merged_into.id,
                         "survivor_code": merged_into.survivor_code}
                        if merged_into is not None else None),
        "merged_from": [{"survivor_id": s.id, "survivor_code": s.survivor_code}
                        for s in merged_from],
        "refused_nearby": refused,
        "timeline": timeline,
        "timeline_truncated": truncated,
    }

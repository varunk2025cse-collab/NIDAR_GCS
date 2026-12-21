"""Persisted planning approval records backed by the existing mission timeline.

Approvals bind to a canonical fingerprint of persisted mission data and to the
exact current preflight warning set. The application writes approval events
through the request transaction, but the database schema does not enforce
immutability against privileged updates or deletes. They never grant execution
authority.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from geoalchemy2.shape import to_shape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import CheckStatus
from app.models.event import MissionEvent
from app.models.mission import Geofence, Mission, MissionDroneAssignment, MissionGeofence
from app.models.search_sector import SearchSector, Waypoint


def _json(value: Any) -> Any:
    if hasattr(value, "__geo_interface__"):
        return value.__geo_interface__
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {str(key): _json(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    return value


def _fingerprint(value: Any) -> str:
    encoded = json.dumps(_json(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def warning_review_id(check: Any) -> str:
    return "W-" + _fingerprint(
        {
            "check": check.check,
            "drone": check.drone,
            "reason": check.reason,
            "observed": check.observed,
        }
    )[:24]


async def plan_fingerprint(session: AsyncSession, mission: Mission) -> str:
    assignments = (
        await session.execute(
            select(MissionDroneAssignment)
            .where(
                MissionDroneAssignment.mission_id == mission.id,
                MissionDroneAssignment.released_at.is_(None),
            )
            .order_by(MissionDroneAssignment.drone_uuid)
        )
    ).scalars().all()
    sectors = (
        await session.execute(
            select(SearchSector)
            .where(SearchSector.mission_id == mission.id)
            .order_by(SearchSector.sector_code)
        )
    ).scalars().all()
    waypoints = (
        await session.execute(
            select(Waypoint)
            .join(SearchSector, SearchSector.id == Waypoint.sector_id)
            .where(SearchSector.mission_id == mission.id)
            .order_by(Waypoint.sector_id, Waypoint.sequence)
        )
    ).scalars().all()
    fences = (
        await session.execute(
            select(Geofence)
            .join(MissionGeofence, MissionGeofence.geofence_id == Geofence.id)
            .where(MissionGeofence.mission_id == mission.id)
            .order_by(Geofence.id)
        )
    ).scalars().all()

    return _fingerprint(
        {
            "mission": {
                "id": mission.id,
                "name": mission.name,
                "description": mission.description,
                "launch_point": to_shape(mission.launch_point).__geo_interface__
                if mission.launch_point is not None
                else None,
                "launch_altitude_amsl_m": mission.launch_altitude_amsl_m,
                "search_area": to_shape(mission.search_area).__geo_interface__
                if mission.search_area is not None
                else None,
                "search_altitude_m": mission.search_altitude_m,
                "delivery_altitude_m": mission.delivery_altitude_m,
                "max_duration_s": mission.max_duration_s,
                "parameters": mission.parameters,
            },
            "assignments": [
                {"drone_uuid": row.drone_uuid, "role": row.assigned_role}
                for row in assignments
            ],
            "sectors": [
                {
                    "id": row.id,
                    "code": row.sector_code,
                    "boundary": to_shape(row.boundary).__geo_interface__,
                    "area_m2": row.area_m2,
                    "priority": row.priority,
                    "assigned_drone_uuid": row.assigned_drone_uuid,
                    "search_altitude_m": row.search_altitude_m,
                }
                for row in sectors
            ],
            "waypoints": [
                {
                    "sector_id": row.sector_id,
                    "sequence": row.sequence,
                    "position": to_shape(row.position).__geo_interface__,
                    "relative_altitude_m": row.relative_altitude_m,
                    "speed_mps": row.speed_mps,
                    "acceptance_radius_m": row.acceptance_radius_m,
                    "action": row.action,
                    "parameters": row.parameters,
                }
                for row in waypoints
            ],
            "geofences": [
                {
                    "id": row.id,
                    "name": row.name,
                    "type": str(row.fence_type),
                    "boundary": to_shape(row.boundary).__geo_interface__,
                    "min_altitude_m": row.min_altitude_m,
                    "max_altitude_m": row.max_altitude_m,
                    "attributes": row.attributes,
                }
                for row in fences
            ],
        }
    )


def warning_snapshot(report: Any) -> tuple[list[dict[str, Any]], str]:
    warnings = [
        {
            "id": warning_review_id(check),
            "check": check.check,
            "drone": check.drone,
            "reason": check.reason,
            "observed": _json(check.observed),
        }
        for check in report.checks
        if check.status is CheckStatus.WARN
    ]
    return warnings, warning_fingerprint(warnings)


def warning_fingerprint(warnings: list[dict[str, Any]]) -> str:
    return _fingerprint(warnings)


def preflight_fingerprint(report: Any) -> str:
    return _fingerprint(
        {
            "ready": report.ready,
            "checks": [check.as_dict() for check in report.checks],
        }
    )


async def latest_approval(
    session: AsyncSession, mission_id: uuid.UUID
) -> MissionEvent | None:
    result = await session.execute(
        select(MissionEvent)
        .where(
            MissionEvent.mission_id == mission_id,
            MissionEvent.event_type == "MISSION_PLAN_APPROVED",
        )
        .order_by(MissionEvent.occurred_at.desc(), MissionEvent.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()

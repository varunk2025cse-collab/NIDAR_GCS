"""Survivor records and the companion-computer detection intake."""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.responses import FileResponse
from geoalchemy2.shape import to_shape

from app.ai.survivor_event_ingestion import DetectionEvent
from app.api.deps import (
    AdminPrincipal,
    DbSession,
    Services,
    ViewerPrincipal,
    companion_identity,
)
from app.core.config import get_settings
from app.core.enums import SurvivorState
from app.core.exceptions import AuthorizationError, ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.schemas.survivor import (
    DeliveryTaskResponse,
    DetectionEventRequest,
    DetectionIngestResponse,
    DetectionRecordResponse,
    SurvivorConfirmRequest,
    SurvivorDetailResponse,
    SurvivorDuplicateRequest,
    SurvivorEvidenceResponse,
    SurvivorRejectRequest,
    SurvivorResponse,
    SurvivorSummaryResponse,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/survivors", tags=["survivors"])


def _detection_response(services: Services, detection) -> DetectionRecordResponse:
    """A detection, with the airframe that made it named by its operator label."""
    response = DetectionRecordResponse.model_validate(detection)
    response.drone_id = services.fleet.drone_label_for_uuid(detection.drone_uuid)
    return response


@router.post(
    "/events",
    response_model=DetectionIngestResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ingest_detection(
    payload: DetectionEventRequest,
    services: Services,
    session: DbSession,
    authenticated_drone_id: Annotated[str, Depends(companion_identity)],
) -> DetectionIngestResponse:
    """Receive a detection from an onboard perception system.

    Authenticated with a per-drone companion key. The authenticated drone_id
    wins over anything in the body, so a compromised scout cannot post
    detections attributed to another aircraft.

    A rejected detection is recorded with its reason rather than discarded --
    a perception stack that starts producing rejects is a fault worth seeing.
    """
    if payload.drone_id.upper() != authenticated_drone_id:
        logger.warning(
            "detection_drone_id_mismatch",
            authenticated=authenticated_drone_id,
            claimed=payload.drone_id,
        )
        raise AuthorizationError(
            "Detection drone_id does not match the authenticated aircraft",
            details={
                "authenticated_drone_id": authenticated_drone_id,
                "claimed_drone_id": payload.drone_id,
            },
        )

    event = DetectionEvent(
        drone_id=authenticated_drone_id,
        detection_id=payload.detection_id,
        timestamp=payload.timestamp,
        confidence=payload.confidence,
        latitude=payload.latitude,
        longitude=payload.longitude,
        source=payload.source,
        pixel_x=payload.pixel_x,
        pixel_y=payload.pixel_y,
        image_width=payload.image_width,
        image_height=payload.image_height,
        horizontal_fov_deg=payload.horizontal_fov_deg,
        vertical_fov_deg=payload.vertical_fov_deg,
        camera_pitch_deg=payload.camera_pitch_deg,
        reported_accuracy_m=payload.estimated_accuracy_m,
        model_name=payload.model_name,
        model_version=payload.model_version,
        image_reference=payload.image_reference,
        camera_metadata=payload.camera_metadata,
        extra=payload.extra,
        schema_version=payload.schema_version,
        sent_at=payload.sent_at,
        buffered=payload.buffered,
        tracking_id=payload.tracking_id,
        track_frames=payload.track_frames,
        track_best_confidence=payload.track_best_confidence,
        camera_id=payload.camera_id,
        detection_status=payload.detection_status,
        bbox=payload.bbox,
        geolocation_method=payload.geolocation_method,
        vehicle_pose=payload.vehicle_pose.model_dump() if payload.vehicle_pose else None,
        evidence_sha256=payload.evidence_sha256,
    )
    result = await services.ingestion.ingest(session, event)
    return DetectionIngestResponse.model_validate(result.as_dict())


_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png"}


def _evidence_path(drone_id: str, detection_id: str) -> Path:
    if not _SAFE_ID.match(drone_id) or not _SAFE_ID.match(detection_id) or ".." in detection_id:
        raise ValidationError("Invalid drone or detection id for evidence")
    return Path(get_settings().survivor.evidence_dir) / drone_id / detection_id


@router.put("/events/{detection_id}/evidence", status_code=status.HTTP_201_CREATED)
async def upload_evidence(
    detection_id: str,
    request: Request,
    authenticated_drone_id: Annotated[str, Depends(companion_identity)],
    x_evidence_sha256: Annotated[str, Header(alias="X-Evidence-Sha256")],
    content_type: Annotated[str, Header(alias="Content-Type")] = "",
) -> dict[str, object]:
    """Store the evidence image for one of this aircraft's detections.

    Companion-authenticated, bound to the authenticated drone. The SHA-256 is
    checked, so a truncated upload is refused; re-uploading the same image is
    idempotent, a different image under the same id is refused.
    """
    ext = _IMAGE_TYPES.get(content_type.split(";")[0].strip().lower())
    if ext is None:
        raise ValidationError("Evidence must be image/jpeg or image/png")
    body = await request.body()
    limit = get_settings().survivor.max_evidence_bytes
    if not body or len(body) > limit:
        raise ValidationError(f"Evidence must be 1..{limit} bytes")
    digest = hashlib.sha256(body).hexdigest()
    if digest != x_evidence_sha256.lower():
        raise ValidationError("Evidence SHA-256 does not match the uploaded bytes")
    base = _evidence_path(authenticated_drone_id, detection_id)
    path = base.with_suffix(f".{ext}")
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ConflictError("Different evidence already stored for this detection")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(body)
        tmp.replace(path)
    logger.info("evidence_stored", drone_id=authenticated_drone_id,
                detection_id=detection_id, bytes=len(body))
    return {"reference": f"evidence:{authenticated_drone_id}/{detection_id}",
            "sha256": digest, "bytes": len(body)}


@router.get("/evidence/{drone_id}/{detection_id}")
async def get_evidence(drone_id: str, detection_id: str, _: ViewerPrincipal) -> FileResponse:
    base = _evidence_path(drone_id.upper(), detection_id)
    for ext in ("jpg", "png"):
        path = base.with_suffix(f".{ext}")
        if path.exists():
            return FileResponse(path, media_type=f"image/{'jpeg' if ext == 'jpg' else 'png'}")
    raise NotFoundError("No evidence image stored for this detection")


@router.get("", response_model=list[SurvivorResponse])
async def list_survivors(
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
    mission_id: uuid.UUID | None = None,
    state: Annotated[list[SurvivorState] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SurvivorResponse]:
    survivors = await services.survivors.list_survivors(
        session, mission_id=mission_id, states=state, limit=limit, offset=offset
    )
    return [SurvivorResponse.model_validate(s) for s in survivors]


@router.get("/summary", response_model=SurvivorSummaryResponse)
async def survivor_summary(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorSummaryResponse:
    """Counts for the dashboard.

    ``found`` excludes duplicates and rejected records, so the number means
    distinct people located.
    """
    return SurvivorSummaryResponse.model_validate(
        await services.survivors.summary(session, mission_id)
    )


@router.get("/{survivor_id}", response_model=SurvivorDetailResponse)
async def get_survivor(
    survivor_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorDetailResponse:
    """One survivor, with the detections that produced it."""
    survivor = await services.survivors.get(session, survivor_id)
    detections = await services.survivors.detections_for(session, survivor_id)
    tasks = await services.deliveries.tasks_for_survivor(session, survivor_id)
    independent = await services.survivors.independent_sightings(session, survivor)
    shape = to_shape(survivor.location)
    survivor_cfg = get_settings().survivor

    payload = SurvivorResponse.model_validate(survivor).model_dump()
    payload.update(
        {
            "latitude": shape.y,
            "longitude": shape.x,
            "independent_sightings": independent,
            "sightings_required": survivor_cfg.corroborations_for_confirm,
            "independent_gap_s": survivor_cfg.independent_observation_gap_s,
            # Instances, not model_dump(): the dump leaves out the raw event
            # (``payload`` is excluded), and re-validating it would recompute
            # tracking_id, detection_status and camera_id as null.
            "detections": [_detection_response(services, d) for d in detections],
            "delivery_tasks": [
                DeliveryTaskResponse.model_validate(t).model_dump() for t in tasks
            ],
        }
    )
    return SurvivorDetailResponse.model_validate(payload)


@router.get("/{survivor_id}/evidence", response_model=SurvivorEvidenceResponse)
async def survivor_evidence(
    survivor_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorEvidenceResponse:
    """Read-only evidence chain (Stage E5): which detections count and why,
    the counted sightings, what confirmation still needs, the automatic
    re-looks, merges, refused detections nearby and the full timeline."""
    from app.services.survivor_evidence_chain import build_evidence_chain

    survivor = await services.survivors.get(session, survivor_id)
    settings = get_settings()
    chain = await build_evidence_chain(
        session, survivor, config=settings.survivor, fleet=services.fleet,
        relook_max_attempts=settings.survivor.relook_max_attempts)
    return SurvivorEvidenceResponse.model_validate(chain)


@router.get("/{survivor_id}/detections", response_model=list[DetectionRecordResponse])
async def survivor_detections(
    survivor_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> list[DetectionRecordResponse]:
    """The raw evidence behind a survivor record."""
    detections = await services.survivors.detections_for(session, survivor_id)
    return [_detection_response(services, d) for d in detections]


@router.post("/{survivor_id}/confirm", response_model=SurvivorResponse)
async def confirm_survivor(
    survivor_id: uuid.UUID,
    payload: SurvivorConfirmRequest,
    principal: AdminPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorResponse:
    """ADMIN correction only (Stage E2). Survivors are confirmed automatically
    from detection evidence; an unconfirmed one gets an automatic re-look.
    A confirmation made here is recorded with the administrator and is
    **never** detection evidence: no delivery is created from it
    (``app.services.survivor_evidence.detection_confirmed``)."""
    survivor = await services.survivors.get(session, survivor_id)
    survivor = await services.survivors.confirm_manually(
        session, survivor, principal.operator_id, payload.notes
    )
    return SurvivorResponse.model_validate(survivor)


@router.post("/{survivor_id}/reject", response_model=SurvivorResponse)
async def reject_survivor(
    survivor_id: uuid.UUID,
    payload: SurvivorRejectRequest,
    principal: AdminPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorResponse:
    survivor = await services.survivors.get(session, survivor_id)
    survivor = await services.survivors.reject(
        session, survivor, payload.reason, principal.operator_id
    )
    return SurvivorResponse.model_validate(survivor)


@router.post("/{survivor_id}/duplicate", response_model=SurvivorResponse)
async def mark_duplicate(
    survivor_id: uuid.UUID,
    payload: SurvivorDuplicateRequest,
    principal: AdminPrincipal,
    services: Services,
    session: DbSession,
) -> SurvivorResponse:
    """Merge two records that turned out to be the same person.

    The detections move to the primary record, so no evidence is lost.
    """
    survivor = await services.survivors.get(session, survivor_id)
    primary = await services.survivors.get(session, payload.primary_survivor_id)
    survivor = await services.survivors.mark_duplicate(
        session, survivor, primary, principal.operator_id
    )
    return SurvivorResponse.model_validate(survivor)


@router.get("/geojson/{mission_id}")
async def survivors_geojson(
    mission_id: uuid.UUID,
    _: ViewerPrincipal,
    services: Services,
    session: DbSession,
) -> dict:
    return await services.survivors.geojson(session, mission_id)

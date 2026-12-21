"""Camera inventory, video-gateway supervision and playback admission.

The dashboard shows live feeds from the scout and delivery cameras. FastAPI is
the wrong place to relay that video: an H.264 stream from three aircraft would
saturate the event loop that is also supervising flight, and every relay hop
adds latency to the picture an operator is using to make decisions.

So the split is:

* **Video transport** -- the camera publishes RTSP to a MediaMTX gateway on
  its own companion computer, and the browser plays it from there as WebRTC
  (WHEP). Video never passes through this backend.
* **Video state and admission** -- which cameras exist, which gateway serves
  them, whether the gateway is actually receiving media, and whether a given
  operator may open a given stream. That is what this service owns.

State comes from measurement: a TCP probe of the RTSP source, and the
gateway's own status API (publisher online, video track, inbound bytes still
growing). A TCP connect alone never makes a camera LIVE. See
:mod:`app.services.video_gateway`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import httpx
import yaml

from app.core.enums import ComponentStatus
from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.services.video_gateway import (
    AuthDecision,
    GatewayAuthRequest,
    GatewayDefinition,
    GatewayTracker,
    PathSample,
    PlaybackTokens,
    PollOutcome,
    VideoState,
    authorize,
)

logger = get_logger(__name__)


class CameraKind(StrEnum):
    VISIBLE = "VISIBLE"
    THERMAL = "THERMAL"
    DEPTH = "DEPTH"
    OTHER = "OTHER"


class StreamProtocol(StrEnum):
    RTSP = "RTSP"
    WEBRTC = "WEBRTC"
    RTP = "RTP"
    HLS = "HLS"
    MJPEG = "MJPEG"


#: Protocols a browser can render without a plugin. WEBRTC means a WHEP
#: endpoint; HLS plays natively only in Safari-family browsers.
BROWSER_PLAYABLE = frozenset({StreamProtocol.WEBRTC, StreamProtocol.HLS, StreamProtocol.MJPEG})


@dataclass(slots=True)
class CameraDefinition:
    """A real camera on a real aircraft."""

    camera_id: str
    drone_id: str
    label: str
    kind: CameraKind = CameraKind.VISIBLE
    protocol: StreamProtocol = StreamProtocol.RTSP
    #: The camera's source stream on the companion computer. Diagnostic only:
    #: it is never handed to the browser as a playback URL, and credentials
    #: in it are redacted before it leaves the backend.
    stream_url: str = ""
    resolution: str | None = None
    framerate: int | None = None
    #: Whether the onboard detector draws on this feed.
    ai_overlay: bool = False
    enabled: bool = True
    attributes: dict[str, Any] = field(default_factory=dict)
    #: The gateway that serves this camera to browsers, and the path on it.
    gateway_id: str | None = None
    gateway_path: str | None = None
    #: Legacy: a fixed browser endpoint with no admission control and no
    #: status API. Still honoured, and reported as unauthenticated.
    playback_protocol: StreamProtocol | None = None
    playback_url: str = ""

    def browser_playback(self) -> tuple[StreamProtocol, str] | None:
        """A fixed (protocol, url) a browser can play, if one is configured."""
        if self.playback_url and self.playback_protocol in BROWSER_PLAYABLE:
            return self.playback_protocol, self.playback_url
        if self.stream_url and self.protocol in BROWSER_PLAYABLE:
            return self.protocol, self.stream_url
        return None


@dataclass(slots=True)
class StreamStatus:
    camera_id: str
    reachable: bool
    status: ComponentStatus
    checked_at: datetime
    latency_ms: float | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "reachable": self.reachable,
            "status": str(self.status),
            "checked_at": self.checked_at.isoformat(),
            "latency_ms": round(self.latency_ms, 1) if self.latency_ms is not None else None,
            "detail": self.detail,
        }


def redact_url(url: str) -> str:
    """The URL with any user:password removed."""
    if not url:
        return url
    parsed = urlparse(url)
    if not parsed.username and not parsed.password:
        return url
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=f"***@{host}"))


class VideoService:
    def __init__(
        self,
        config_file: str = "config/cameras.yaml",
        *,
        secret_key: str = "CHANGE-ME-IN-PRODUCTION",
        token_ttl_s: float = 60.0,
        gateway_api_user: str = "",
        gateway_api_password: str = "",
        gateway_poll_s: float = 2.0,
        media_stale_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config_file = config_file
        self._cameras: dict[str, CameraDefinition] = {}
        self._gateways: dict[str, GatewayDefinition] = {}
        self._status: dict[str, StreamStatus] = {}
        #: Reachability of each legacy direct playback endpoint.
        self._playback_status: dict[str, StreamStatus] = {}
        self._trackers: dict[str, GatewayTracker] = {}
        self._tokens = PlaybackTokens(secret_key, ttl_s=token_ttl_s)
        self._api_user = gateway_api_user
        self._api_password = gateway_api_password
        self._poll_s = gateway_poll_s
        self._stale_s = media_stale_s
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False
        self._check_interval_s = 10.0

    # ------------------------------------------------------------------
    # configuration
    # ------------------------------------------------------------------
    def load(self) -> list[CameraDefinition]:
        path = Path(self._config_file)
        if not path.is_file():
            logger.info("no_camera_configuration", path=str(path))
            self._cameras = {}
            self._gateways = {}
            return []

        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        gateways: dict[str, GatewayDefinition] = {}
        for entry in raw.get("gateways", []) or []:
            gateway = GatewayDefinition(
                gateway_id=str(entry["gateway_id"]),
                api_url=str(entry["api_url"]).rstrip("/"),
                webrtc_url=str(entry["webrtc_url"]).rstrip("/"),
                token_in_query=bool(entry.get("token_in_query", False)),
            )
            gateways[gateway.gateway_id] = gateway

        cameras: dict[str, CameraDefinition] = {}
        for entry in raw.get("cameras", []) or []:
            gateway_id = entry.get("gateway")
            if gateway_id is not None and str(gateway_id) not in gateways:
                raise ValueError(
                    f"camera {entry['camera_id']} names gateway '{gateway_id}', "
                    "which is not declared under gateways:"
                )
            camera = CameraDefinition(
                camera_id=str(entry["camera_id"]),
                drone_id=str(entry["drone_id"]).upper(),
                label=str(entry.get("label", entry["camera_id"])),
                kind=CameraKind(str(entry.get("kind", "VISIBLE")).upper()),
                protocol=StreamProtocol(str(entry.get("protocol", "RTSP")).upper()),
                stream_url=str(entry.get("stream_url", "")),
                resolution=entry.get("resolution"),
                framerate=entry.get("framerate"),
                ai_overlay=bool(entry.get("ai_overlay", False)),
                enabled=bool(entry.get("enabled", True)),
                attributes=entry.get("attributes", {}) or {},
                gateway_id=str(gateway_id) if gateway_id is not None else None,
                gateway_path=(
                    str(entry.get("gateway_path") or _path_of(entry.get("stream_url", "")))
                    if gateway_id is not None else None
                ),
                playback_protocol=(
                    StreamProtocol(str(entry["playback_protocol"]).upper())
                    if entry.get("playback_protocol") else None
                ),
                playback_url=str(entry.get("playback_url", "") or ""),
            )
            if camera.gateway_id is not None and not camera.gateway_path:
                raise ValueError(f"camera {camera.camera_id} needs a gateway_path")
            cameras[camera.camera_id] = camera
        self._gateways = gateways
        self._cameras = cameras
        self._trackers = {
            c.camera_id: GatewayTracker(stale_after_s=self._stale_s)
            for c in cameras.values()
            if c.gateway_id is not None
        }
        logger.info("cameras_loaded", count=len(cameras), gateways=len(gateways))
        return list(cameras.values())

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._running:
            return
        self.load()
        self._running = True
        self._http = httpx.AsyncClient(
            transport=self._transport,
            timeout=httpx.Timeout(1.5),
            auth=(self._api_user, self._api_password) if self._api_user else None,
        )
        self._tasks = [asyncio.create_task(self._probe_loop(), name="video-stream-monitor")]
        if self._trackers:
            self._tasks.append(asyncio.create_task(self._gateway_loop(), name="video-gateway-poll"))

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _probe_loop(self) -> None:
        while self._running:
            try:
                await self.check_all_streams()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.error("stream_monitor_failed", error=str(exc))
            await asyncio.sleep(self._check_interval_s)

    async def _gateway_loop(self) -> None:
        while self._running:
            try:
                await self.poll_gateways()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.error("gateway_poll_failed", error=str(exc))
            await asyncio.sleep(self._poll_s)

    # ------------------------------------------------------------------
    # health: TCP probes
    # ------------------------------------------------------------------
    async def check_all_streams(self) -> list[StreamStatus]:
        results = await asyncio.gather(
            *(self.check_stream(c) for c in self._cameras.values() if c.enabled),
            return_exceptions=True,
        )
        statuses = [r for r in results if isinstance(r, StreamStatus)]
        for status in statuses:
            self._status[status.camera_id] = status

        targets = [
            (camera.camera_id, target)
            for camera in self._cameras.values()
            if camera.enabled
            and camera.gateway_id is None
            and (target := camera.browser_playback()) is not None
        ]
        playback = await asyncio.gather(
            *(self._probe(camera_id, url, protocol) for camera_id, (protocol, url) in targets),
            return_exceptions=True,
        )
        for status in playback:
            if isinstance(status, StreamStatus):
                self._playback_status[status.camera_id] = status
        return statuses

    async def check_stream(self, camera: CameraDefinition) -> StreamStatus:
        """Probe the RTSP source with a real TCP connect.

        Proves the companion computer is listening. It does not prove frames
        are flowing, so it is never enough on its own to call a camera LIVE.
        """
        return await self._probe(camera.camera_id, camera.stream_url, camera.protocol)

    async def _probe(
        self, camera_id: str, url: str, protocol: StreamProtocol
    ) -> StreamStatus:
        now = datetime.now(UTC)
        if not url:
            return StreamStatus(
                camera_id, False, ComponentStatus.UNKNOWN, now,
                detail="No stream URL configured",
            )

        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or _default_port(protocol, parsed.scheme)
        if not host or not port:
            return StreamStatus(
                camera_id, False, ComponentStatus.UNKNOWN, now,
                detail=f"Cannot derive host/port from {redact_url(url)}",
            )

        start = time.perf_counter()
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=2.0
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        except (TimeoutError, OSError) as exc:
            # A timeout's str() is empty, which used to render as
            # "unreachable: " with no reason in the console.
            reason = (
                "no answer within 2 s"
                if isinstance(exc, TimeoutError)
                else (str(exc) or type(exc).__name__)
            )
            return StreamStatus(
                camera_id, False, ComponentStatus.FAILED, now,
                detail=f"Stream endpoint unreachable: {reason}",
            )

        latency = (time.perf_counter() - start) * 1000
        return StreamStatus(
            camera_id, True, ComponentStatus.OK, now, latency_ms=latency
        )

    # ------------------------------------------------------------------
    # health: gateway status API
    # ------------------------------------------------------------------
    async def poll_gateways(self) -> None:
        cameras = [
            c for c in self._cameras.values()
            if c.enabled and c.gateway_id is not None and c.camera_id in self._trackers
        ]
        await asyncio.gather(*(self._poll_camera(c) for c in cameras), return_exceptions=True)

    async def _poll_camera(self, camera: CameraDefinition) -> None:
        assert camera.gateway_id is not None and camera.gateway_path is not None
        gateway = self._gateways[camera.gateway_id]
        tracker = self._trackers[camera.camera_id]
        url = f"{gateway.api_url}/v3/paths/get/{quote(camera.gateway_path, safe='')}"
        client = self._http
        if client is None:
            return
        start = time.perf_counter()
        try:
            response = await client.get(url)
        except httpx.HTTPError as exc:
            tracker.observe(
                PollOutcome.UNREACHABLE, now=time.monotonic(), detail=_http_failure(exc)
            )
            return
        latency_ms = (time.perf_counter() - start) * 1000
        now = time.monotonic()
        if response.status_code == 404:
            tracker.observe(PollOutcome.PATH_NOT_FOUND, now=now, api_latency_ms=latency_ms)
        elif response.status_code in (401, 403):
            tracker.observe(PollOutcome.UNAUTHORIZED, now=now, api_latency_ms=latency_ms)
        elif response.status_code != 200:
            tracker.observe(
                PollOutcome.BAD_RESPONSE, now=now, api_latency_ms=latency_ms,
                detail=f"HTTP {response.status_code}",
            )
        else:
            try:
                sample = PathSample.from_api(response.json())
            except (ValueError, AttributeError, TypeError) as exc:
                tracker.observe(
                    PollOutcome.BAD_RESPONSE, now=now, api_latency_ms=latency_ms,
                    detail=f"unreadable path status ({exc})",
                )
                return
            tracker.observe(PollOutcome.OK, sample, now=now, api_latency_ms=latency_ms)

    # ------------------------------------------------------------------
    # state
    # ------------------------------------------------------------------
    def video_state(self, camera: CameraDefinition) -> tuple[VideoState, str]:
        source = self._status.get(camera.camera_id)
        source_reachable = source.reachable if source else None

        if camera.gateway_id is not None:
            tracker = self._trackers.get(camera.camera_id)
            if tracker is None:
                return VideoState.CONNECTING, "The gateway has not been polled yet."
            return tracker.classify(time.monotonic(), source_reachable=source_reachable)

        direct = camera.browser_playback()
        if direct is None:
            note = "No playback gateway is configured for this camera."
            if source is not None:
                note += (
                    " The RTSP source answers a TCP probe; that proves the port is open,"
                    " not that frames are flowing."
                    if source.reachable else " The RTSP source does not answer either."
                )
            return VideoState.NOT_CONFIGURED, note
        playback = self._playback_status.get(camera.camera_id)
        if playback is not None and not playback.reachable:
            if source is not None and not source.reachable:
                return VideoState.SOURCE_UNREACHABLE, (
                    "Neither the source nor the playback endpoint answers."
                )
            return VideoState.PLAYBACK_ERROR, "The playback endpoint does not answer."
        return VideoState.CONNECTING, (
            "This endpoint has no status API, so only the browser player can confirm frames."
        )

    # ------------------------------------------------------------------
    # playback admission
    # ------------------------------------------------------------------
    def open_session(self, camera_id: str, subject: str) -> dict[str, Any]:
        """What a browser needs to start playing one camera."""
        camera = self.get(camera_id)
        if not camera.enabled:
            raise ConflictError(f"Camera {camera_id} is disabled", details={"camera_id": camera_id})
        if camera.gateway_id is not None:
            gateway = self._gateways[camera.gateway_id]
            assert camera.gateway_path is not None
            token, expires_at = self._tokens.issue(
                camera_id=camera.camera_id,
                gateway_id=gateway.gateway_id,
                path=camera.gateway_path,
                subject=subject,
            )
            url = gateway.whep_url(camera.gateway_path)
            if gateway.token_in_query:
                url = f"{url}?token={quote(token, safe='')}"
            logger.info(
                "video_session_issued", camera_id=camera.camera_id,
                gateway_id=gateway.gateway_id, subject=subject,
            )
            return {
                "camera_id": camera.camera_id,
                "protocol": str(StreamProtocol.WEBRTC),
                "url": url,
                "auth": "TOKEN",
                "token": None if gateway.token_in_query else token,
                "expires_at": datetime.fromtimestamp(expires_at, UTC),
            }
        direct = camera.browser_playback()
        if direct is None:
            raise ConflictError(
                f"Camera {camera_id} has no browser playback configured",
                details={"camera_id": camera_id},
            )
        protocol, url = direct
        return {
            "camera_id": camera.camera_id,
            "protocol": str(protocol),
            "url": url,
            "auth": "NONE",
            "token": None,
            "expires_at": None,
        }

    def authorize_gateway(self, gateway_id: str, request: GatewayAuthRequest) -> AuthDecision:
        """Answer a gateway's admission question (MediaMTX authMethod: http)."""
        if gateway_id not in self._gateways:
            decision = AuthDecision(False, f"unknown gateway '{gateway_id}'")
        else:
            decision = authorize(
                request,
                gateway_id=gateway_id,
                known_paths={
                    c.gateway_path for c in self._cameras.values()
                    if c.gateway_id == gateway_id and c.enabled and c.gateway_path
                },
                tokens=self._tokens,
                api_user=self._api_user,
                api_password=self._api_password,
            )
        if request.action.lower() not in {"api", "metrics"} or not decision.allowed:
            logger.info(
                "video_gateway_auth", gateway_id=gateway_id, action=request.action,
                path=request.path, protocol=request.protocol, ip=request.ip,
                allowed=decision.allowed, reason=decision.reason,
            )
        return decision

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def cameras(self, drone_id: str | None = None) -> list[CameraDefinition]:
        values = list(self._cameras.values())
        if drone_id:
            values = [c for c in values if c.drone_id == drone_id.upper()]
        return values

    def get(self, camera_id: str) -> CameraDefinition:
        camera = self._cameras.get(camera_id)
        if camera is None:
            raise NotFoundError(
                f"Camera {camera_id} is not configured",
                details={"camera_id": camera_id, "known": sorted(self._cameras)},
            )
        return camera

    def describe(self, camera: CameraDefinition) -> dict[str, Any]:
        status = self._status.get(camera.camera_id)
        state, why = self.video_state(camera)
        return {
            "camera_id": camera.camera_id,
            "drone_id": camera.drone_id,
            "label": camera.label,
            "kind": str(camera.kind),
            "protocol": str(camera.protocol),
            "stream_url": redact_url(camera.stream_url),
            "resolution": camera.resolution,
            "framerate": camera.framerate,
            "ai_overlay": camera.ai_overlay,
            "enabled": camera.enabled,
            "attributes": camera.attributes,
            "stream_status": status.as_dict() if status else {
                "camera_id": camera.camera_id,
                "reachable": False,
                "status": str(ComponentStatus.UNKNOWN),
                "checked_at": None,
                "detail": "Stream has not been probed yet",
            },
            "video_state": {"state": str(state), "detail": why},
            "gateway": self._describe_gateway(camera),
            "playback": self._describe_playback(camera),
            "transport_note": (
                "Video goes from the companion computer's gateway straight to the "
                "browser. It does not pass through the GCS backend."
            ),
        }

    def _describe_gateway(self, camera: CameraDefinition) -> dict[str, Any] | None:
        if camera.gateway_id is None:
            return None
        gateway = self._gateways[camera.gateway_id]
        tracker = self._trackers.get(camera.camera_id)
        return {
            "gateway_id": gateway.gateway_id,
            "path": camera.gateway_path,
            "api_url": gateway.api_url,
            "webrtc_url": gateway.webrtc_url,
            **(tracker.metrics() if tracker else {}),
        }

    def _describe_playback(self, camera: CameraDefinition) -> dict[str, Any]:
        if camera.gateway_id is not None:
            return {
                "browser_playable": True,
                "protocol": str(StreamProtocol.WEBRTC),
                # Never a bare URL: the browser asks for a session first.
                "url": None,
                "auth": "TOKEN",
                "session_required": True,
                "status": None,
                "detail": None,
            }
        target = camera.browser_playback()
        if target is None:
            return {
                "browser_playable": False,
                "protocol": None,
                "url": None,
                "auth": None,
                "session_required": False,
                "status": None,
                "detail": (
                    f"{camera.protocol} cannot be decoded by a browser and no playback "
                    "gateway is configured. Declare a gateway for this camera in "
                    "cameras.yaml (see docs/video-gateway.md)."
                ),
            }
        protocol, url = target
        status = self._playback_status.get(camera.camera_id)
        return {
            "browser_playable": True,
            "protocol": str(protocol),
            "url": url,
            "auth": "NONE",
            "session_required": False,
            "status": status.as_dict() if status else None,
            "detail": "Direct endpoint without admission control or a status API.",
        }

    def feed_list(self, drone_id: str | None = None) -> list[dict[str, Any]]:
        return [self.describe(c) for c in self.cameras(drone_id)]

    def summary(self) -> dict[str, Any]:
        statuses = list(self._status.values())
        states: dict[str, int] = {}
        for camera in self._cameras.values():
            if camera.enabled:
                state = str(self.video_state(camera)[0])
                states[state] = states.get(state, 0) + 1
        return {
            "total": len(self._cameras),
            "enabled": sum(1 for c in self._cameras.values() if c.enabled),
            "reachable": sum(1 for s in statuses if s.reachable),
            "unreachable": [s.camera_id for s in statuses if not s.reachable],
            "checked": len(statuses),
            "gateways": len(self._gateways),
            "states": states,
        }


def _http_failure(exc: httpx.HTTPError) -> str:
    """A sentence for an operator, not an exception class name."""
    if isinstance(exc, httpx.TimeoutException):
        return "no answer within 1.5 s"
    if isinstance(exc, httpx.ConnectError):
        return "connection refused or no route to the companion computer"
    return str(exc) or type(exc).__name__


def _path_of(url: str) -> str:
    return urlparse(url).path.strip("/") if url else ""


def _default_port(protocol: StreamProtocol, scheme: str = "") -> int | None:
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return {
        StreamProtocol.RTSP: 554,
        StreamProtocol.HLS: 80,
        StreamProtocol.MJPEG: 80,
        StreamProtocol.WEBRTC: 8889,
    }.get(protocol)

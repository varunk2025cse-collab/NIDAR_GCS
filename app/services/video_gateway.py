"""RTSP-to-WebRTC playback gateway integration.

Video never passes through this process. Each companion computer runs a
MediaMTX gateway next to its cameras: the camera pipeline publishes RTSP to it
on the Pi itself, and the gateway serves the same picture to browsers as
WebRTC (WHEP). This module is the control-plane half of that arrangement:

* **Playback tokens.** A browser may not play a camera without a short-lived
  token issued to a signed-in operator for one camera on one gateway. The
  gateway asks this backend whether to admit each session (MediaMTX
  ``authMethod: http``); that is one small request per session start, not per
  frame.
* **Gateway admission rules** (:func:`authorize`). Publishing and RTSP reads
  are admitted only from the companion computer itself; browser reads need a
  valid token for that exact path; the gateway's status API needs the
  configured API credentials.
* **Media state** (:class:`GatewayTracker`). The backend polls the gateway's
  status API and classifies each camera from what the gateway actually
  measured: whether a publisher is online, whether it has a video track, and
  whether inbound media bytes are still increasing. A TCP connect alone never
  makes a camera LIVE.

What the gateway API cannot say -- decoded frame rate, glass-to-glass latency
-- is measured by the browser player, or not claimed at all.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qs, quote


class VideoState(StrEnum):
    """What the GCS can honestly say about one camera's picture."""

    #: No gateway and no browser-playable endpoint is configured.
    NOT_CONFIGURED = "NOT_CONFIGURED"
    #: Nothing is publishing the camera, or the companion computer is not
    #: answering at all.
    SOURCE_UNREACHABLE = "SOURCE_UNREACHABLE"
    #: A source exists but media has not been confirmed yet.
    CONNECTING = "CONNECTING"
    #: The gateway is receiving media on a path with a video track, and the
    #: amount received is still increasing.
    LIVE = "LIVE"
    #: A source is online but media has stopped arriving.
    STALE = "STALE"
    #: The source is there but cannot be played: gateway API down or refusing
    #: credentials, no video track, browser negotiation failed.
    PLAYBACK_ERROR = "PLAYBACK_ERROR"


#: Video codecs a browser can be handed over WebRTC. H265 decodes only in
#: some browsers and is reported as a caveat, not as a failure.
WEBRTC_VIDEO_CODECS = frozenset({"H264", "VP8", "VP9", "AV1"})
OTHER_VIDEO_CODECS = frozenset({"H265", "MJPEG", "MPEG-4 Video", "MPEG-1/2 Video"})


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
@dataclass(slots=True, frozen=True)
class GatewayDefinition:
    """One MediaMTX instance, normally on one companion computer."""

    gateway_id: str
    #: Control API, e.g. http://192.168.1.11:9997
    api_url: str
    #: WebRTC listener, e.g. http://192.168.1.11:8889
    webrtc_url: str
    #: Put the token in the WHEP URL query instead of an Authorization
    #: header, for gateways whose CORS preflight refuses that header.
    token_in_query: bool = False

    def whep_url(self, path: str) -> str:
        return f"{self.webrtc_url.rstrip('/')}/{quote(path)}/whep"


# ---------------------------------------------------------------------------
# playback tokens
# ---------------------------------------------------------------------------
@dataclass(slots=True, frozen=True)
class PlaybackClaims:
    camera_id: str
    gateway_id: str
    path: str
    subject: str
    expires_at: float


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class PlaybackTokens:
    """Short-lived HMAC tokens that admit one operator to one camera path.

    A token is bound to the camera, the gateway and the gateway path, so a
    token for D1's front camera opens neither D1's thermal camera nor the
    ``front`` path on D2. The gateway checks it only when a session starts;
    an established session is not cut when the token expires.
    """

    def __init__(
        self,
        secret_key: str,
        ttl_s: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Derived, so a leaked playback token says nothing about the key that
        # signs operator sessions.
        self._key = hmac.new(
            secret_key.encode("utf-8"), b"nidar-video-playback-v1", hashlib.sha256
        ).digest()
        self._ttl_s = ttl_s
        self._clock = clock

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    def issue(
        self, *, camera_id: str, gateway_id: str, path: str, subject: str
    ) -> tuple[str, float]:
        expires_at = self._clock() + self._ttl_s
        body = json.dumps(
            {
                "v": 1,
                "cam": camera_id,
                "gw": gateway_id,
                "path": path,
                "sub": subject,
                "exp": round(expires_at, 3),
                "n": secrets.token_urlsafe(8),
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        signature = hmac.new(self._key, body, hashlib.sha256).digest()
        return f"{_b64(body)}.{_b64(signature)}", expires_at

    def verify(self, token: str, *, gateway_id: str, path: str) -> PlaybackClaims | None:
        """The claims if the token is genuine, unexpired and for this path."""
        try:
            body_part, signature_part = token.split(".", 1)
            body = _unb64(body_part)
            signature = _unb64(signature_part)
        except (ValueError, TypeError):
            return None
        expected = hmac.new(self._key, body, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            claims = json.loads(body)
        except ValueError:
            return None
        if not isinstance(claims, dict) or claims.get("v") != 1:
            return None
        try:
            expires_at = float(claims["exp"])
            parsed = PlaybackClaims(
                camera_id=str(claims["cam"]),
                gateway_id=str(claims["gw"]),
                path=str(claims["path"]),
                subject=str(claims["sub"]),
                expires_at=expires_at,
            )
        except (KeyError, TypeError, ValueError):
            return None
        if expires_at <= self._clock():
            return None
        if parsed.gateway_id != gateway_id or parsed.path != path:
            return None
        return parsed


# ---------------------------------------------------------------------------
# gateway admission (MediaMTX authMethod: http)
# ---------------------------------------------------------------------------
@dataclass(slots=True, frozen=True)
class GatewayAuthRequest:
    """The JSON MediaMTX posts to its ``authHTTPAddress``."""

    action: str = ""
    path: str = ""
    protocol: str = ""
    ip: str = ""
    user: str = ""
    password: str = ""
    token: str = ""
    query: str = ""
    id: str | None = None


@dataclass(slots=True, frozen=True)
class AuthDecision:
    allowed: bool
    reason: str
    claims: PlaybackClaims | None = None


def _is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip.strip("[]")).is_loopback
    except ValueError:
        return False


def _presented_tokens(request: GatewayAuthRequest) -> list[str]:
    """Every place a client might have put the token.

    MediaMTX passes a Bearer header through as ``token`` (or, for clients
    that cannot set a header, as the password), and the raw query string.
    """
    found = [request.token, request.password]
    if request.query:
        found.extend(parse_qs(request.query.lstrip("?")).get("token", []))
    return [t for t in found if t]


def authorize(
    request: GatewayAuthRequest,
    *,
    gateway_id: str,
    known_paths: set[str],
    tokens: PlaybackTokens,
    api_user: str,
    api_password: str,
) -> AuthDecision:
    """Decide whether a gateway may admit a client. Deny unless proven."""
    action = request.action.lower()
    protocol = request.protocol.lower()
    local = _is_loopback(request.ip)

    if action in {"api", "metrics"}:
        if api_user and api_password:
            if hmac.compare_digest(request.user.encode(), api_user.encode()) and (
                hmac.compare_digest(request.password.encode(), api_password.encode())
            ):
                return AuthDecision(True, f"{action} with gateway API credentials")
            return AuthDecision(False, f"{action} refused: wrong or missing API credentials")
        if local:
            return AuthDecision(True, f"{action} from the companion computer itself")
        return AuthDecision(False, f"{action} refused: no gateway API credentials configured")

    if action == "publish":
        if not local:
            return AuthDecision(False, "publish refused: only the companion computer may publish")
        if request.path not in known_paths:
            return AuthDecision(
                False, f"publish refused: '{request.path}' is not a configured path"
            )
        return AuthDecision(True, "publish from the companion computer")

    if action in {"read", "playback"}:
        if local and protocol == "rtsp":
            # The onboard detector and any local recorder read RTSP on the Pi.
            return AuthDecision(True, "local RTSP read on the companion computer")
        if request.path not in known_paths:
            return AuthDecision(False, f"read refused: '{request.path}' is not a configured path")
        for candidate in _presented_tokens(request):
            claims = tokens.verify(candidate, gateway_id=gateway_id, path=request.path)
            if claims is not None:
                return AuthDecision(True, f"playback token for {claims.subject}", claims)
        return AuthDecision(False, "read refused: no valid playback token for this path")

    return AuthDecision(False, f"action '{request.action}' is not permitted")


# ---------------------------------------------------------------------------
# media state from the gateway status API
# ---------------------------------------------------------------------------
@dataclass(slots=True, frozen=True)
class PathSample:
    """One read of ``GET /v3/paths/get/{path}``, reduced to what we use."""

    online: bool
    has_source: bool
    source_type: str | None
    inbound_bytes: int | None
    frames_in_error: int | None
    reader_count: int | None
    video_codec: str | None
    width: int | None
    height: int | None
    online_since: str | None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> PathSample:
        # Newer MediaMTX names first, deprecated names as a fallback.
        online = data.get("online", data.get("ready", False))
        inbound = data.get("inboundBytes", data.get("bytesReceived"))
        source = data.get("source") or None
        video_codec = width = height = None
        for track in data.get("tracks2") or []:
            codec = str(track.get("codec", ""))
            if codec in WEBRTC_VIDEO_CODECS or codec in OTHER_VIDEO_CODECS:
                props = track.get("codecProps") or {}
                video_codec = codec
                width = _int_or_none(props.get("width"))
                height = _int_or_none(props.get("height"))
                break
        if video_codec is None:
            for codec in data.get("tracks") or []:
                if str(codec) in WEBRTC_VIDEO_CODECS or str(codec) in OTHER_VIDEO_CODECS:
                    video_codec = str(codec)
                    break
        readers = data.get("readerCount")
        if readers is None and isinstance(data.get("readers"), list):
            readers = len(data["readers"])
        return cls(
            online=bool(online),
            has_source=source is not None,
            source_type=str(source.get("type")) if isinstance(source, dict) else None,
            inbound_bytes=_int_or_none(inbound),
            frames_in_error=_int_or_none(data.get("inboundFramesInError")),
            reader_count=_int_or_none(readers),
            video_codec=video_codec,
            width=width,
            height=height,
            online_since=data.get("onlineTime") or data.get("readyTime"),
        )


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class PollOutcome(StrEnum):
    OK = "OK"
    PATH_NOT_FOUND = "PATH_NOT_FOUND"
    UNAUTHORIZED = "UNAUTHORIZED"
    UNREACHABLE = "UNREACHABLE"
    BAD_RESPONSE = "BAD_RESPONSE"


@dataclass(slots=True)
class GatewayTracker:
    """Media state of one camera path, built from successive gateway polls.

    ``LIVE`` needs two polls: one to see a byte count and a later one to see
    it grow. A single poll can only ever say CONNECTING.
    """

    stale_after_s: float = 5.0
    outcome: PollOutcome | None = None
    outcome_detail: str | None = None
    sample: PathSample | None = None
    polled_at: float | None = None  # monotonic
    polled_wall: datetime | None = None
    api_latency_ms: float | None = None
    last_bytes: int | None = None
    #: When inbound bytes were last seen to increase (monotonic / wall).
    media_at: float | None = None
    media_wall: datetime | None = None
    bitrate_kbps: float | None = None
    frames_in_error_delta: int = 0
    _bytes_at: float | None = field(default=None, repr=False)

    def observe(
        self,
        outcome: PollOutcome,
        sample: PathSample | None = None,
        *,
        now: float,
        wall: datetime | None = None,
        detail: str | None = None,
        api_latency_ms: float | None = None,
    ) -> None:
        self.outcome = outcome
        self.outcome_detail = detail
        self.polled_at = now
        self.polled_wall = wall or datetime.now(UTC)
        self.api_latency_ms = api_latency_ms
        if outcome is not PollOutcome.OK or sample is None:
            self.sample = None
            self.last_bytes = None
            self._bytes_at = None
            self.bitrate_kbps = None
            return

        previous = self.sample
        self.sample = sample
        if not sample.online or sample.inbound_bytes is None:
            self.last_bytes = None
            self._bytes_at = None
            self.bitrate_kbps = None
            return

        if previous is not None and previous.frames_in_error is not None and (
            sample.frames_in_error is not None
        ):
            self.frames_in_error_delta = max(0, sample.frames_in_error - previous.frames_in_error)

        if self.last_bytes is not None and self._bytes_at is not None:
            grown = sample.inbound_bytes - self.last_bytes
            elapsed = now - self._bytes_at
            if grown > 0:
                self.media_at = now
                self.media_wall = self.polled_wall
                if elapsed > 0:
                    self.bitrate_kbps = grown * 8 / 1000 / elapsed
            elif grown < 0:
                # Counter reset: the publisher reconnected. Start measuring again.
                self.media_at = None
                self.bitrate_kbps = None
            else:
                self.bitrate_kbps = 0.0
        self.last_bytes = sample.inbound_bytes
        self._bytes_at = now

    def classify(self, now: float, *, source_reachable: bool | None) -> tuple[VideoState, str]:
        """The state and a sentence saying why."""
        if self.outcome is None or self.polled_at is None:
            return VideoState.CONNECTING, "The gateway has not been polled yet."
        if now - self.polled_at > max(self.stale_after_s * 2, 10.0):
            return VideoState.STALE, "Gateway status has not been refreshed recently."

        if self.outcome is PollOutcome.UNREACHABLE:
            if source_reachable:
                return VideoState.PLAYBACK_ERROR, (
                    "The RTSP source answers but the gateway status API does not"
                    + (f": {self.outcome_detail}" if self.outcome_detail else ".")
                )
            return VideoState.SOURCE_UNREACHABLE, (
                "The companion computer's gateway is unreachable"
                + (f": {self.outcome_detail}" if self.outcome_detail else ".")
            )
        if self.outcome is PollOutcome.UNAUTHORIZED:
            return VideoState.PLAYBACK_ERROR, (
                "The gateway refused the backend's API credentials. Check "
                "VIDEO_GATEWAY_API_USER/PASSWORD and the gateway's auth hook."
            )
        if self.outcome is PollOutcome.BAD_RESPONSE:
            return VideoState.PLAYBACK_ERROR, (
                "The gateway status API answered unexpectedly"
                + (f": {self.outcome_detail}" if self.outcome_detail else ".")
            )
        if self.outcome is PollOutcome.PATH_NOT_FOUND or self.sample is None:
            return VideoState.SOURCE_UNREACHABLE, (
                "The gateway is up, but nothing is publishing this camera."
            )

        s = self.sample
        if not s.online:
            if s.has_source:
                return VideoState.CONNECTING, "The gateway is connecting to the camera source."
            return VideoState.SOURCE_UNREACHABLE, (
                "The gateway is up, but nothing is publishing this camera."
            )
        if s.video_codec is None:
            return VideoState.PLAYBACK_ERROR, "The source is online but carries no video track."
        if self.media_at is None:
            return VideoState.CONNECTING, (
                "Source online; measuring whether media is arriving at the gateway."
            )
        silent = now - self.media_at
        if silent > self.stale_after_s:
            return VideoState.STALE, f"No media has reached the gateway for {silent:.0f} s."
        note = "Gateway is receiving media."
        if s.video_codec not in WEBRTC_VIDEO_CODECS:
            note += f" {s.video_codec} may not decode in every browser."
        if self.frames_in_error_delta:
            note += f" {self.frames_in_error_delta} frames arrived in error since the last poll."
        return VideoState.LIVE, note

    def metrics(self) -> dict[str, Any]:
        s = self.sample
        return {
            "poll": str(self.outcome) if self.outcome else None,
            "polled_at": self.polled_wall.isoformat() if self.polled_wall else None,
            "api_latency_ms": round(self.api_latency_ms, 1) if self.api_latency_ms else None,
            "online": s.online if s else None,
            "online_since": s.online_since if s else None,
            "source_type": s.source_type if s else None,
            "video_codec": s.video_codec if s else None,
            "width": s.width if s else None,
            "height": s.height if s else None,
            "inbound_bytes": s.inbound_bytes if s else None,
            "bitrate_kbps": round(self.bitrate_kbps, 1) if self.bitrate_kbps is not None else None,
            "last_media_at": self.media_wall.isoformat() if self.media_wall else None,
            "frames_in_error": s.frames_in_error if s else None,
            "readers": s.reader_count if s else None,
            # The gateway API does not report frame rate. The browser player
            # measures decoded fps; nothing here estimates it.
            "fps": None,
        }

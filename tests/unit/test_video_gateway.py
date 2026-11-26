"""Video gateway: playback tokens, admission rules and measured media state.

No network, no gateway and no camera: the MediaMTX status API is replaced
with an httpx MockTransport serving recorded-shape JSON. These tests prove the
GCS logic, not that any real camera or gateway works.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from app.core.exceptions import ConflictError
from app.services.video_gateway import (
    GatewayAuthRequest,
    GatewayTracker,
    PathSample,
    PlaybackTokens,
    PollOutcome,
    VideoState,
    authorize,
)
from app.services.video_service import VideoService, redact_url

SECRET = "unit-test-secret-key"


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------
def test_token_round_trip_binds_camera_gateway_and_path() -> None:
    tokens = PlaybackTokens(SECRET, ttl_s=60)
    token, _ = tokens.issue(camera_id="d1-front", gateway_id="d1", path="front", subject="op")
    claims = tokens.verify(token, gateway_id="d1", path="front")
    assert claims is not None
    assert (claims.camera_id, claims.subject) == ("d1-front", "op")
    assert tokens.verify(token, gateway_id="d1", path="thermal") is None
    assert tokens.verify(token, gateway_id="d2", path="front") is None


def test_token_expires() -> None:
    clock = Clock()
    tokens = PlaybackTokens(SECRET, ttl_s=60, clock=clock)
    token, expires_at = tokens.issue(camera_id="c", gateway_id="g", path="p", subject="s")
    assert expires_at == clock.t + 60
    clock.t += 59
    assert tokens.verify(token, gateway_id="g", path="p") is not None
    clock.t += 2
    assert tokens.verify(token, gateway_id="g", path="p") is None


def test_tampered_or_foreign_token_is_refused() -> None:
    tokens = PlaybackTokens(SECRET)
    token, _ = tokens.issue(camera_id="c", gateway_id="g", path="p", subject="s")
    body, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["path"] = "other"
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    assert tokens.verify(f"{forged}.{sig}", gateway_id="g", path="other") is None
    other_key = PlaybackTokens("a-different-secret")
    assert other_key.verify(token, gateway_id="g", path="p") is None
    for junk in ["", "abc", "a.b", "....", "%%%.%%%"]:
        assert tokens.verify(junk, gateway_id="g", path="p") is None


# ---------------------------------------------------------------------------
# admission
# ---------------------------------------------------------------------------
def _authorize(req: GatewayAuthRequest, tokens: PlaybackTokens | None = None, **kw):
    return authorize(
        req,
        gateway_id="d1",
        known_paths={"front", "thermal"},
        tokens=tokens or PlaybackTokens(SECRET),
        api_user=kw.get("api_user", "gcs"),
        api_password=kw.get("api_password", "pw"),
    )


def test_publish_only_from_the_companion_computer_and_only_known_paths() -> None:
    assert _authorize(GatewayAuthRequest(action="publish", path="front", ip="127.0.0.1")).allowed
    assert _authorize(GatewayAuthRequest(action="publish", path="front", ip="::1")).allowed
    remote = GatewayAuthRequest(action="publish", path="front", ip="192.168.1.50")
    assert not _authorize(remote).allowed
    assert not _authorize(GatewayAuthRequest(action="publish", path="evil", ip="127.0.0.1")).allowed


def test_local_rtsp_read_is_allowed_for_the_onboard_detector() -> None:
    req = GatewayAuthRequest(action="read", path="front", protocol="rtsp", ip="127.0.0.1")
    assert _authorize(req).allowed
    remote = GatewayAuthRequest(action="read", path="front", protocol="rtsp", ip="192.168.1.50")
    assert not _authorize(remote).allowed


@pytest.mark.parametrize("where", ["token", "password", "query"])
def test_browser_read_needs_a_token_for_that_path(where: str) -> None:
    tokens = PlaybackTokens(SECRET)
    token, _ = tokens.issue(camera_id="d1-front", gateway_id="d1", path="front", subject="op")
    fields = {"token": token} if where == "token" else (
        {"user": "x", "password": token} if where == "password" else {"query": f"token={token}"}
    )
    base = {"action": "read", "protocol": "webrtc", "ip": "192.168.1.50"}
    ok = _authorize(GatewayAuthRequest(path="front", **base, **fields), tokens)
    assert ok.allowed and ok.claims is not None and ok.claims.subject == "op"
    assert not _authorize(GatewayAuthRequest(path="thermal", **base, **fields), tokens).allowed
    assert not _authorize(GatewayAuthRequest(path="front", **base), tokens).allowed


def test_gateway_api_needs_the_configured_credentials() -> None:
    good = GatewayAuthRequest(action="api", user="gcs", password="pw", ip="192.168.1.2")
    assert _authorize(good).allowed
    wrong = GatewayAuthRequest(action="api", user="gcs", password="no", ip="192.168.1.2")
    assert not _authorize(wrong).allowed
    # With no credentials configured, only the Pi itself may use its API.
    none = {"api_user": "", "api_password": ""}
    assert _authorize(GatewayAuthRequest(action="api", ip="127.0.0.1"), **none).allowed
    assert not _authorize(GatewayAuthRequest(action="api", ip="192.168.1.2"), **none).allowed


def test_unknown_actions_are_refused() -> None:
    assert not _authorize(GatewayAuthRequest(action="pprof", ip="127.0.0.1")).allowed
    assert not _authorize(GatewayAuthRequest(action="", ip="127.0.0.1")).allowed


# ---------------------------------------------------------------------------
# media state
# ---------------------------------------------------------------------------
def _path(online: bool = True, inbound: int = 0, *, codec: str | None = "H264", source: bool = True,
          deprecated: bool = False) -> dict:
    tracks2 = [{"codec": codec, "codecProps": {"width": 1280, "height": 720}}] if codec else []
    if deprecated:
        return {"ready": online, "bytesReceived": inbound, "tracks": [codec] if codec else [],
                "source": {"type": "rpiCameraSource", "id": ""} if source else None, "readers": []}
    return {
        "name": "front", "online": online, "inboundBytes": inbound, "tracks2": tracks2,
        "source": {"type": "rtspSession", "id": "x"} if source else None,
        "readerCount": 1, "inboundFramesInError": 0, "onlineTime": "2026-11-25T10:00:00Z",
    }


def test_path_sample_reads_new_and_deprecated_fields() -> None:
    new = PathSample.from_api(_path(inbound=42))
    assert (new.online, new.inbound_bytes, new.video_codec) == (True, 42, "H264")
    assert (new.width, new.height) == (1280, 720)
    old = PathSample.from_api(_path(inbound=7, deprecated=True))
    assert (old.online, old.inbound_bytes, old.video_codec) == (True, 7, "H264")
    assert old.reader_count == 0


def test_a_single_poll_never_makes_a_camera_live() -> None:
    t = GatewayTracker(stale_after_s=5)
    assert t.classify(0, source_reachable=True)[0] is VideoState.CONNECTING
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=10_000)), now=0)
    assert t.classify(0, source_reachable=True)[0] is VideoState.CONNECTING


def test_growing_bytes_make_it_live_and_flat_bytes_make_it_stale() -> None:
    t = GatewayTracker(stale_after_s=5)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=10_000)), now=0)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=260_000)), now=2)
    state, _ = t.classify(2, source_reachable=True)
    assert state is VideoState.LIVE
    assert t.bitrate_kbps == pytest.approx(1000.0)
    for now in (4, 6):
        t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=260_000)), now=now)
    assert t.classify(6, source_reachable=True)[0] is VideoState.LIVE  # 4 s silent
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=260_000)), now=8)
    state, why = t.classify(8, source_reachable=True)
    assert state is VideoState.STALE and "6 s" in why


def test_counter_reset_restarts_measurement() -> None:
    t = GatewayTracker()
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=1000)), now=0)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=5000)), now=2)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=100)), now=4)
    assert t.classify(4, source_reachable=True)[0] is VideoState.CONNECTING


@pytest.mark.parametrize(
    ("outcome", "sample", "source_reachable", "expected"),
    [
        (PollOutcome.UNREACHABLE, None, False, VideoState.SOURCE_UNREACHABLE),
        (PollOutcome.UNREACHABLE, None, None, VideoState.SOURCE_UNREACHABLE),
        (PollOutcome.UNREACHABLE, None, True, VideoState.PLAYBACK_ERROR),
        (PollOutcome.UNAUTHORIZED, None, True, VideoState.PLAYBACK_ERROR),
        (PollOutcome.BAD_RESPONSE, None, True, VideoState.PLAYBACK_ERROR),
        (PollOutcome.PATH_NOT_FOUND, None, True, VideoState.SOURCE_UNREACHABLE),
        (PollOutcome.OK, _path(online=False, source=False), True, VideoState.SOURCE_UNREACHABLE),
        (PollOutcome.OK, _path(online=False, source=True), True, VideoState.CONNECTING),
        (PollOutcome.OK, _path(codec=None), True, VideoState.PLAYBACK_ERROR),
    ],
)
def test_classification(outcome, sample, source_reachable, expected) -> None:
    t = GatewayTracker()
    t.observe(outcome, PathSample.from_api(sample) if sample else None, now=0)
    assert t.classify(0, source_reachable=source_reachable)[0] is expected


def test_old_gateway_status_is_reported_stale() -> None:
    t = GatewayTracker(stale_after_s=5)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=1)), now=0)
    t.observe(PollOutcome.OK, PathSample.from_api(_path(inbound=2)), now=1)
    assert t.classify(30, source_reachable=True)[0] is VideoState.STALE


# ---------------------------------------------------------------------------
# service with a mocked gateway API
# ---------------------------------------------------------------------------
CONFIG = """
gateways:
  - gateway_id: d1
    api_url: "http://gw-d1:9997"
    webrtc_url: "http://gw-d1:8889/"
  - gateway_id: q
    api_url: "http://gw-q:9997"
    webrtc_url: "http://gw-q:8889"
    token_in_query: true
cameras:
  - camera_id: d1-front
    drone_id: d1
    label: D1 front
    kind: VISIBLE
    stream_url: "rtsp://admin:hunter2@127.0.0.1:1/front"
    gateway: d1
  - camera_id: d1-thermal
    drone_id: D1
    label: D1 thermal
    kind: THERMAL
    stream_url: "rtsp://127.0.0.1:1/thermal"
    gateway: d1
    gateway_path: thermal
  - camera_id: q-front
    drone_id: D2
    label: Q
    stream_url: "rtsp://127.0.0.1:1/front"
    gateway: q
  - camera_id: legacy
    drone_id: D3
    label: legacy
    stream_url: "rtsp://127.0.0.1:1/x"
    playback_protocol: WEBRTC
    playback_url: "http://127.0.0.1:1/x/whep"
  - camera_id: bare
    drone_id: D3
    label: bare
    stream_url: "rtsp://127.0.0.1:1/y"
"""


class FakeGateway:
    """Serves /v3/paths/get/<name> from a dict; records what it was sent."""

    def __init__(self) -> None:
        self.paths: dict[str, dict] = {}
        self.status_override: int | None = None
        self.auth_headers: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.auth_headers.append(request.headers.get("authorization"))
        if self.status_override:
            return httpx.Response(self.status_override)
        name = request.url.path.rsplit("/", 1)[-1]
        if request.url.host == "gw-q":
            raise httpx.ConnectError("connection refused")
        if name not in self.paths:
            return httpx.Response(404, json={"status": "error", "error": "path not found"})
        return httpx.Response(200, json=self.paths[name])


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def service(tmp_path: Path, gateway: FakeGateway) -> VideoService:
    path = tmp_path / "cameras.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    svc = VideoService(
        str(path), secret_key=SECRET, gateway_api_user="gcs", gateway_api_password="pw",
        media_stale_s=5,
    )
    svc.load()
    svc._http = httpx.AsyncClient(transport=httpx.MockTransport(gateway), auth=("gcs", "pw"))
    return svc


def _state(svc: VideoService, camera_id: str) -> str:
    return svc.describe(svc.get(camera_id))["video_state"]["state"]


async def test_service_follows_the_gateway_from_absent_to_live(service, gateway) -> None:
    assert _state(service, "d1-front") == "CONNECTING"  # not polled yet
    await service.poll_gateways()
    assert _state(service, "d1-front") == "SOURCE_UNREACHABLE"  # 404: nothing publishing
    assert _state(service, "q-front") == "SOURCE_UNREACHABLE"  # gateway down, source not probed
    gateway.paths["front"] = _path(inbound=1000)
    await service.poll_gateways()
    assert _state(service, "d1-front") == "CONNECTING"
    gateway.paths["front"] = _path(inbound=90_000)
    await service.poll_gateways()
    described = service.describe(service.get("d1-front"))
    assert described["video_state"]["state"] == "LIVE"
    assert described["gateway"]["width"] == 1280
    assert described["gateway"]["fps"] is None  # the gateway API does not report it
    assert described["gateway"]["last_media_at"] is not None
    assert all(h and h.startswith("Basic ") for h in gateway.auth_headers)


async def test_gateway_refusing_credentials_is_a_playback_error(service, gateway) -> None:
    gateway.status_override = 401
    await service.poll_gateways()
    assert _state(service, "d1-front") == "PLAYBACK_ERROR"


def test_inventory_never_exposes_raw_playback_or_credentials(service) -> None:
    d = service.describe(service.get("d1-front"))
    assert d["stream_url"] == "rtsp://***@127.0.0.1:1/front"
    assert "hunter2" not in json.dumps(d, default=str)
    assert d["playback"]["url"] is None and d["playback"]["session_required"] is True
    assert d["gateway"]["path"] == "front"  # defaulted from stream_url
    bare = service.describe(service.get("bare"))
    assert bare["video_state"]["state"] == "NOT_CONFIGURED"
    assert bare["playback"]["browser_playable"] is False


def test_session_token_is_accepted_by_that_gateway_only(service) -> None:
    session = service.open_session("d1-front", "commander")
    assert session["url"] == "http://gw-d1:8889/front/whep"
    assert session["auth"] == "TOKEN" and session["token"]
    read = {"action": "read", "protocol": "webrtc", "ip": "192.168.1.50", "token": session["token"]}
    assert service.authorize_gateway("d1", GatewayAuthRequest(path="front", **read)).allowed
    assert not service.authorize_gateway("d1", GatewayAuthRequest(path="thermal", **read)).allowed
    assert not service.authorize_gateway("q", GatewayAuthRequest(path="front", **read)).allowed
    assert not service.authorize_gateway("nope", GatewayAuthRequest(path="front", **read)).allowed


def test_token_in_query_gateway(service) -> None:
    session = service.open_session("q-front", "op")
    assert session["token"] is None and "/front/whep?token=" in session["url"]


def test_legacy_and_unconfigured_sessions(service) -> None:
    legacy = service.open_session("legacy", "op")
    assert legacy["auth"] == "NONE" and legacy["url"] == "http://127.0.0.1:1/x/whep"
    with pytest.raises(ConflictError):
        service.open_session("bare", "op")


def test_camera_naming_an_undeclared_gateway_is_a_config_error(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    path.write_text(
        "cameras:\n  - {camera_id: a, drone_id: D1, label: a, gateway: missing}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing"):
        VideoService(str(path)).load()


def test_redact_url() -> None:
    assert redact_url("rtsp://u:p@10.0.0.1:8554/a") == "rtsp://***@10.0.0.1:8554/a"
    assert redact_url("rtsp://10.0.0.1:8554/a") == "rtsp://10.0.0.1:8554/a"
    assert redact_url("") == ""


def test_shipped_camera_config_loads() -> None:
    svc = VideoService("config/cameras.yaml")
    cameras = svc.load()
    assert {c.camera_id for c in cameras} == {"d1-front", "d1-thermal", "d2-front", "d3-front"}
    assert all(c.gateway_id and c.gateway_path for c in cameras)
    assert {c.kind.value for c in cameras} == {"VISIBLE", "THERMAL"}

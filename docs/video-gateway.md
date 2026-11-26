# Video gateway: cameras from companion computer to operator console

Status: **software implemented and unit-tested; not yet run against a real
gateway, camera or aircraft.** Nothing in this document is hardware
validation. Section 7 is the checklist that would make it so.

## 1. Audit (before this change)

| Area | State before | Notes |
|---|---|---|
| Camera inventory (`config/cameras.yaml`) | **Works** | 4 cameras: D1 RGB + thermal, D2 RGB, D3 RGB. `kind` distinguishes RGB/THERMAL. |
| Camera → aircraft mapping | **Works** | `drone_id` per camera; the console groups and labels by it. |
| RTSP source config | **Works** | `stream_url` per camera, pointing at the Pi. |
| Reachability probe | **Partial** | TCP connect to the RTSP port every 10 s. Proves a listener, not media. Reported as such. |
| Browser playback | **Partial** | The player (WHEP / MJPEG / native HLS) only calls a feed live on decoded frames, but **no camera had a playback endpoint configured**, so every tile showed "not configured". |
| Gateway | **Missing** | No gateway config, no admission control. A configured `playback_url` would have been an open, unauthenticated WHEP URL handed to the browser. |
| Video metrics | **Partial** | Browser counted frames and last-frame time. No FPS, no latency, no gateway-side media measurement. |
| Raw URLs | **Gap** | `stream_url` (RTSP, possibly with credentials) was returned to the browser verbatim. |
| States | **Partial** | Player states existed, but not the operational vocabulary (SOURCE_UNREACHABLE / CONNECTING / LIVE / STALE / PLAYBACK_ERROR / NOT_CONFIGURED). |
| Layouts 2×2 / 1+3 / Single, selection, diagnostics panel | **Works** | Unchanged by this work. |
| AI overlay | **Missing** | Only a flag saying the Pi burns boxes into its own stream. The console drew nothing. |
| Detection evidence → Survivors | **Partial** | The camera panel listed survivor *events* for the aircraft; detections themselves carry `camera_metadata`, pixel and image size, but nothing used them per camera. Survivors workspace already shows evidence images with the reported pixel. |
| Companion integration | **Partial** | Detection ingestion is complete and authenticated per drone. No camera-side integration existed. |

## 2. Architecture

```
 Raspberry Pi (one per aircraft)                         Ground station
 ┌─────────────────────────────────────────┐            ┌──────────────────────────────┐
 │ CSI camera ─► MediaMTX ◄─ ffmpeg ◄─ UVC  │  WebRTC    │ Browser (operator console)   │
 │  (rpiCamera)  │  :8889 WHEP ────────────┼───────────►│  plays video, counts frames, │
 │               │  :8554 RTSP ◄─ detector │  (video)   │  measures fps / latency      │
 │               │  :9997 API ─────────────┼──┐         │        ▲ token     │ session │
 │               │  auth hook ─────────────┼─┐│         │        │           ▼         │
 └───────────────┼─────────────────────────┘ ││ control │ FastAPI backend (no video)   │
                 │                           │└────────►│  polls gateway status API    │
                 └───────────────────────────┴─────────►│  answers admission requests  │
                                                        └──────────────────────────────┘
```

* **Video never enters FastAPI.** MediaMTX runs on each companion computer,
  next to its cameras, and serves WebRTC straight to the browser. The backend
  handles one small admission request per session start and a status poll
  every 2 s per camera.
* **Why MediaMTX on the Pi:** RTSP→WebRTC with no transcoding when the camera
  already produces H.264; native Raspberry Pi camera support; an HTTP auth
  hook and a status API we can build on. Running it on the Pi keeps the
  detector's RTSP read local and sends exactly one encoded stream per viewer
  over the radio link.
* **Why WebRTC (WHEP):** sub-second transport latency in every current
  browser with no plugin or player library. HLS adds seconds; MJPEG costs
  several times the bandwidth.

### Files

| File | Role |
|---|---|
| `app/services/video_gateway.py` | Playback tokens, admission rules, gateway status → state classification. Pure logic. |
| `app/services/video_service.py` | Camera/gateway config, TCP probes, gateway polling, sessions, API descriptions. |
| `app/api/system.py` | `POST /video/cameras/{id}/session`, `POST /video/gateways/{id}/auth`, `GET /video/detections/recent`. |
| `config/cameras.yaml` | Cameras and one gateway per companion computer. |
| `deploy/mediamtx/mediamtx.yml` | Gateway config for a Pi (D1 shown). |
| `frontend/src/video/player.tsx` | WHEP client with Bearer token, WHEP DELETE on teardown, fps and WebRTC stats. |
| `frontend/src/lib/videoState.ts` | Tile state from backend + player; overlay selection and placement. |
| `frontend/src/workspaces/Cameras.tsx` | Existing camera wall, now wired to the above. |

## 3. States

The backend and the browser each observe the camera. A tile shows one state:

| State | Meaning | Who decides |
|---|---|---|
| `NOT_CONFIGURED` | No gateway or browser endpoint declared for the camera. | config |
| `SOURCE_UNREACHABLE` | Gateway answers but nothing is publishing the path (API 404 / publisher offline), or the Pi does not answer at all. | backend |
| `CONNECTING` | A source exists but media is not yet confirmed: first gateway poll, gateway still pulling, or the browser negotiating. | backend / browser |
| `LIVE` | **Frames decoded in this browser within the last 3 s.** | browser only |
| `STALE` | Frames stopped in the browser, or the gateway's inbound byte count stopped growing for `VIDEO_MEDIA_STALE_S`. | browser / backend |
| `PLAYBACK_ERROR` | Source present but unplayable: gateway API down while RTSP answers, gateway refuses the backend's credentials, no video track, WHEP refused, ICE failed. | backend / browser |
| `PAUSED` | The operator paused the tile. | operator |

LIVE is never derived from a TCP connect. The backend's own "gateway is
receiving media" needs **two** polls showing the inbound byte count rising on
a path with a video track; even then the tile says CONNECTING until this
browser decodes a frame.

### Metrics

| Metric | Source | Caveat |
|---|---|---|
| Connection state | browser + gateway API | |
| Frames decoded, last-frame time | browser (`requestVideoFrameCallback`) | Arrival time at the console; streams carry no readable capture time. |
| FPS | browser, decoded frames in the last second | Gateway API does not report FPS. |
| Resolution | browser (decoded) and gateway (`tracks2[].codecProps`) | |
| Latency | browser WebRTC stats: jitter-buffer delay + RTT/2 | Transport estimate. **Not glass-to-glass.** |
| Packets lost, frames dropped | browser WebRTC stats | |
| Inbound bitrate, last media at gateway, frames in error, readers | gateway API, every 2 s | Resolution of "last media" is the poll interval. |

## 4. Security

* **No raw source URLs for playback.** Gateway cameras return
  `playback.url = null`; the browser must `POST /video/cameras/{id}/session`
  (any signed-in role) to get the WHEP URL and a token. `stream_url` is still
  shown for diagnostics, with any `user:password` redacted.
* **Playback tokens:** HMAC-SHA256 with a key derived from `SECRET_KEY`;
  bound to camera, gateway and path; valid 60 s for *starting* a session
  (`VIDEO_PLAYBACK_TOKEN_TTL_S`). A token for D1 `/front` opens neither D1
  `/thermal` nor D2 `/front`. Sent as `Authorization: Bearer` on the WHEP
  POST (or in the query string if a gateway sets `token_in_query: true`).
* **Gateway admission** (`authorize()`), deny by default:
  * `publish` only from the Pi's loopback, only to configured paths;
  * `read` over RTSP only from the Pi's loopback (the onboard detector);
  * `read` over WebRTC only with a valid token for that path;
  * `api` / `metrics` only with `VIDEO_GATEWAY_API_USER/PASSWORD`;
  * anything else refused. Refusals are logged.
* **Fail closed:** if the backend is down, gateways admit no new sessions.
* **Not encrypted:** WebRTC media is DTLS-SRTP encrypted by the protocol,
  but the WHEP signalling and auth hook run over plain HTTP on the mission
  LAN. If the LAN is not trusted, enable `webrtcEncryption` with a
  certificate and put the backend behind HTTPS.

## 5. Configuration

`config/cameras.yaml`:

```yaml
gateways:
  - gateway_id: d1
    api_url: "http://192.168.1.11:9997"
    webrtc_url: "http://192.168.1.11:8889"
cameras:
  - camera_id: d1-thermal
    drone_id: D1
    kind: THERMAL
    stream_url: "rtsp://192.168.1.11:8554/thermal"
    gateway: d1
    gateway_path: thermal
```

`.env`: `VIDEO_GATEWAY_API_USER`, `VIDEO_GATEWAY_API_PASSWORD`. The backend
must listen on the mission network (not only 127.0.0.1) so gateways can
reach the auth hook.

On each Pi: install MediaMTX, copy `deploy/mediamtx/mediamtx.yml`, change the
values marked PER-AIRCRAFT, run it as a service.

### Detections on the video

The overlay draws a detection only if it is **accepted**, **recent** (≤ 8 s
since the backend received it), and the companion computer named the camera
and gave a pixel position in a known image size:

```json
"pixel_x": 812, "pixel_y": 455, "image_width": 1280, "image_height": 720,
"camera_metadata": {"camera_id": "d1-front", "bbox": [780, 400, 64, 110]}
```

`bbox` (x, y, w, h in image pixels) is optional; without it a point is drawn.
Each mark shows confidence and age, fades with age, and opens the survivor
record when clicked. It marks where the detector saw something a moment
ago, not where it is in the current frame. Detections without `camera_id`
are listed in the camera panel but not drawn on any feed.

## 6. Tests (software only)

* `tests/unit/test_video_gateway.py`: tokens (binding, expiry, tampering),
  admission rules, status parsing (current and deprecated MediaMTX field
  names), the state machine (a single poll is never LIVE; growing → LIVE;
  flat → STALE; counter reset; 404; unreachable; refused credentials; no
  video track), and the service against a **mocked** gateway API.
* `frontend/tests/videoState.test.ts`: tile state (LIVE only from decoded
  frames), overlay selection and letterbox placement.

These prove the GCS logic, not that any gateway or camera works. No synthetic
video was used as evidence of camera function.

## 7. Hardware validation checklist

Record the result, date, MediaMTX version and who ran each item. Props off.

**Gateway on the bench Pi**

- [ ] `mediamtx --version` recorded. The config loads without unknown-key errors.
- [ ] `curl -u $USER:$PASS http://<pi>:9997/v3/paths/get/front` from the GCS
      returns `online: true`, a `tracks2` H264 entry with width/height, and
      `inboundBytes` increasing across two calls.
- [ ] The same request without credentials, or from another host, is refused (401).
- [ ] The backend log shows `video_gateway_auth … allowed=True` for the GCS API poll.

**Admission**

- [ ] Console tile plays; the log shows `read … protocol=webrtc … playback token`.
- [ ] `curl -X POST http://<pi>:8889/front/whep` with no token → 401.
- [ ] A D1 `/front` token replayed against D1 `/thermal` and D2 `/front` → 401.
- [ ] Browser devtools: the WHEP preflight allows `Authorization`. If it does
      not, set `token_in_query: true` for that gateway and re-test.
- [ ] Stop the backend: new tiles fail to connect; tiles already playing continue.
- [ ] Remote RTSP read (`ffprobe rtsp://<pi>:8554/front` from the GCS) → refused.
- [ ] The onboard detector's local RTSP read still works.

**States** (each must appear on the tile with the right reason)

- [ ] Camera unplugged / pipeline stopped → SOURCE UNREACHABLE.
- [ ] Pi powered off → SOURCE UNREACHABLE.
- [ ] Wrong API password in `.env` → PLAYBACK ERROR (credentials).
- [ ] Camera frozen (stop ffmpeg's input without closing the session) → STALE
      within `VIDEO_MEDIA_STALE_S` + one poll.
- [ ] Network pulled while playing → STALE, then automatic reconnect to LIVE when restored.
- [ ] Camera without a gateway entry → NOT CONFIGURED.

**Performance** (per aircraft, with the detector running)

- [ ] Glass-to-glass latency: film a running stopwatch, photograph screen and
      stopwatch together; repeat ×10 at the range used in flight. Record the median and worst case.
- [ ] Compare it with the console's "transport latency (est.)".
- [ ] Decoded fps on the console vs configured (30 RGB, 9 thermal), 10 min run.
- [ ] Pi 5 CPU and temperature with software H.264 encode + detector. No thermal throttling (`vcgencmd get_throttled`).
- [ ] Four tiles at once on the operator laptop: no sustained frame drops; record CPU.
- [ ] Radio link: bitrate of all streams at once fits the link with margin; MAVLink
      telemetry age unaffected while video runs.

**Identification and detections**

- [ ] Each tile shows the right aircraft and the right RGB/THERMAL sensor
      (cover each lens in turn).
- [ ] A real detection with `camera_id` and pixel appears on the right feed,
      in the right place (± a few % of frame), and is gone after 8 s.
- [ ] Clicking the mark opens the matching survivor record.
- [ ] A detection without `camera_id` is listed but not drawn.

## 8. Remaining blockers

1. **No real gateway has run this config.** Key names come from the MediaMTX
   v1.21 docs; running MediaMTX locally was not possible in this session.
   Not verified against a live MediaMTX: whether a WHEP Bearer header reaches
   the hook as `token` or `password` (both are accepted), whether CORS
   preflight allows `Authorization` (fallback: `token_in_query`), and whether
   WHEP returns a `Location` header for DELETE (the player handles its absence).
2. **No camera hardware tested.** No RGB or thermal camera, Pi or radio link
   has been exercised. Every hardware item in section 7 is open.
3. **Pi 5 has no hardware H.264 encoder.** Software encoding plus the
   detector may not fit the CPU budget. Lower resolution/bitrate, or a camera
   with onboard H.264, may be needed.
4. **Thermal camera model and pixel format unknown.** The ffmpeg command in
   the gateway config is a placeholder until the device is on the bench.
5. **Companion detector must send `camera_metadata.camera_id`** (and
   optionally `bbox`) for overlays. Until it does, detections are listed per
   aircraft but never drawn on video.
6. **Glass-to-glass latency is unmeasured.** The console's figure is a
   transport estimate only.
7. **Signalling is plain HTTP** on the mission LAN (section 4).
8. **Deployment:** the backend must bind to the mission-network address so
   gateways can reach the auth hook; the development command binds 127.0.0.1.

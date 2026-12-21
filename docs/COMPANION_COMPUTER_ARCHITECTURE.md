# Companion computer architecture — onboard survivor detection

Date: 2026-11-26 · Code: `companion/rescueswarm_companion/` · Status: software
implemented and tested on a laptop; **no companion computer or camera is fitted
to D1 or D2 yet**.

## 1. Where it sits

```
 D1 (and D2, identically)                                   Ground
 ┌───────────────────────────────────────────────┐          ┌──────────────────────────────┐
 │ Camera ──► Companion computer (Linux)          │  Wi-Fi / │ RescueSwarm GCS (FastAPI)     │
 │            rescueswarm_companion               │  mesh /  │                              │
 │   ▲         ├ camera  ─ preprocess ─ detector  │  LTE     │ POST /survivors/events  (v1) │
 │   │         ├ filter ─ tracker                 ├─────────►│ PUT  /survivors/events/{id}/ │
 │   │ listen  ├ pose (MAVLink, LISTEN ONLY) ◄────┤  HTTPS   │      evidence                │
 │   │ only    ├ geolocation ─ evidence           │          │  → validate → locate → dedupe│
 │   │         ├ message v1 ─ outbox (SQLite)     │          │  → survivor record → map     │
 │   │         └ uplink ─ health                  │          │                              │
 │ Flight controller (ArduPilot) ─ TELEM2 ────────┘          │ ArduPilot command adapter    │
 │      │                                                    │ (separate; never reachable   │
 │      └── telemetry radio ─────────────────────────────────┤  from the detection API)     │
 └───────────────────────────────────────────────┘          └──────────────────────────────┘
```

Two rules shape everything:

1. **The companion never commands the aircraft.** Its MAVLink use is a
   listen-only pose reader (`pose.py`): no heartbeat, no stream request, no
   parameter, no command. Its only GCS endpoints are the two detection
   endpoints, which have no path to the ArduPilot adapter.
2. **The companion reports, the GCS decides.** The companion labels boxes
   `POSSIBLE_SURVIVOR` / `UNCERTAIN` (`PERSON_DETECTED` reserved for a tracked
   person below the survivor score); survivor status is decided by the GCS
   confirmation policy.

## 2. Components (each replaceable)

| Component | Module | Interface | Implementations today | Hardware dependency |
|---|---|---|---|---|
| Camera input | `camera.py` | `CameraSource.frames() -> Frame` (UTC + monotonic timestamp, camera id) | `OpenCVCamera` (V4L2 index, RTSP, GStreamer, video file; reconnects, counts dropouts), `ImageFolderCamera` (prerecorded), `SyntheticCamera` (tests only) | Camera + driver; OpenCV build with the right backend |
| Preprocessing | `detector.py` `letterbox`, `tiles` | RGB in, model tensor out | Aspect-preserving letterbox; optional overlapping tiles for small distant people | — |
| Detector | `detector.py` | `Detector.detect(rgb, min_score) -> [Detection]` | `YoloxOnnxDetector` (ONNX Runtime; CPU / CUDA / TensorRT / other EPs), `ScriptedDetector` (tests) | Accelerator choice only changes the ONNX Runtime provider list |
| Confidence filter | `tracking.py` `filter_detections`, `classify` | thresholds from config | min score, min box size, max box fraction | — |
| Tracking | `tracking.py` `IouTracker` | per-frame association | greedy IoU + constant-velocity prediction (SORT-style), min hits, re-send interval | — |
| Pose | `pose.py` | `PoseSource.pose_at(monotonic) -> VehiclePose` | `MavlinkPoseSource` (listen-only ring buffer, nearest-sample match, 3D-fix only), `StaticPoseSource` | FC serial/UDP link to the companion |
| Geolocation | `geolocate.py` | `project(u, v, w, h, camera, pose) -> (fix or None, reason)` | flat-earth pinhole with mount calibration and error budget | Camera intrinsics + mount calibration |
| Evidence | `messages.py` `save_evidence` | JPEG crop + box, SHA-256 | — | Storage |
| Message | `messages.py` `build_message` | schema v1 dict | — | — |
| Outbox | `outbox.py` | SQLite WAL, idempotent on detection id | — | Storage |
| Uplink | `uplink.py` | HTTPS POST/PUT with per-drone key | retry/backoff, duplicate/rejection handling | Network to the GCS |
| Health | `health.py`, `__main__.py` | periodic JSON log line | CPU load, memory, max thermal zone, RSS, camera/pose/outbox/pipeline/uplink stats | `/proc`, `/sys/class/thermal` |

## 3. Data flow per frame

1. `Frame` captured (UTC + monotonic).
2. `detect` → raw person boxes (original-frame pixels).
3. `filter_detections` → plausible boxes; `IouTracker.update` → tracks.
4. A track becomes *due* after `min_hits` frames (flicker suppressed), then at
   most once per `update_interval_s`. Low-score (`UNCERTAIN`) tracks need twice
   the hits.
5. For each due track: pose nearest the capture time (≤ `max_pose_age_s`) →
   project the **foot point** (bottom centre of the box — a pixel, never a GPS
   position) → ground fix + uncertainty, or `None` + reason.
6. Evidence JPEG saved, SHA-256 computed; v1 message built; queued in the
   outbox (one row per detection id).
7. The uplink thread delivers independently of the camera loop.

## 4. Message schema v1 (`schema_version: "1"`)

Validated by the GCS `DetectionEventRequest` (`app/schemas/survivor.py`).

| Field | Meaning |
|---|---|
| `detection_id` | Unique (drone-UTC-random); **the GCS idempotency key** |
| `drone_id` | Must equal the authenticated drone (`X-Drone-Id`), else 403 |
| `timestamp` / `sent_at` | Capture time / transmission time (each attempt) |
| `buffered` | Held back (retry or > 5 s old at send); GCS then requires `vehicle_pose` |
| `confidence` | Classifier score — **not** location accuracy |
| `detection_status` | `PERSON_DETECTED` / `POSSIBLE_SURVIVOR` / `UNCERTAIN` (companion label) |
| `tracking_id`, `camera_id` | Track identity on this aircraft; camera |
| `track_frames`, `track_best_confidence` | Schema v2 (Stage E1): frames the tracker has seen this person in, and the track's best score. Required in v2. The GCS refuses a track below `SURVIVOR__MIN_TRACK_FRAMES` (default 3, keep equal to `tracker.min_hits`) and counts **one track as one sighting** |
| `bbox`, `pixel_x/y`, `image_width/height` | **Image coordinates** (validated inside the image) |
| `latitude`, `longitude`, `estimated_accuracy_m`, `geolocation_method` | **Ground coordinates** — absent (not 0/0) when ungeolocated |
| `horizontal_fov_deg`, `vertical_fov_deg`, `camera_pitch_deg` | For GCS-side projection |
| `vehicle_pose` | lat/lon, relative altitude, roll/pitch/yaw, GPS fix/satellites/accuracy, pose age |
| `model_name`, `model_version` | Model provenance |
| `image_reference`, `evidence_sha256` | `evidence:D1/<id>` + hash of the uploaded JPEG |

## 5. Reliability

* **Offline buffering:** SQLite (WAL) outbox survives link loss, process
  crashes and power cycles. Exponential backoff (1 s → 60 s cap).
* **No duplicate survivors from retries:** the GCS is idempotent on
  `(drone, detection_id)`; "already ingested" and 409 count as delivered.
* **Permanent refusals stop retries:** 400/403/404/422 → `REJECTED` with the
  reason kept for the operator. 401 and 5xx/network errors are retried.
* **Late events are judged correctly:** a buffered event carries the pose at
  capture; the GCS validates and locates it with that pose (never with the
  aircraft's current position) and accepts it up to
  `SURVIVOR__MAX_BUFFERED_DETECTION_AGE_S` (default 1800 s).
* **Camera dropout:** `OpenCVCamera` counts disconnects and reopens; no frames
  are invented while the camera is gone.
* **Startup and recovery:** systemd unit `companion/deploy/rescueswarm-companion.service`
  (`Restart=always`, hardened sandbox, state in `/var/lib/rescueswarm`).

## 6. Security

* Per-drone shared key (`X-Api-Key`, ≥ 24 chars) bound to the drone id
  (`COMPANION_API_KEYS` on the GCS); key file `0600`, never in the YAML.
* TLS verified by default (`ca_file` for the GCS's own CA).
* The GCS refuses detections claiming another drone (403), malformed or
  impossible values (422), and evidence whose SHA-256 does not match.
* Evidence paths are validated (no traversal); evidence is served to
  authenticated GCS users only.
* No command endpoint exists on the detection interface.

## 7. Model deployment, update and rollback

* Models live in `/opt/rescueswarm-companion/models/`, named with version.
  `companion/scripts/fetch_models.sh` downloads and **verifies SHA-256**.
* Update: copy the new `.onnx`, change `detector.model_path`,
  `model_name`, `model_version` in `/etc/rescueswarm/companion.yaml`, run
  `python -m rescueswarm_companion bench ...` on the aircraft, restart the
  service. Every detection carries the model name/version, so mixed-model
  evidence is distinguishable at the GCS.
* Rollback: point `model_path` back at the previous file and restart. Keep the
  last known-good model on disk.

## 8. Logging and diagnostics

* `journalctl -u rescueswarm-companion` — a `health` JSON line every
  `health_interval_s`: host (load, memory, temperature), camera (frames,
  disconnects), pose (messages, last pose age, GPS), outbox counts, pipeline
  timing percentiles, uplink counters.
* `python -m rescueswarm_companion outbox --config ...` — queued/sent/rejected.
* `python -m rescueswarm_companion bench --model ... --images ...` — measured
  latency on that hardware.

# Survivor detection — implementation

Date: 2026-11-26. Companion code: `companion/rescueswarm_companion/`. GCS code:
`app/ai/`, `app/services/survivor_manager.py`, `app/api/survivors.py`.

## 1. Model selection

Candidates considered for an aerial person detector on a small onboard computer.
Published figures are the authors' COCO numbers (not aerial, not measured by us).

| Model | Licence (code / weights) | Size / compute | COCO AP (published) | Small objects | Edge deployment | Verdict |
|---|---|---|---|---|---|---|
| **YOLOX-nano** | Apache-2.0 / Apache-2.0 | 0.91 M params, 1.08 GFLOPs @416 | 25.8 | weak | official ONNX; ORT CPU/CUDA/TensorRT | **initial default** (any CPU) |
| **YOLOX-s** | Apache-2.0 | 9.0 M, 26.8 GFLOPs @640 | 40.5 | moderate | official ONNX | **upgrade on a GPU/NPU** |
| YOLOX-tiny | Apache-2.0 | 5.1 M, 6.5 GFLOPs @416 | 32.8 | weak–moderate | official ONNX | middle option |
| Ultralytics YOLOv8/11 | **AGPL-3.0** (or paid licence) | n/s variants similar | similar/higher | good | excellent tooling | licence obliges source release of the whole system or a commercial licence — not chosen by default |
| RT-DETR (r18) | Apache-2.0 | ~20 M | ~46 | good | heavier; ONNX/TensorRT | candidate for an Orin-class GPU |
| NanoDet-Plus | Apache-2.0 | ~1 M | ~27–30 | weak | very light (NCNN/ONNX) | alternative to YOLOX-nano |
| SSD-MobileNet v2 | Apache-2.0 | ~4 M | ~22 | weak | TFLite/Edge TPU | outdated accuracy |

**Choice: YOLOX (nano by default, s on an accelerator).** Reasons: permissive
licence for code *and* weights, official ONNX exports (no conversion step to
trust), one runtime for every accelerator, measured to run on a CPU here
(§ SURVIVOR_DETECTION_VALIDATION). Not chosen for popularity: the most popular
family (Ultralytics) has the most restrictive licence for this project.

**What the chosen model is:** a COCO-trained *general person* detector.
**What it is not:** an aerial/SAR detector. COCO is mostly ground-level
imagery; people seen from 30–120 m above are small and foreshortened. Its scores
are not survivor probabilities. Fine-tuning on aerial SAR data is required before
any accuracy claim (§ 5).

## 2. Labels and survivor states (never "every person is a survivor")

| Level | Who decides | Rule |
|---|---|---|
| `UNCERTAIN` | companion | `min_score` ≤ score < `possible_survivor_score`; needs 2× the track hits before it is reported |
| `POSSIBLE_SURVIVOR` | companion | score ≥ `possible_survivor_score` on a confirmed track |
| `PERSON_DETECTED` | companion | reserved label for a tracked person below the survivor score |
| Survivor `DETECTED` / `VALIDATING` | GCS | first accepted detection creates a record; poor location → `VALIDATING` (operator review) |
| Duplicate | GCS | within `duplicate_radius_m` widened by both fixes' uncertainty, within `duplicate_window_s` → merged into the existing survivor, positions fused |
| Survivor `CONFIRMED` | GCS policy or operator | see § 3 |

## 3. GCS confirmation policy (changed in this work)

Automatic confirmation needs **both**:

1. **location quality VALID** — fused accuracy ≤ `max_auto_confirm_accuracy_m` (30 m); and
2. **≥ `corroborations_for_confirm` (2) independent sightings** — different
   aircraft, or the same aircraft ≥ `independent_observation_gap_s` (30 s)
   apart (a revisit).
   - **Stage E1 (2026-12-20):** only a detection backed by a companion
     multi-frame track counts (`tracking_id` and `track_frames` ≥
     `min_track_frames`). **One track is one sighting**, dated by its first
     detection, however many updates it sends.
   - Per aircraft, tracks still count only 30 s apart, so a tracker that splits
     one person into two tracks does not double the evidence.
   - A detection with no track evidence (schema v0/v1) is kept, but never
     counts.
   - Code: `app/ai/evidence.py` `sighting_track`, `independent_track_sightings`.

**Stage E2 (2026-12-20) — position fusion and the confirmation record:**

- **Per-track fusion** (`app/ai/geolocation.py` `fuse_tracks`): frames of one track share their errors, so within a track the position is averaged but its accuracy is that of the track's **best frame, never better**. Tracks are then fused as independent.
  - Detections without a track id are grouped per aircraft, so unknown independence counts as dependent.
  - Before this, four 45 m updates of one track were reported as 22.5 m.
- **Confirmation record**: the `SURVIVOR_CONFIRMED` timeline entry carries `data.evidence`, containing:
  - `policy_version` (`E2-confirmation-1`) and the `route`;
  - the counted and required sightings;
  - the fused accuracy against the limit;
  - every counted sighting, with its aircraft, track, first time and detection ids.
- **Corrections are ADMIN-only**: `POST /survivors/{id}/confirm`, `/reject` and `/duplicate` require ADMIN, and the console shows those buttons to administrators only.
  - An administrator confirmation is recorded with that operator and is **never detection evidence** (`detection_confirmed` → `CONFIRMED_BY_OPERATOR`), so no delivery is created from it.
  - Unconfirmed survivors get an **automatic re-look** (Stage E4): one `VERIFY_DETECTION` task flies a small pattern over the fix, preferably with an aircraft that has not sighted the survivor yet. It is lower and wider when the fix is poor, and is sent only through the gated D4 dispatch and only inside the mission fence. Only a new counted sighting can then confirm the survivor. After `relook_max_attempts` (2) without confirmation the survivor is recorded `LOST` with every attempt, and a new detection reopens it. In this build the execution gate refuses every re-look, so unconfirmed survivors end `LOST`. Details: `docs/STAGE_E_E0_AUDIT.md` (E4).
- **Evidence chain** (Stage E5): `GET /survivors/{id}/evidence` (read-only, viewer role) labels every detection on a record as counted or not, with the reason, by the confirmation rules. It also returns what confirmation still needs, the re-looks, merges, refused detections nearby and the timeline. The console shows it in the survivor review.
- **Duplicate suppression is serialised per mission** (Stage E3): ingest and merge take a PostgreSQL transaction advisory lock keyed on the mission. Two aircraft reporting the same person at the same instant therefore produce one record, not two.
- **An admin merge is never evidence**: the merged record's detections and observations move to the primary and stay visible, but they are not counted as sightings and not fused into its position. The merged record's timeline says `counts_as_evidence: false`. Merging into itself, across missions or into a closed record is refused.

Single-frame confirmation (`auto_confirm_single_detection`) is now **off by
default** (before: one detection ≥ 0.85 confirmed). A confirmed survivor becomes `PENDING_DELIVERY`;
**delivery dispatch stays manual** (`AUTO_DISPATCH_DELIVERIES=false`), and
payload release is not implemented — no single detection can trigger a release.

Location quality shown everywhere (`LocationQuality`): `VALID` (≤ 30 m),
`APPROXIMATE` (≤ 75 m, `approximate_accuracy_m`), `UNCERTAIN` (worse, or no error
bar), `UNAVAILABLE` (no ground position).

## 4. Geolocation

Companion (`geolocate.py`, method `FLAT_EARTH_PINHOLE`):

1. Pixel → camera ray with calibrated intrinsics (fx, fy, cx, cy) or, if not
   calibrated, from the lens FOV.
2. Camera → airframe with the mount calibration (pitch −90° = nadir).
3. Airframe → NED with roll/pitch/yaw **at capture** (pose buffer, ≤ 0.5 s).
4. Intersect a flat plane at the height above the takeoff point.
5. Uncertainty = RSS of the displacement under ±1σ attitude (2°), mount
   (config), altitude (2 m), terrain (3 m, no DEM) and GPS (reported, else 2.5 m).

Refused (no position, reason sent): no pose, GPS below 3D fix, height ≤ 1 m,
ray at/above the horizon, > 70° off nadir, uncertainty > 150 m, or no camera
geometry. The message then omits latitude/longitude (never 0/0).

GCS (`survivor_event_ingestion.py`, changed): the GCS judges every detection
against the **pose at capture** when supplied; otherwise against live telemetry
only if the detection is ≤ `max_pose_skew_s` (2 s) old; otherwise it does not
project, and refuses pixel-only events (`NO_POSE_AT_CAPTURE`). Before this
change the GCS projected late detections with the aircraft's *current*
position — a wrong-place defect for any delayed event. The plausibility check
(distance vs altitude) uses the same pose.

Known limits: flat-earth (rooftops, slopes, water level vs takeoff height bias
the result — the terrain term covers ±3 m only); rolling-shutter and
time-sync errors are not modelled beyond the pose-age bound.

## 5. Difficult conditions — what the current model can and cannot do

| Condition | Expectation with COCO YOLOX | Status |
|---|---|---|
| Person standing/walking in open ground, ≥ ~20 px tall | likely detected | **not validated on aerial data** |
| Small people at high altitude (< ~15 px) | poor; tiling helps (`tile_size`) | not validated |
| Partial visibility (rubble, vegetation) | poor | not validated |
| People on rooftops | detection possible; **location biased** (flat-earth) | not validated |
| **People in water** | **not supported** — COCO has few swimmers from above; no claim made | requires a water-trained model (e.g. SeaDronesSee) |
| Low light / night | RGB model degrades sharply; thermal camera + thermal model needed | not supported |
| Shadows, reflections | false positives expected | operator review + corroboration policy |
| Several people close together | separate boxes/tracks if ≥ a few px apart (tested with scripted boxes) | model behaviour not validated |
| Flooded areas | unknown | not validated |

Datasets to fine-tune and validate on (check each licence before use):
VisDrone, HERIDAL (SAR, Croatia), SARD, TinyPerson, SeaDronesSee (water),
and **our own recorded footage from D1/D2 at mission altitudes**.

## 6. GCS interface changes (summary)

* `DetectionEventRequest`: schema v1 fields (§ COMPANION_COMPUTER_ARCHITECTURE §4);
  bbox/pixel inside-image validation; v1 requires `sent_at` and `camera_id`.
  Schema v2 (Stage E1) also requires `tracking_id` and `track_frames`.
* `DetectionValidator`: a track below `min_track_frames` is refused
  (`TRACK_TOO_SHORT`, recorded as a rejected detection).
* `DetectionValidator`: buffered late events accepted with pose at capture;
  plausibility against the pose at capture.
* `PUT /api/v1/survivors/events/{id}/evidence` (companion-authenticated,
  SHA-256 checked, idempotent, 409 on a different image);
  `GET /api/v1/survivors/evidence/{drone}/{id}` (viewer).
* Responses carry `location_quality`; detection records expose
  `tracking_id`, `detection_status`, `camera_id`, `buffered`, `bbox`.

## 7. Configuration

Companion: `companion/deploy/companion.example.yaml` (every hardware value a
placeholder). GCS (`SURVIVOR__*`): `auto_confirm_single_detection=false`,
`corroborations_for_confirm=2`, `independent_observation_gap_s=30`,
`max_auto_confirm_accuracy_m=30`, `approximate_accuracy_m=75`,
`max_detection_age_s=120`, `max_buffered_detection_age_s=1800`,
`max_pose_skew_s=2`, `min_track_frames=3` (Stage E1; equal to the companion's
`tracker.min_hits`), `evidence_dir=data/evidence`, `max_evidence_bytes=5000000`.

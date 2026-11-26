# Survivor detection — validation

Date: 2026-11-26. Host for every measurement: laptop, AMD Ryzen 5 7235HS,
24 GB RAM, Windows 11, ONNX Runtime 1.32 CPU execution provider. **Not a
companion computer; not representative of edge performance.**

## 1. Evidence classes (never mixed)

| Class | Meaning | Done? |
|---|---|---|
| Model inference test | real model, real image file | **yes** — 1 public COCO photo (ground-level, indoor) |
| Prerecorded aerial video test | real model on recorded drone footage | **no** — no aerial footage of our scenarios exists yet |
| Camera hardware test | real camera on the companion | **no** — no camera fitted |
| Unit / contract test | scripted detections, mocked or in-process GCS | **yes** |
| SITL test | ArduPilot SITL vehicles | **no** — SITL execution blocked on this PC |
| Physical flight | real aircraft | **no** |

No accuracy figure for aerial survivor detection exists. None is claimed.

## 2. Model inference (real model, real image)

Image: COCO val2017 `000000397133.jpg` (SHA-256 `09e1d25c…a0b7d`). Models:
YOLOX 0.1.1rc0 official ONNX (`yolox_nano.onnx` `c789161e…`, `yolox_s.onnx`
`c5c2d13e…`).

| Model | Input | Latency (mean / p50 / p95), 30 frames | Persons found (score ≥ 0.25–0.3) |
|---|---|---|---|
| YOLOX-nano | 416 | 16.2 / 17.3 / 19.0 ms (≈ 62 fps) | 2 (0.83 on the person in the foreground; 0.31 secondary box) |
| YOLOX-s | 640 | 154.3 / 143.8 / 201.5 ms (≈ 6.5 fps) | 2 (0.90; 0.51 at the image edge) |
| YOLOX-nano, 416 tiles | 416 × n | 51.4 / 50.6 / 58.1 ms | 2 |

Reproduce: `cd companion && .venv\Scripts\python.exe -m rescueswarm_companion bench --model models/yolox_nano.onnx --size 416 --images testdata --frames 30`.

What this proves: the inference, decoding (grids/strides), score
(objectness × person class), NMS and coordinate mapping back to the original
frame work. What it does not prove: anything about aerial imagery.

## 3. Automated tests

| Suite | Result | Covers |
|---|---|---|
| `companion/tests/test_companion.py` (companion venv) | **25 passed** | YOLOX finds the person in the COCO photo, blank frame → nothing; letterbox/tiles/NMS; labels never "survivor"; one track per person over 40 frames → 1 event; two close people → 2 tracks; flicker suppressed; nadir/edge/heading geometry; uncertainty grows with altitude and obliquity; no pose / no 3D fix / low height / horizon / no camera geometry → no position; image vs ground coordinates separate; pipeline queues one event per person with evidence + SHA-256; no pose → UNGEOLOCATED; camera dropout counted and reopened; network loss buffered across a restart and retransmitted with the same id; duplicate and rejection stop retries; 5xx backs off; evidence PUT with hash |
| `tests/unit/test_companion_to_gcs.py` (GCS venv) | **16 passed** | companion uplink → real GCS router/schema/auth/ingestion/validator over HTTP: located with the pose at capture; GCS projection of the pixel agrees with the companion within the combined uncertainty; buffered late events accepted only with a pose; old pixel-only events never projected with the live position; a scout cannot post as another (403); wrong key retried, not accepted; 6 malformed/impossible values refused; retransmission = one record; D1 and D2 posting simultaneously stay separate; repeated sightings merge; evidence hash-checked, idempotent, conflict 409, traversal refused |
| `tests/unit/test_detection_evidence_policy.py` | **18 passed** | location-quality bands; consecutive frames = 1 sighting; revisit / second scout = independent; single-detection confirmation off by default; v1 schema rules; legacy events still valid |

Message-to-GCS latency was measured only in-process (TestClient); it is not a
network figure.

## 4. Scenario checklist (task Part 6)

| Scenario | Evidence | Result |
|---|---|---|
| Person detection | model inference (COCO) | PASS (inference only) |
| Low-confidence detection | unit | UNCERTAIN label, needs 2× hits; GCS floor `min_confidence` |
| Duplicate detections | unit + contract | merged (tracker; GCS idempotency; GCS dedupe radius) |
| Multiple people | unit (scripted) | separate tracks |
| Missing GPS / no 3D fix | unit + contract | no position from the companion; GCS refuses pixel-only without pose |
| Invalid coordinates | contract | 422, recorded as rejected by the companion |
| Stale timestamps | contract | > 120 s refused unless buffered *with* pose; future > 30 s refused |
| Camera disconnection | unit (fake driver) | counted, reopened, no invented frames |
| Network disconnection / buffered retransmission | unit + contract | outbox persists across restart; same detection id; flagged buffered |
| Geolocation uncertainty | unit + contract | reported, grows with altitude/obliquity; GCS keeps the more pessimistic value |
| Simultaneous D1 + D2 detections | contract | separate, correctly attributed |

## 5. Still required before any accuracy claim

1. Record aerial footage with the chosen camera at the planned altitudes
   (people standing, lying, partially covered, on roofs, in shade; never water
   claims without water data).
2. Label it; evaluate precision/recall and per-altitude recall of YOLOX-nano/-s.
3. Fine-tune on licensed aerial SAR datasets (VisDrone, HERIDAL, SARD,
   TinyPerson; SeaDronesSee for water) plus our footage; re-evaluate on a held-out set.
4. Measure on the actual companion computer: fps, latency, CPU/GPU, memory,
   temperature over a full mission (the health log records these).
5. Geolocation error vs surveyed ground markers.

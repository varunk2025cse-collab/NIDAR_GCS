# Companion hardware requirements

Date: 2026-11-26. **Recommendation only — requires hardware-team approval.**
Nothing here has been purchased, fitted or wired. D1 and D2 have **no companion
computer or camera** today. Do not change drone wiring based on this document
without the hardware team.

## 1. What the software needs from the hardware

| Need | Why | Minimum |
|---|---|---|
| Linux, Python 3.11, ONNX Runtime | runs `rescueswarm_companion` | 64-bit ARM or x86 |
| Inference throughput | ≥ 5 frames/s per camera at the chosen model size | see § 2 |
| Camera with known geometry | geolocation needs intrinsics + mount angles | fixed-focus, global or fast rolling shutter |
| MAVLink pose feed | pose at capture (listen-only) | FC serial (TELEM2) or mavlink-router output |
| Storage | outbox + evidence for a whole mission offline | ≥ 32 GB, industrial microSD or NVMe |
| Network to the GCS | detections + evidence JPEGs (~50–200 kB each) | Wi-Fi/mesh/LTE, separate from the RC and telemetry radios |
| Power | clean 5 V (or 12 V for Jetson carriers) from a BEC | budget § 5 |

## 2. Companion computer options

Measured so far only on a **laptop CPU** (AMD Ryzen 5 7235HS): YOLOX-nano 16 ms,
YOLOX-s 154 ms per frame. Edge numbers below are *expectations to be measured*
with `python -m rescueswarm_companion bench` on the actual board.

| Option | Accelerator (vendor figures) | Expected model | Power | Notes |
|---|---|---|---|---|
| **Minimum: Raspberry Pi 5 (8 GB)** | CPU only | YOLOX-nano @416, ~5 fps expected | ~5–12 W | cheapest; small people at altitude will be missed; tiling costs frames |
| Raspberry Pi 5 + Hailo-8L AI Kit | 13 TOPS NPU | needs a HEF-compiled model (ONNX → Hailo DFC) — **extra engineering** | +~2–3 W | detector backend would be a new `Detector` implementation |
| **Recommended: NVIDIA Jetson Orin Nano 8 GB** | 40 TOPS (67 TOPS "Super" mode) | YOLOX-s @640 with TensorRT EP; tiling feasible | 7–25 W | same ONNX file, change `providers`; mature camera stack (CSI/GStreamer) |
| Upgrade: Jetson Orin NX 16 GB | up to 157 TOPS | larger models (RT-DETR), 4K tiling, thermal + RGB | 10–40 W | heavier carrier board and cooling |

## 3. Camera

Pixels on a person decide detectability. For a nadir camera:
`footprint width = 2 · h · tan(HFOV/2)`, `GSD = footprint / image width`.
A person seen from above is ~0.5 m across.

| Altitude | HFOV | 1920 px wide | 3840 px wide |
|---|---|---|---|
| 30 m | 80° | 2.6 cm/px → ~19 px | 1.3 cm/px → ~38 px |
| 50 m | 80° | 4.4 cm/px → ~11 px | 2.2 cm/px → ~23 px |
| 80 m | 80° | 7.0 cm/px → ~7 px | 3.5 cm/px → ~14 px |
| 50 m | 60° | 3.0 cm/px → ~17 px | 1.5 cm/px → ~33 px |

Recommendation: ≥ 12 MP sensor or 4K video, 60–80° HFOV, fixed focus at
infinity, global shutter or fast readout, CSI-2 or USB3 (UVC). Search altitude
must be chosen together with the camera (the team's altitude values are still
pending). Night search needs a **thermal** camera and a thermal-trained model.

Mounting: rigid nadir mount (or a 2-axis gimbal reporting its angles), vibration
isolated, lens not obstructed by landing gear or propellers.

## 4. Calibration (required before any field use)

1. Intrinsics: checkerboard calibration (OpenCV `calibrateCamera`) at the
   flight resolution → `fx, fy, cx, cy` (+ distortion; undistortion of the foot
   point is the next software step).
2. Mount: measure pitch/roll/yaw of the camera relative to the FC on the
   airframe; set `mount_*_deg` and a realistic `mount_error_deg`.
3. Time sync: companion clock via NTP/GPS-PPS; the pose buffer matches frames to
   poses ≤ 0.5 s apart.
4. Verify: fly over surveyed ground markers, compare reported positions with the
   survey, check the error stays within the reported uncertainty.

## 5. Power, cooling, storage

* Power: dedicated BEC sized for peak (Pi 5: 5 V 5 A; Orin Nano dev kit:
  9–19 V); camera on the same rail; brown-out protection. Add the companion's
  consumption to the energy model calibration (it shortens flight time).
* Cooling: active heatsink; ducted airflow; log `temperature_c_max` (the health
  line already does) and stop if the SoC throttles.
* Storage: evidence at ~150 kB × 1 event/10 s/track; 32 GB holds many missions;
  rotate old evidence after it is confirmed uploaded.

## 6. MAVLink connection topology (listen-only)

```
 FC TELEM2 (SERIAL2_PROTOCOL = 2, MAVLink2) ──UART──► companion /dev/ttyAMA0 (pose: listen only)
 FC TELEM1 ───────────────────────────────────────► telemetry radio ──► GCS
```

Stream rates on TELEM2 (`SR2_POSITION`, `SR2_EXTRA1`, `SR2_EXT_STAT` ≥ 10 Hz)
are **ArduPilot parameters — set only by the hardware team with approval**;
the companion never sets them. Alternative: mavlink-router on the companion
fanning out to the GCS — not recommended initially (it would put the companion
in the command path).

## 7. Network to the GCS

Separate from the RC link and from the MAVLink telemetry radio. Options: 5 GHz
Wi-Fi/mesh (short range), private LTE/5G, or a long-range IP radio. The outbox
tolerates outages; evidence upload is the bandwidth driver. TLS with the GCS's
CA; one key per aircraft.

## 8. Minimum configuration and upgrade path (recommendation)

| Stage | Companion | Camera | Model |
|---|---|---|---|
| Bench / recorded video | laptop or Pi 5 | recorded aerial footage | YOLOX-nano |
| Minimum flight | Pi 5 8 GB | 12 MP CSI, nadir | YOLOX-nano (+ tiling at low altitude) |
| Recommended | Jetson Orin Nano 8 GB | 4K CSI/USB3, global shutter | YOLOX-s, fine-tuned on aerial SAR data |
| Upgrade | Orin NX 16 GB | 4K RGB + thermal | fine-tuned RGB + thermal models |

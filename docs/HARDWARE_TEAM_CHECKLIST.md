# Hardware team checklist — RescueSwarm D1, D2, D3

Date: 2026-11-26 · Owner: hardware team · Software contact: GCS team

**How to use this.** Work top to bottom; each section unlocks a software step.
Tick an item only with evidence (photo, log, screenshot, measured value) and
write it in `docs/REAL_HARDWARE_VALIDATION_LOG.md` with the date and your name.

**Ground rules (every item):**
- Propellers OFF for all bench work. RC transmitter on and bound, with a kill switch.
- QGroundControl / Mission Planner closed whenever RescueSwarm is running (one program per COM port).
- **No ArduPilot parameter change** without the exact value agreed by the team,
  read back afterwards, and logged (old value → new value).
- **No wiring change on an airframe** without hardware-lead approval.
- Nothing here asks you to buy anything. § 6 lists *recommendations* to approve or reject.
- RescueSwarm stays telemetry-only on every real drone. It sends no commands,
  no heartbeat and no parameter writes until a separate, approved activation step.

---

## 1. D1 flight-controller readiness (blocks everything else)

What the GCS read from D1 (read-only, 2026-11-25): ArduCopter 4.6.3, COM12,
system id 1. Missing hardware, and ArduPilot's own pre-arm checks agree.

| ✓ | Item | Why the software needs it | Done when |
|---|---|---|---|
| ☐ | Fit and wire a **battery monitor / power module**; set `BATT_MONITOR` to its type; calibrate voltage (`BATT_VOLT_MULT`) and current (`BATT_AMP_PERVLT`) against a multimeter | Battery shows NO DATA today. Without it there is no battery failsafe, no delivery energy check and no reassignment energy check (all BLOCKED) | GCS Fleet → D1 shows voltage within ±0.1 V of the meter; % present |
| ☐ | Fit **GPS + compass** module; check `COMPASS_DEV_ID` ≠ 0; run compass calibration outdoors | "PreArm: Compass not healthy", GPS NO_GPS. Position, home, geofence, geolocation of detections all need them | GPS 3D fix, ≥ 10 satellites, HDOP < 1.5 outdoors; compass healthy; heading tracks a hand-held rotation |
| ☐ | Accelerometer calibration (level + 6 sides) | Attitude feeds detection geolocation | No accel PreArm message |
| ☐ | Fit **RC receiver**; bind; radio calibration; set and test the throttle failsafe (`FS_THR_ENABLE`, `FS_THR_VALUE`) | "PreArm: RC not found". The RC pilot is the primary safety layer | Transmitter off → ArduPilot reports RC failsafe (props off) |
| ☐ | ESC calibration / motor order check — **props off**, with the safety pilot | Required before any arming test | Motor test in QGroundControl, props off, correct order |
| ☐ | Confirm `SYSID_THISMAV = 1` (D1), unique per drone | The GCS refuses an aircraft whose id doesn't match | Fleet → D1 "1 configured · 1 observed" |
| ☐ | Re-read D1 in RescueSwarm (Fleet → Health → **Re-read**) | Confirms the fixes; the blocker list shrinks | ArduPilot PreArm list empty except intentional items |

## 2. Safety values the team must decide (software will not invent them)

Agree values, record them, then apply each as one logged parameter write per
drone (QGroundControl, props off). RescueSwarm only reads them.

| ✓ | Decision | ArduPilot parameter(s) | Notes |
|---|---|---|---|
| ☐ | Search altitude per scout, and **vertical separation between D1 and D2** | mission plan + `RTL_ALT` per drone | Also needed for reassignment: today a replacement flies the lost scout's waypoints at the *same* altitude, so the GCS requires an operator to confirm the airspace is clear |
| ☐ | Return altitude per drone (different per drone) | `RTL_ALT`, `RTL_ALT_FINAL`, `RTL_CLIMB_MIN` | D1 has `RTL_ALT = 0` today |
| ☐ | Geofence on, type and action; max altitude above the search altitude | `FENCE_ENABLE`, `FENCE_TYPE` (include polygon, 4), `FENCE_ACTION`, `FENCE_ALT_MAX` | D1: fence off, `FENCE_ALT_MAX = 10 m` |
| ☐ | Battery failsafe thresholds and actions | `BATT_LOW_VOLT`, `BATT_CRT_VOLT`, `BATT_FS_LOW_ACT`, `BATT_FS_CRT_ACT` (and/or mAh) | D1: actions 0 (warning only), critical 0 |
| ☐ | GCS-loss failsafe action and timeout | `FS_GCS_ENABLE`, `FS_GCS_TIMEOUT` | Only works once RescueSwarm sends heartbeats (separately approved phase) |
| ☐ | GCS identity on each aircraft | `SYSID_MYGCS = 245` (decision currently **HOLD**) | See `GCS_SYSTEM_ID_DECISION.md` |
| ☐ | SmartRTL use | `SRTL_POINTS` (and any failsafe action that selects SmartRTL) | The GCS flags a failsafe that selects SmartRTL while it is disabled |

## 3. D2 and D3 bring-up (same procedure as D1)

For each of D2 and D3:

| ✓ | Item |
|---|---|
| ☐ | ArduCopter installed (same major version as D1); `SYSID_THISMAV` = 2 (D2) / 3 (D3) |
| ☐ | § 1 items (battery monitor, GPS/compass, accel, RC, ESC) |
| ☐ | USB on the bench: find the COM port (Device Manager), map it in `.env` (`DRONE_D2_CONNECTION=serial://COMx:115200`), set `DRONE_D2_ENABLED=true` |
| ☐ | RescueSwarm shows CONNECTED + IDENTITY VERIFIED; Health → safety configuration read |
| ☐ | Unplug test: DEGRADED after ~3 s, DISCONNECTED after ~10 s, reconnects after replug |
| ☐ | Isolation test: D1 and D2 plugged in together, each shows only its own id and telemetry |
| ☐ | D3 only: payload mechanism chosen (gripper or servo) and a release-confirmation sensor proposed — no release is implemented in software yet |

## 4. Telemetry radios (field link to the GCS)

| ✓ | Item |
|---|---|
| ☐ | One radio pair per drone (or a mesh), on the FC's TELEM1; record make/model, frequency, power, baud |
| ☐ | Each ground radio appears as its own COM port on the GCS laptop; map it in `.env` per drone |
| ☐ | Range test on the ground (drone on a cart, props off): link quality and packet loss vs distance |
| ☐ | Confirm the radio link stays separate from the RC link and from the companion's data link |

## 5. Companion computer and camera — prepare, do not fit yet

Nothing is fitted today. The software runs on any Linux computer with Python
3.11 and ONNX Runtime (`companion/`). Decide and prepare:

| ✓ | Item | Notes |
|---|---|---|
| ☐ | Choose the companion computer (see § 6) | Hardware-lead approval |
| ☐ | Choose the camera (see § 6); record sensor, resolution, lens HFOV/VFOV, shutter type, interface | Geolocation needs exact geometry |
| ☐ | Design a **rigid nadir mount** (or a gimbal that reports its angles), vibration isolated, clear of props and landing gear | Mount angle errors become position errors on the ground |
| ☐ | Power: dedicated BEC sized for peak current; measure idle and full-load draw on the bench | Add it to the flight-time budget |
| ☐ | Cooling: heatsink + airflow; run 30 min under load on the bench, log temperature | The health log records `temperature_c_max` |
| ☐ | Storage: ≥ 32 GB industrial microSD or NVMe | Offline detection queue + evidence images |
| ☐ | MAVLink pose link (**listen-only**): FC TELEM2 → companion UART. Requires `SERIAL2_PROTOCOL = 2` and stream rates (`SR2_POSITION`, `SR2_EXTRA1`, `SR2_EXT_STAT` ≥ 10 Hz). **Parameter changes: team approval + log** | The companion only listens; it never sends to the FC |
| ☐ | Data link companion → GCS (Wi-Fi/mesh/LTE), separate from RC and telemetry radios; measure throughput and range | Detections are small; evidence JPEGs ~50–200 kB each |
| ☐ | Time sync on the companion (GPS time or NTP from the GCS laptop) | The GCS corrects a wrong clock, but a correct one is better |
| ☐ | Per-drone companion key: generated by the GCS admin, stored on the companion as a `0600` file | Never in YAML or git |

### Camera calibration (after a camera is chosen, on the bench)
| ✓ | Item |
|---|---|
| ☐ | Checkerboard intrinsics at the flight resolution → `fx, fy, cx, cy` (+ distortion) |
| ☐ | Measure mount pitch/roll/yaw relative to the FC; estimate the mount error (degrees) |
| ☐ | Fill `companion/deploy/companion.example.yaml` for that drone (camera block) |
| ☐ | Run `python -m rescueswarm_companion bench --model models/yolox_nano.onnx --images <folder>` **on the companion**; send the JSON output to the software team |

## 6. Recommendations for approval (not purchases)

| Stage | Companion | Camera |
|---|---|---|
| Minimum | Raspberry Pi 5 (8 GB) — CPU only, YOLOX-nano | 12 MP CSI, nadir, 60–80° HFOV |
| Recommended | NVIDIA Jetson Orin Nano 8 GB — YOLOX-s with TensorRT | 4K CSI/USB3, global shutter, 60–80° HFOV |
| Later | Jetson Orin NX 16 GB | 4K RGB + thermal (night search) |

Pixels on a person decide detection: at 50 m with an 80° lens, a 1920-px-wide
image gives ~11 px per person and a 3840-px image ~23 px (full table in
`COMPANION_HARDWARE_REQUIREMENTS.md`). Choose the search altitude together
with the camera.

## 7. Data to send back to the software team

| ✓ | Item |
|---|---|
| ☐ | Parameter dump (`.param` from QGroundControl) of each drone after § 1–2 |
| ☐ | Agreed values from § 2 (table, signed off) |
| ☐ | COM port / radio mapping per drone |
| ☐ | Companion `bench` JSON from the actual board |
| ☐ | Camera calibration results and mount measurements |
| ☐ | **Recorded aerial footage** with the chosen camera at the planned altitudes (people standing, lying, partly covered, in shade, on roofs; volunteers on the ground, drone flown by the safety pilot under normal flight rules) — needed to measure detection accuracy; no accuracy is claimed without it |
| ☐ | Power and temperature measurements |

## 8. Not on this checklist (software / approvals)

- Running ArduPilot SITL (decision pending: WSL).
- Applying database migration 0002 (on hold until approved).
- Activating any GCS command, heartbeat or parameter write on a real aircraft
  (separate plan and approval).

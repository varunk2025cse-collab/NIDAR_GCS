# ArduPilot Phase 2 — read-only safety preflight (D1)

Date: 2026-11-25 · Aircraft: D1, ArduCopter 4.6.3, system id 1, COM12 (USB),
propellers off · **Read-only: no parameter was written, no command sent, no
heartbeat added, GCS identity unchanged (245).**

## 1. What was built

| Piece | What it does |
|---|---|
| `app/drone/pymavlink_adapter.py` `read_parameters()` | Sends `PARAM_REQUEST_READ` (the only new outgoing message) and waits for `PARAM_VALUE`. Unanswered names are reported missing. There is no code path that can send `PARAM_SET` (tested). |
| `app/drone/ardupilot_config.py` | 33 rules over ArduCopter 4.x semantics. Every row: read / not returned, and one status — MISSING, DISABLED, MISMATCH, NOT_VALIDATED, MATCHES (identity only), INFO. Nothing is ever reported healthy. |
| `app/drone/connection.py` | Reads the configuration automatically ~2 s after an ArduPilot aircraft connects; cancelled on disconnect. |
| `POST /api/v1/drones/{id}/autopilot-config/refresh` | Operator re-read (read-only). |
| Drone detail (`autopilot_config`) + Fleet → Health "ArduPilot safety configuration (read-only)" | Table with value, status, meaning, read time, re-read button, launch-blocking summary. |
| Preflight `AUTOPILOT_SAFETY_CONFIG` | FAIL if not read yet or any blocking item; WARN ("configured, not validated") otherwise — never PASS. |

## 2. Evidence (D1, read through the GCS's own code)

Link: CONNECTED 2.3 s, identity VERIFIED. Requests sent: SET_MESSAGE_INTERVAL ×9,
REQUEST_MESSAGE ×2, **PARAM_REQUEST_READ ×40**; none refused; only unrequested
value STAT_RUNTIME (firmware's own counter). Independent read before/after
(`D:\gcs-e2e-profiles\d1_params_{before,after}_s9.json`): **70 parameters, no
change**; the 59 read this morning also unchanged. Not returned by this
firmware: `MAV_GCS_SYSID`, `GPS_TYPE` (renamed `GPS1_TYPE`), `MIS_DONE_BEHAVE`
(not an ArduCopter parameter).

| Area | Parameter | Value | Status | Expected ArduCopter behaviour / finding |
|---|---|---|---|---|
| Identity | SYSID_THISMAV | 1 | MATCHES | equals fleet.yaml |
| Identity | SYSID_MYGCS | 255 | **MISMATCH** | GCS failsafe watches 255 (Mission Planner/QGC default), RescueSwarm is 245 |
| Identity | SYSID_ENFORCE | 0 | INFO | accepts commands from any system id |
| Battery | BATT_MONITOR | 0 | **DISABLED** | no voltage/percentage at all → battery failsafes cannot trigger |
| Battery | BATT_CAPACITY | 3300 | INFO | mAh |
| Battery | BATT_LOW_VOLT | 10.5 | **MISMATCH** | set, but never measured (no monitor) |
| Battery | BATT_CRT_VOLT | 0 | **DISABLED** | critical level off |
| Battery | BATT_LOW_MAH / BATT_CRT_MAH | 0 / 0 | INFO | not used |
| Battery | BATT_FS_LOW_ACT / BATT_FS_CRT_ACT | 0 / 0 | **DISABLED** | warning only, no action |
| GCS link loss | FS_GCS_ENABLE | 1 (RTL) | **MISMATCH** | watches GCS 255; RescueSwarm sends no heartbeat → RescueSwarm link loss cannot trigger it |
| GCS link loss | FS_GCS_TIMEOUT | 5 s | INFO | |
| GCS link loss | FS_OPTIONS | 16 | INFO | continue in pilot-controlled modes on GCS failsafe |
| RC link loss | FS_THR_ENABLE | 1 (RTL) | NOT_VALIDATED | meaningless until an RC receiver is fitted ("PreArm: RC not found") |
| RC link loss | FS_THR_VALUE | 975 | INFO | PWM |
| Geofence | FENCE_ENABLE | 0 | **DISABLED** | onboard fence off: an uploaded fence would not be enforced |
| Geofence | FENCE_TYPE | 7 | NOT_VALIDATED | max altitude + circle + polygon |
| Geofence | FENCE_ACTION | 1 | NOT_VALIDATED | RTL, else Land |
| Geofence | FENCE_ALT_MAX | 10 m | INFO | **lower than a typical search altitude** — would breach once enabled |
| Geofence | FENCE_RADIUS | 300 m | INFO | |
| Return | RTL_ALT | 0 | **MISMATCH** | returns at current altitude; no separation between aircraft |
| Return | RTL_ALT_FINAL / RTL_CLIMB_MIN / RTL_SPEED | 0 / 0 / 0 | INFO | land at home / no min climb / WPNAV speed |
| EKF | FS_EKF_ACTION | 1 (Land) | NOT_VALIDATED | |
| EKF | FS_EKF_THRESH | 0.8 | INFO | default |
| EKF | AHRS_EKF_TYPE | 3 | INFO | EKF3 |
| EKF | GPS1_TYPE | 1 (auto) | NOT_VALIDATED | configured, but telemetry reports NO_GPS (no module detected) |
| EKF | ARMING_CHECK | 1 | NOT_VALIDATED | all pre-arm checks on |
| Compass | COMPASS_USE | 1 | **MISMATCH** | used for yaw, but **COMPASS_DEV_ID = 0**: no compass in slot 1 (offsets 464/888/150 remain from an earlier calibration) — consistent with "PreArm: Compass not healthy" |
| Compass | COMPASS_ENABLE | 1 | INFO | |
| Compass | COMPASS_DEV_ID | 0 | INFO | no compass recorded |

Summary: 1 MATCHES, 4 MISMATCH, 5 DISABLED (+compass mismatch after the rule
fix), 7 NOT_VALIDATED, 16 INFO. **Launch-blocking (10):** SYSID_MYGCS,
BATT_MONITOR, BATT_LOW_VOLT, BATT_CRT_VOLT, BATT_FS_LOW_ACT, BATT_FS_CRT_ACT,
FS_GCS_ENABLE, FENCE_ENABLE, RTL_ALT, COMPASS_USE.

## 3. Safety gaps on D1 (hardware/configuration — not changed)

1. No battery monitor → no battery data, no battery failsafe.
2. No compass detected, GPS not detected, no RC receiver → D1 cannot arm (ArduPilot's own pre-arm agrees).
3. Onboard fence disabled; FENCE_ALT_MAX 10 m too low for search altitudes.
4. RTL_ALT 0 → no return-altitude separation.
5. GCS failsafe cannot detect loss of RescueSwarm (identity + no heartbeat).

## 4. GCS identity — `SYSID_MYGCS` to 245 (not written)

Evidence: D1 `SYSID_MYGCS` 255 (five reads today), `FS_GCS_ENABLE` 1 (RTL),
`FS_GCS_TIMEOUT` 5 s, `SYSID_ENFORCE` 0; RescueSwarm 245/190; Mission Planner,
QGroundControl and MAVProxy default to 255.

Implications of setting `SYSID_MYGCS=245` on D1:

- ArduPilot's GCS failsafe would track RescueSwarm only. A Mission Planner/QGC
  session (255) used for diagnostics could no longer mask a lost RescueSwarm link.
- It has **no effect until RescueSwarm sends heartbeats** (Phase 3). Until then,
  nothing changes in the aircraft's behaviour; ArduPilot arms the GCS failsafe
  only after it has seen a heartbeat from `SYSID_MYGCS`.
- Once heartbeats exist: if RescueSwarm stops (crash, link loss, PC sleep) while
  armed, D1 performs `FS_GCS_ENABLE` (RTL) after 5 s — intended.
- With 245, Mission Planner/QGC can still connect and read; with a later
  `SYSID_ENFORCE=1` only RescueSwarm could command the aircraft.

**Recommendation for D1, D2, D3:** keep RescueSwarm at **245/190**; set
`SYSID_MYGCS=245` on each aircraft (one approved write each, read back,
logged); keep `SYSID_THISMAV` 1/2/3; consider `SYSID_ENFORCE=1` only after
heartbeats are validated. RescueSwarm heartbeat (Phase 3): one GCS heartbeat
per aircraft link at 1 Hz, `MAV_TYPE_GCS`, `MAV_AUTOPILOT_INVALID`, source
245/190, sent only while the link is up, added to the adapter allow-list.
Conflicts to avoid: no aircraft may use 245; no second RescueSwarm instance
may share 245 on the same network.

## 5. Tests

- Backend unit tests: **484 passed** (18 new in `tests/unit/test_ardupilot_phase2.py`): D1 values judged as above; nothing reported healthy for a fully configured aircraft; individual rules; compass not detected; renamed-parameter fallback; reader sends only `PARAM_REQUEST_READ` and reports missing; no `PARAM_SET` path; preflight gate (unread → FAIL, blocking → FAIL, clean → WARN).
- Lint clean; frontend 36 tests pass, type check and production build pass.

## 6. Unresolved questions

1. Is D1's compass absent, disconnected or replaced (offsets exist, DEV_ID 0)?
2. Which battery monitor/power module will D1 use (BATT_MONITOR type, voltage/current calibration)?
3. Agreed values for RTL_ALT per aircraft (separation) and FENCE_ALT_MAX vs mission search altitude.
4. Team approval for `SYSID_MYGCS=245` on D1 (and later D2/D3).
5. Phase 3 scope: heartbeat + which recovery command first.

## 7. Operator decisions after Phase 2 (2026-11-25)

| Item | Decision |
|---|---|
| `SYSID_MYGCS=245` on D1 | **HOLD** — nothing written; D1 keeps 255 |
| Hardware fixes (battery monitor, compass, GPS, RC receiver) | Team handles hardware and bench checks; no flight/safety threshold changes without approval |
| `RTL_ALT` / `FENCE_ALT_MAX` | **Team confirms target values first**; nothing proposed or written yet |
| Phase 3 (GCS heartbeat, recovery commands) | **WAIT** until hardware and altitude values are settled |

Standing conditions: propellers off D1 (COM12), QGroundControl closed,
RescueSwarm read-only/telemetry-only.

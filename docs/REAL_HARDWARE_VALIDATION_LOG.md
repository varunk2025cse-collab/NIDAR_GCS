# Real hardware validation log

Only tests that were actually executed are recorded here, with what was
observed. "Not run" means not run.

## Session 1 — 2026-11-25 — D1 flight controller, first discovery (passive)

Setup: flight controller connected to the Windows 11 ground station by USB.
Propellers: stated removed by the operator. No `.env` present; the GCS backend
was **not** running. Nothing was transmitted to the flight controller in this
session.

### 1.1 Windows device detection — EXECUTED, PASS

| Item | Observed |
|---|---|
| Ports reported by Windows | one: **COM12** |
| Friendly name | USB Serial Device (COM12) |
| USB ID | VID `1209`, PID `5741` |
| USB product string | **QuantumPulseDrone** |
| USB serial number | `34001C000751333235353430` (hex; looks like the MCU's factory unique ID — not yet confirmed against the autopilot's own UID) |
| Driver | Windows inbox USB serial (usbser), status OK, no device errors |

### 1.2 Port ownership — EXECUTED, PASS

No QGroundControl, Mission Planner, MAVProxy, mavsdk_server or Python process
was running. COM12 opened and closed successfully (nothing written).

### 1.3 Passive MAVLink listen, 15 s at 115200 — EXECUTED

Method: pymavlink opened COM12 and only read; writes were disabled in code.

| Item | Observed |
|---|---|
| First message | after 0.5 s |
| Corrupt frames | 0 |
| Senders | one: system id **1**, component id **1** |
| Messages | HEARTBEAT ×15 (1 Hz), TIMESYNC ×2 |
| Autopilot | **MAV_AUTOPILOT_ARDUPILOTMEGA (ArduPilot)** |
| Vehicle type | MAV_TYPE_QUADROTOR |
| System status | MAV_STATE_STANDBY |
| Armed | **false** |
| custom_mode | 0 (STABILIZE on ArduCopter) |
| MAVLink | version 2 framing (mavlink_version field 3) |

Result: heartbeat and identity are clean and match D1's configured system id
(1). **Telemetry was not received**: ArduPilot sends only heartbeats on USB
until a ground station requests data streams, so battery, GPS, attitude and
position cannot be observed passively.

### 1.4 Finding that blocks the next step

The project is designed and documented for **PX4**; this flight controller
runs **ArduPilot (ArduCopter)**. Parameter names, flight-mode names, failsafe
settings, the geofence/mission behaviour and parts of MAVSDK support differ
between the two. Per the safety rules ("stop if hardware identity is
ambiguous or unexpected"), integration paused for an operator decision:
keep ArduPilot (adapt and validate the GCS for it) or install PX4.

### Not run in this session

GCS backend connection (MAVSDK), identity verification inside the GCS,
telemetry in the Fleet screen, unplug/replug, backend restart, duplicate-port
test. These need the decision above and approval for MAVSDK's non-moving
messages (see the session notes in the chat).

## Session 2 — 2026-11-25 — D1, operator decisions and first GCS attach attempt

Operator decisions: **keep ArduPilot** on D1; **approved** non-moving MAVLink
requests only (identity/version/UID reads, telemetry stream requests), with
propellers off and parameter values compared before and after.

### 2.1 Parameter and version read (before) — EXECUTED

Sent only PARAM_REQUEST_READ and one MAV_CMD_REQUEST_MESSAGE(AUTOPILOT_VERSION);
the script refused any other outgoing message. Saved: `D:\gcs-e2e-profiles\d1_params_before.json`.

| Item | Value | Note |
|---|---|---|
| Firmware | ArduCopter **4.6.3**, official (git 8f8a4722) | |
| AUTOPILOT_VERSION uid | 0 (not reported) | no autopilot hardware UID available |
| SYSID_THISMAV | 1 | matches D1 |
| SR0_* / SR1_* / SR2_* | all 0 | no telemetry until a GCS requests streams |
| SERIAL0_PROTOCOL / BAUD | 1 (MAVLink1) / 115 | USB port |
| BATT_MONITOR | **0** | **no battery monitor configured** — battery telemetry will be absent |
| FS_GCS_ENABLE / FS_GCS_TIMEOUT | 1 / 5 s | |
| SYSID_MYGCS | **255** | GCS failsafe only tracks GCS id 255; RescueSwarm uses 245 — open issue |
| FS_THR_ENABLE / FS_EKF_ACTION | 1 / 1 | |
| BATT_FS_LOW_ACT / BATT_FS_CRT_ACT | 0 / 0 | battery failsafe actions off (and no monitor) |
| FENCE_ENABLE / ACTION / TYPE / RADIUS / ALT_MAX | **0** / 1 / 7 / 300 m / 10 m | onboard fence off |
| RTL_ALT | **0** | RTL at current altitude — open issue |
| ARMING_CHECK | 1 | all pre-arm checks enabled |
| Not present | MAV_GCS_SYSID, GPS_TYPE, MIS_DONE_BEHAVE | names differ in 4.6 |

No parameter was changed by RescueSwarm. The open issues above are recorded
for the safety roadmap; none was modified.

### 2.2 GCS code change for ArduPilot (software)

- `config/fleet.yaml`: D1 `autopilot: ARDUPILOT`. The identity check now
  rejects a different autopilot type on D1's port.
- Movement and upload commands (ARM, TAKEOFF, missions, GOTO, fence upload,
  payload) are **refused on ArduPilot** until validated there; RTL/LAND/HOLD
  and DISARM remain available.
- An all-zero autopilot UID is recorded as "not reported".
- The USB serial number of the port is recorded with the identity (evidence only).

### 2.3 Attach D1 through the GCS connection code (no database, no commands) — EXECUTED, FAIL

`serial://COM12:115200`, identity probe on and fail-closed, 40 s.

| Step | Result |
|---|---|
| Identity probe (passive) | **PASS** — system 1, component 1, MAV_AUTOPILOT_ARDUPILOTMEGA, quadrotor, ~1 s |
| MAVSDK attach | **FAIL** — Windows refused to start `mavsdk_server.exe`: `WinError 4551, An Application Control policy has blocked this file` |
| Cause (verified) | Smart App Control state = 1 (enforcing); `mavsdk_server.exe` Authenticode status NotSigned; Code Integrity events 3033/3077 name the file |
| GCS state shown | ERROR / not connected, telemetry all NO_DATA, retried with backoff — correct: no false CONNECTED |
| Telemetry | none received (MAVSDK never ran) |

### 2.4 Parameter read (after) — EXECUTED, PASS

59 parameters compared with 2.1: **no change**. Firmware unchanged.

### Blocker

Aircraft links cannot start on this computer while Smart App Control blocks
the unsigned `mavsdk_server.exe`. Decision required from the operator
(see the USB setup guide, "Windows blocked mavsdk_server").

## Session 3 — 2026-11-25 — D1 telemetry through the GCS over pymavlink

Operator decision: keep Smart App Control **on**; add a pymavlink ArduPilot
link, telemetry only. Propellers off. No arming, takeoff, motor, actuator,
calibration or flight command.

### 3.1 Software change

- `app/drone/pymavlink_adapter.py`: `PymavlinkArduPilotAdapter`, implementing
  the existing `DroneAdapter` interface. Chosen per aircraft by `link:` in
  `config/fleet.yaml`; D1 is `link: pymavlink`, D2/D3 remain `mavsdk`.
- It may transmit only `MAV_CMD_SET_MESSAGE_INTERVAL` and
  `MAV_CMD_REQUEST_MESSAGE` (allow-list enforced in code). It sends no GCS
  heartbeat, parameter write, mode change, arming or actuator command.
- `supported_commands` is empty, so the command service refuses every
  command for D1 with `LINK_SUPPORT` **before** anything is recorded as sent.
  Policy is unchanged: on ArduPilot, movement commands are refused
  (`AUTOPILOT_SUPPORT`); RTL/LAND/HOLD/DISARM remain permitted by policy but
  cannot be carried by this telemetry-only link yet.
- Unit tests: 431 passed (13 new adapter tests, architecture tests updated to
  allow exactly this one extra pymavlink importer).

### 3.2 Parameters before — EXECUTED

`D:\gcs-e2e-profiles\d1_params_before_s3.json` (59 parameters + version).

### 3.3 D1 through the GCS connection code, 40 s and 25 s runs — EXECUTED, PASS

| Item | Observed (25 s run) |
|---|---|
| IDENTIFYING → CONNECTED | **2.8 s** (2.9 s in the 40 s run) |
| Identity | **VERIFIED**: system 1, component 1, MAV_AUTOPILOT_ARDUPILOTMEGA, MAV_TYPE_QUADROTOR, firmware 4.6.3 |
| Hardware UID | not reported by the autopilot (uid 0); USB serial `34001C000751333235353430` recorded as evidence |
| Requests sent | SET_MESSAGE_INTERVAL ×9, REQUEST_MESSAGE ×2 — **all MAV_RESULT_ACCEPTED** |
| Refused-to-send | none attempted |
| Messages received | HEARTBEAT 24, ATTITUDE 95, GLOBAL_POSITION_INT 95, SYS_STATUS 23, GPS_RAW_INT 23, EXTENDED_SYS_STATE 23, EKF_STATUS_REPORT 23, MISSION_CURRENT 23, STATUSTEXT 2, AUTOPILOT_VERSION 1, COMMAND_ACK 11, TIMESYNC 2, PARAM_VALUE 1 |
| Unrequested PARAM_VALUE | `STAT_RUNTIME` = 16729 — ArduPilot's own runtime statistic, saved by the firmware itself; not caused by the GCS |
| Armed / mode / landed | false / STABILIZED / ON_GROUND, all FRESH |
| Attitude, heading | FRESH (heading 1.9°) |
| GPS | FRESH: **NO_GPS** (fix type 0, 0 satellites) — no GPS detected |
| Position, velocity, home | **NO_DATA** — correct: no GPS fix, so no position is invented |
| Battery | **NO_DATA** — correct: BATT_MONITOR = 0 |
| Health | FRESH |
| Status text from the FC | "PreArm: RC not found", "PreArm: Compass not healthy" |
| Rejected telemetry | none |
| Shutdown | link stopped cleanly, COM12 released |

### 3.4 Parameters after — EXECUTED, PASS

59 parameters compared with 3.2: **no change**. Compared with the first read
of the day (session 2): **no change**. SR0_* stream rates still 0 — the
interval requests were not saved.

### Still not done

Fleet screen in the console (needs the backend with a database), USB
unplug/replug, backend restart/reconnect, duplicate-port test.

## Session 4 — 2026-11-25 — Bench database, one-click start, Fleet screen

Team decision: **all three aircraft run ArduPilot** (`config/fleet.yaml`:
D1, D2, D3 `autopilot: ARDUPILOT`, `link: pymavlink`; D2/D3 stay disabled).

| Step | Result |
|---|---|
| Bench DB `rescueswarm_bench` created by the operator in pgAdmin (owner gcs, PostGIS 3.6.2) | **PASS**, re-verified read-only from the GCS |
| `.env` generated (bench, secrets hidden, D1 `serial://COM12:115200`, D2/D3 disabled) | **PASS** |
| Migrations (`python -m alembic upgrade head`; `alembic.exe` is blocked by Smart App Control) + `verify_schema` | **PASS** 8/8 |
| Operator ADMIN account created via bootstrap (username `yourname`; no demo accounts in bench mode) | **PASS** |
| `bench_env check` | **PASS** (warning: D1 hardware UID not pinned — the board reports none) |
| One-click launcher: COM12 found and free, backend healthy, console served | **PASS** after three launcher fixes (npm stderr, log file, output order) |
| D1 in the running GCS: IDENTIFYING → CONNECTED ~3 s, identity VERIFIED | **PASS** |
| Operator sign-in with own account, Fleet → D1 (operator screenshots) | **PASS**: CONNECTED, IDENTITY VERIFIED, `serial://COM12:115200`, sys id 1, mode STABILIZED, armed NO, in air NO, heading 011–012°, roll/pitch 1.0°/1.8°, GPS NO_GPS 0 sats, battery/position NO DATA, D2/D3 NOT CONFIGURED |
| Backend restart (stop → start) | **PASS**: D1 reconnected automatically, browser session reconnected |
| Hand-rotation test (heading follows) | **NOT YET RUN** — heading/attitude live values seen, rotation not yet reported |

Defects found on the real screens and fixed (software; regression tests added):

1. Roster/top-bar badge said "NO DATA" on a healthy link → now names what is
   missing ("NO BATTERY DATA", "NO GPS FIX").
2. TELEMETRY_STALE alert text kept the list from first raise (listed gps and
   flight_mode after they arrived) → re-raised when the list changes; now
   "missing: position, battery" within 1 s.
3. System → MAVLink showed FAILED "stale on every link" because it judged the
   link by *position* freshness → now judged by MAVLink traffic.
4. "PX4" wording across the console → autopilot-neutral; the fence wording no
   longer claims onboard enforcement (D1 `FENCE_ENABLE` = 0).
5. Sign-in error text was invisible (pink on pink) → readable.

Real D1 findings (not GCS defects, not changed): no GPS module detected, no
battery monitor (BATT_MONITOR 0), compass unhealthy, no RC receiver, RTL_ALT 0,
FENCE_ENABLE 0, SYSID_MYGCS 255 vs RescueSwarm 245.

## Session 5 — 2026-11-25 — USB unplug / replug

### 5.1 Unplug while connected — EXECUTED, PASS

Operator unplugged D1's USB cable at 14:29:31Z (props off, disarmed). Backend
log and operator screenshots:

| Expected | Observed |
|---|---|
| Loss noticed | serial read failed at 0 s (`ClearCommError ... device does not recognize the command`) |
| DEGRADED ≈ 3 s | **3.5 s**, LINK_DEGRADED warning |
| DISCONNECTED ≈ 10 s | **10.0 s**, one LINK_LOST critical alert ("no telemetry for 10.0s") |
| No frozen values | every value NO DATA; "last telemetry 23 s ago" shown |
| Identity re-checked on reconnect | identity reset to UNVERIFIED, commands refused |
| One alert, not one per retry | single LINK_LOST held through retries; other D1 alerts cleared into it |
| Cause shown | Fleet: **"Port not found: COM12 does not exist"** with the fix |
| Retries | attempts after 1, 2, 4, 8, 16, then every 30 s |

Improvement made: with PORT_NOT_FOUND the supervisor now checks the OS device
list once a second (opens nothing) and retries as soon as the port reappears,
instead of waiting out a 30 s backoff. Unit test added.

### 5.2 Start with D1 unplugged — EXECUTED, PASS

Launcher warned "PORT NOT FOUND" with the fix, started the GCS anyway, and
reported D1 NOT CONNECTED with the same reason. Nothing waited indefinitely.

### 5.3 Replug — PENDING (operator)

## Session 6 — 2026-11-25 — ArduPilot migration Phase 1 (software)

Software only; nothing sent to D1 (unplugged throughout). Changes: ArduCopter
mode names shown (STABILIZE, LOITER, RTL, SMART_RTL ...) with internal mode
meanings for verification; SMART_RTL / AUTO_RTL / BRAKE recognised as
failsafe modes (SMART_RTL_FAILSAFE alert); ArduPilot "PreArm:" messages on
the card and in Fleet → Health; health component `px4` → `autopilot`;
`SENT_TO_PX4` → `SENT_TO_AUTOPILOT` (historical rows still read); fleet
defaults ArduPilot/pymavlink; `MAV_SYS_ID` (PX4) corrected to `SYSID_THISMAV`
(ArduPilot) in guides and tools. Tests: backend 466 passed, frontend 36
passed, type check and build OK.

Hardware re-check after Phase 1: **PENDING** — needs D1 replugged: expect
CONNECTED + VERIFIED, mode shown as STABILIZE, PreArm list (RC not found,
Compass not healthy), parameters unchanged, fresh SYSID_MYGCS read.

## Session 7 — 2026-11-25 — D1 replug after Phase 1: D1 goes silent (OPEN)

| Time (UTC) | Observed |
|---|---|
| 16:02:11 | COM12 reappeared; GCS retried at once (replug improvement worked) |
| 16:02:16 | first attempt: serial error while the board was enumerating |
| 16:02:18 | **CONNECTED, identity VERIFIED** with the Phase 1 code |
| 16:02:23 / 16:02:30 | telemetry stopped → DEGRADED → DISCONNECTED (correct handling) |
| 16:02:31 → | identity probe: "no vehicle heartbeat within 15 s", repeatedly |
| ~16:05 | GCS stopped; passive listen on COM12, 15 s: **nothing received** |
| after operator power cycle | passive listen 15 s: nothing; raw read 10 s (DTR/RTS on, nothing written): **0 bytes** |

Windows still shows COM12 = "QuantumPulseDrone", serial 34001C000751333235353430,
status OK, but its last USB arrival time stayed at 16:02:16 UTC, i.e. Windows
did not register a USB disconnect/reconnect for the reported power cycle.

Assessment: the flight controller is enumerated and powered (LED lit) but
transmits nothing on USB. Not a GCS fault (GCS stopped, port free, raw bytes
zero). Cause unknown. RescueSwarm had sent only SET_MESSAGE_INTERVAL,
REQUEST_MESSAGE and PARAM_REQUEST_READ to D1 today (none stored on the FC;
parameters unchanged in every comparison). Phase 1 hardware check: connect +
identity VERIFIED observed once; mode name / PreArm list / parameter
comparison / fresh SYSID_MYGCS read **not completed**.

## Session 8 — 2026-11-25 — D1 recovered; Phase 1 hardware check PASS

Recovery: operator unplugged the USB cable **at the PC** for 15 s and replugged
(Windows recorded a new USB arrival 21:46:54 local; the earlier "power cycle"
had not re-enumerated USB). Centre LED flashing fast (disarmed, no GPS,
USB power only). Passive listen: heartbeats from the first moment —
system 1, component 1, ArduPilot quadrotor, disarmed, STANDBY, 15/15 s.
Session 7's silence was on the board/USB side; cause not determined.

| Check (Phase 1 code, no database, 40 s) | Result |
|---|---|
| IDENTIFYING → CONNECTED | **2.1 s**, identity **VERIFIED** |
| Stayed connected | **yes, 40 s**, no silence |
| Mode shown | **STABILIZE** (ArduPilot name) |
| PreArm list | "Compass not healthy", "RC not found" (empty for the first ~5 s until ArduPilot repeats them) |
| Requests | SET_MESSAGE_INTERVAL ×9, REQUEST_MESSAGE ×2 — all ACCEPTED |
| Unrequested | STAT_RUNTIME only (firmware's own counter) |
| Parameters before → after (59) | **no change**; also unchanged vs the first read of the day |
| Fresh `SYSID_MYGCS` read | **255** (THISMAV 1, ENFORCE 0, FS_GCS_ENABLE 1, FS_GCS_TIMEOUT 5) |
| Full GCS restarted (one-click) | D1 CONNECTED, identity verified |

Phase 1 hardware check: **PASS**.

## Session 9 — 2026-11-25 — Phase 2 read-only safety preflight (D1)

GCS stopped; independent read before; D1 through the GCS code 45 s
(CONNECTED 2.3 s, VERIFIED; PARAM_REQUEST_READ ×40, SET_MESSAGE_INTERVAL ×9,
REQUEST_MESSAGE ×2, all others none); independent read after: **70 parameters,
no change** (59 also unchanged since the morning). GCS restarted; it read the
configuration automatically after connecting. Full results and the 10
launch-blocking items: `docs/ARDUPILOT_PHASE2_PREFLIGHT_REPORT.md`. Rule fix
during the session: COMPASS_USE 1 with COMPASS_DEV_ID 0 is now a MISMATCH.
No parameter written.

## Session 10 — 2026-11-25 — Command buttons reflect backend gates

Change: the drone card carries `command_blocks` (from `app/drone/command_policy.py`,
the same rules the command service enforces); the console greys out blocked
buttons with that reason. Tests: backend 487, frontend 37 passed.

Operator verification on the running GCS (D1 on COM12, props off): Fleet →
D1 → Commands buttons **greyed out**, including Hold and Arm (telemetry-only
link). **PASS.** Nothing sent to D1.

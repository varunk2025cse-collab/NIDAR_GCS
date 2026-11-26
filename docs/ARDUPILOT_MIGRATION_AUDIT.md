# ArduPilot migration audit

Date: 2026-11-25 · Branch `main` (HEAD `a8edfe4`; 55 modified + 30 untracked
files preserved, nothing committed) · Audit only: **no code, configuration,
database or flight-controller change was made for this document.**

Project decision (confirmed): **all three aircraft run ArduPilot. No PX4.**
MAVLink is the protocol; ArduPilot is the firmware.

Evidence base: repository inspection (grep, file reads) and the D1 bench
sessions in `REAL_HARDWARE_VALIDATION_LOG.md` (ArduCopter 4.6.3 on COM12).
Items marked **UNVERIFIED** are expectations that need a bench test to confirm.

## 1. Inventory of PX4 references

| Area | Files | Lines mentioning PX4 | Nature |
|---|---|---|---|
| Backend `app/` | 22 | 74 | mostly comments/docstrings; 5 behavioural/API items (§2) |
| Frontend `frontend/src/` | 4 | 5 | `SENT_TO_PX4` state code (×4), `px4` component key (×1). Visible labels were already neutralised on 2026-11-25. |
| Tests `tests/` | 12 | 25 | comments, fixtures, `tests/hardware/test_px4_stages.py` |
| Scripts | 2 | 4 | informational |
| Config | 1 | 1 | comment in `config/fleet.yaml` |
| Docs | 16 | 121 | PX4 procedures and parameter names (§5) |
| `.env.example`, launcher, README | 3 | 7 | wording |

## 2. Behavioural / API items naming PX4

| # | Location | What it does | Impact on ArduPilot | Proposed change |
|---|---|---|---|---|
| A1 | `app/core/enums.py` `CommandState.SENT_TO_PX4` | Stored in `drone_commands`/`command_transitions`, returned by the API, shown in History | Misleading name; works | Add `SENT_TO_AUTOPILOT`, keep reading the old value (data migration, low risk) |
| A2 | `app/services/system_health.py` `_check_px4`, component id `"px4"` | Health of "flight controllers" | Label wrong; logic generic | Rename component to `autopilot`; frontend accepts both keys |
| A3 | `app/core/config.py` `autopilot: "PX4" \| "ARDUPILOT"`, `link` default `mavsdk` | Per-aircraft firmware/link | Fleet now all ARDUPILOT/pymavlink; defaults still PX4-era | Default `autopilot: ARDUPILOT`, `link: pymavlink`; keep PX4 value only as "rejected on the wire" |
| A4 | `app/drone/connection.py` `AUTOPILOT_HEARTBEAT_NAME` | Identity check on autopilot type | Correct and needed | Keep |
| A5 | `app/main.py` API description | Says values come from "real PX4 telemetry" | Wording | Reword |

## 3. PX4 semantics embedded in logic (the real risks)

| # | Component | Evidence | Risk on ArduPilot | Status |
|---|---|---|---|---|
| S1 | **Flight-mode vocabulary** | `command_service.py` `_VERIFICATION` and `_COMMANDED_MODE` use `HOLD`, `MISSION`, `RETURN_TO_LAUNCH`, `PAUSED`; `safety_engine.py:499` failsafe detection checks `RETURN_TO_LAUNCH`/`LAND` | The pymavlink adapter maps ArduCopter modes onto these names (LOITER→HOLD, AUTO→MISSION, RTL→RETURN_TO_LAUNCH). Operators see `STABILIZED`/`HOLD`, not ArduPilot's `STABILIZE`/`LOITER`. `SMART_RTL`, `AUTO_RTL`, `BRAKE` are **not** treated as failsafe modes, so an ArduPilot SmartRTL failsafe would raise no alert | Confirmed by code |
| S2 | **GOTO** (delivery dispatch) | MAVSDK `goto_location` (PX4 reposition); verification expects `HOLD` | ArduCopter flies to a point in **GUIDED** | Needs ArduPilot implementation |
| S3 | **PAUSE / RESUME** | MAVSDK `pause_mission` → PX4 Hold; verified as `HOLD`/`PAUSED` | ArduCopter pauses AUTO with `MAV_CMD_DO_PAUSE_CONTINUE` (mode may stay AUTO) or by a mode change to LOITER/BRAKE; current verification would report failure | Needs design + bench test |
| S4 | **Mission upload numbering** | `search_manager.sync_progress` requires `MISSION_CURRENT.total == uploaded_item_count`; completion when `current >= total` | ArduPilot reserves mission item 0 for home; totals are expected to differ by one, so sectors may never complete | **UNVERIFIED** (needs a props-off mission upload) |
| S5 | **Mission item fields** | `MissionItemSpec` per-item speed and acceptance radius (`search_manager.py:389`) | ArduCopter: speed via `MAV_CMD_DO_CHANGE_SPEED` items; per-waypoint acceptance radius likely ignored in favour of `WPNAV_RADIUS` | **UNVERIFIED** |
| S6 | **RTL after mission** | `set_return_to_launch_after_mission` (PX4 mission setting) | ArduPilot: append a `NAV_RETURN_TO_LAUNCH` item (or rely on `AUTO_OPTIONS`) | Needs implementation |
| S7 | **Takeoff** | MAVSDK `action.takeoff` + `set_takeoff_altitude` | ArduCopter takeoff = GUIDED + arm + `NAV_TAKEOFF`; behaviour through MAVSDK unproven | Needs implementation |
| S8 | **Geofence** | Upload via MAVSDK geofence plugin; preflight only checks a fence *exists in the GCS* | ArduPilot enforces a fence only with `FENCE_ENABLE=1`, the right `FENCE_TYPE` bits (polygon = 4) and `FENCE_ACTION`. D1 has `FENCE_ENABLE=0` | GCS must read these parameters in preflight |
| S9 | **Failsafe parameters** | Docs and audit list PX4 names (`NAV_DLL_ACT`, `COM_LOW_BAT_ACT`, `GF_ACTION`, `RTL_RETURN_ALT`) | ArduPilot equivalents: `FS_GCS_ENABLE`/`FS_GCS_TIMEOUT`, `FS_THR_ENABLE`, `BATT_FS_LOW_ACT`/`BATT_FS_CRT_ACT`/`BATT_LOW_VOLT`/`BATT_CRT_VOLT`, `FENCE_ACTION`, `RTL_ALT`, `FS_EKF_ACTION`. D1: `BATT_MONITOR=0`, `BATT_FS_*_ACT=0`, `RTL_ALT=0`, `FENCE_ENABLE=0` | GCS never reads them yet |
| S10 | **GCS identity for failsafe** | RescueSwarm sends as system 245 (`CONNECTION__GCS_SYSTEM_ID`) | ArduPilot's GCS failsafe tracks `SYSID_MYGCS` (D1 = 255); the pymavlink adapter currently sends **no** heartbeat at all, so no RescueSwarm link counts for FS_GCS | Decide GCS system id and heartbeat policy before commands are enabled |
| S11 | **Hardware identity** | Identity pin = autopilot `uid`/`uid2` (`expected_hardware_uid`) | D1 reports `uid = 0` and no usable `uid2`; only the USB serial `34001C000751333235353430` identifies the board, and only over USB | Need an ArduPilot identity rule (§ plan) |
| S12 | **Health semantics** | `HealthReport` fields from MAVSDK; pymavlink derives them from `SYS_STATUS` + `EKF_STATUS_REPORT` | Reasonable mapping; `armable` = ArduPilot pre-arm bit; ArduPilot pre-arm *reasons* only arrive as STATUSTEXT ("PreArm: …") | Surface pre-arm messages explicitly |
| S13 | **Telemetry rates** | `TelemetryRatesConfig` is used by the MAVSDK adapter only | pymavlink adapter hard-codes its stream list | Use configuration; keep radio bandwidth in mind |
| S14 | **Payload release** | No adapter binding exists (readiness audit R1) | ArduPilot: `MAV_CMD_DO_GRIPPER` (GRIP_*) or `MAV_CMD_DO_SET_SERVO` | Hardware-dependent |
| S15 | **Battery** | Battery only from SYS_STATUS / BATTERY_STATUS | Correct; D1 shows NO DATA because `BATT_MONITOR=0` (a vehicle-configuration gap, not a GCS defect) | Keep honest |

## 4. Adapter suitability (evidence, not assumption)

| | MAVSDK adapter (`link: mavsdk`) | pymavlink adapter (`link: pymavlink`) |
|---|---|---|
| Runs on this ground station | **No** — Windows Smart App Control blocks the unsigned `mavsdk_server.exe` (WinError 4551, Code Integrity events 3033/3077; log session 2) | **Yes** (session 3) |
| Identity / telemetry on D1 (ArduCopter 4.6.3) | Never ran | **Verified**: CONNECTED in 2.8 s, identity VERIFIED, armed/mode/landed/attitude/heading/GPS/health fresh; parameters unchanged |
| ArduPilot command semantics | Built on PX4 behaviour (S2, S3, S6, S7); ArduPilot behaviour **not tested by this project** | **None yet** (telemetry-only stage 1; commands refused with LINK_SUPPORT) |
| Missions / fence | MAVSDK plugins; ArduPilot behaviour **UNVERIFIED** | Not implemented |
| Conclusion | Not usable for this fleet on this ground station; no evidence it handles ArduPilot correctly | The only working link; must be extended deliberately, one validated command at a time |

## 5. Documentation and tests that are PX4-specific

- `docs/PX4_BENCH_VALIDATION.md`, `docs/PHASE_2_PX4_INTEGRATION.md`,
  `docs/hardware-validation.md`, `docs/deployment.md` §5 (PX4 parameters),
  `docs/COMMAND_VERIFICATION.md`, `docs/dashboard-data-sources.md`,
  `docs/architecture.md`, `docs/READINESS_AUDIT.md`.
- `tests/hardware/test_px4_stages.py` (MAVSDK-based hardware stages).
- Unit tests and fakes use PX4 mode names via the shared vocabulary (S1).

## 6. What is already correct for ArduPilot

- Identity: system id **and** autopilot type checked on the wire, fail-closed.
- `config/fleet.yaml`: D1, D2, D3 `autopilot: ARDUPILOT`, `link: pymavlink`.
- On ArduPilot, movement/upload commands are refused (`AUTOPILOT_SUPPORT`);
  the telemetry-only link refuses every command (`LINK_SUPPORT`).
- Telemetry honesty: missing GPS/battery shown as NO DATA; link loss →
  DEGRADED/DISCONNECTED with values cleared; replug reconnect.
- Console labels are autopilot-neutral.

## 7. Status update — 2026-11-26 (ArduPilot command integration, SITL-gated)

What was already implemented before this update: §6, plus Phase 1
(vocabulary, SmartRTL failsafe recognition, `SENT_TO_AUTOPILOT`) and Phase 2
(read-only safety parameters, preflight `AUTOPILOT_SAFETY_CONFIG`).

What changed (software only; no real aircraft touched):

| Ref | Item | Resolution | Evidence |
|---|---|---|---|
| S1 | Mode vocabulary | Done in Phase 1; mode *changes* now use ArduCopter custom modes (`DO_SET_MODE`: LOITER, RTL, LAND, GUIDED, AUTO) | unit + protocol sim |
| S2 | GOTO | `MAV_CMD_DO_REPOSITION` (COMMAND_INT, AMSL, change-to-GUIDED flag); never reported COMPLETED; refused on the ground | protocol sim |
| S3 | Pause/resume | Pause = LOITER; resume = AUTO from the current item; resume only aircraft that were flying a plan | protocol sim |
| S4 | Mission numbering | Item 0 = home; progress counted in GCS waypoints from MISSION_CURRENT / MISSION_ITEM_REACHED / mission_state, so `total` equals the uploaded waypoint count | unit + protocol sim |
| S5 | Item fields | Speed via `DO_CHANGE_SPEED` items; acceptance radius/yaw sent in param2/param4 (**UNVERIFIED** whether ArduCopter honours them) | protocol sim |
| S6 | RTL after mission | Appends `NAV_RETURN_TO_LAUNCH` at the next upload | unit |
| S7 | Takeoff | GUIDED → `NAV_TAKEOFF`; explicit altitude required; complete only at height | unit + protocol sim |
| S8 | Geofence | Upload via mission type FENCE (polygon vertices) with read-back; enforcement still depends on `FENCE_ENABLE`/`FENCE_TYPE` (read-only) | protocol sim |
| S9 | Failsafe parameters | Read-only rules (Phase 2) + SmartRTL (`SRTL_POINTS` vs actions that select SmartRTL) | unit |
| S10 | GCS heartbeat | Implemented, **SITL links only**; hardware stays HOLD | protocol sim |
| S11 | Hardware identity | Unchanged (open) | — |
| S12 | Pre-arm reasons | ARM rejections now carry the "PreArm: …" STATUSTEXT | protocol sim |
| S13 | Telemetry rates config | Open | — |
| S14 | Payload release | Not implemented (open) | — |
| S15 | Battery honesty | Unchanged, correct | — |

New ArduPilot-specific findings and fixes: TAKEOFF verification by altitude,
RESUME targeting, AIRBORNE precondition, simulator proof (`SIM_SPEEDUP`)
before any heartbeat/command — see `ARDUPILOT_SITL_VALIDATION.md` §4.

Remaining PX4-era code, documented rather than removed: `mavsdk_adapter.py`
(reference, unused by the fleet), `CommandState.SENT_TO_MAVSDK` (stored enum
name), `tests/hardware/test_px4_stages.py`, superseded PX4 documents (marked).

Readiness and blockers: `ARDUPILOT_FLEET_READINESS.md`.

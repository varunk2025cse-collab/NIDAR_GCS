# Pre-bench readiness audit

Date: 2026-11-25 · Branch `main` (HEAD `a8edfe4`, uncommitted work preserved) ·
**Software audit only. No aircraft was connected, armed or commanded.**
Every "aircraft" in the tests below is a `FakeDroneAdapter` test double.

## Final decision

**B. SOFTWARE READY, HARDWARE VALIDATION PENDING** — for **propeller-removed bench
validation only**, provided the four bench preconditions in section 7 are met
first. This does **not** authorise flight. Several items are flight blockers
(section 5), most importantly: payload release is not implemented, PX4
failsafe parameters are never verified by the GCS, and simultaneous takeoff
of all three aircraft has no altitude/time deconfliction.

## 1. Readiness table

| Subsystem | Status | Evidence | Remaining blocker |
|---|---|---|---|
| One-Click Start | PASS (software) | Full path traced (below). `test_readiness_fixes.py`: order fence→plan→arm→takeoff→search; fence or plan refusal arms nothing; no MISSION-mode evidence holds in TAKEOFF; partial start reported per aircraft | Bench test against real PX4; deconfliction (R3) before flight |
| Mission orchestrator | PARTIAL | State machine, per-aircraft results, restart recovery tested | One sector per scout auto-started; no auto-advance or auto-complete (R5); post-mission behaviour unset (R4) |
| D1 integration | BLOCKED BY HARDWARE | Adapter, identity, telemetry validation unit-tested with fakes | `expected_hardware_uid` null; never connected |
| D2 integration | BLOCKED BY HARDWARE | as D1 | as D1 |
| D3 integration | BLOCKED BY HARDWARE | as D1; delivery workflow tested with fakes | as D1; payload (R1) |
| PX4/MAVLink | BLOCKED BY HARDWARE | Single command surface (`CommandService._dispatch`), ACK ≠ success, verification on telemetry, architecture tests | No SITL/HITL/real PX4 run in this audit |
| Autonomous search | PARTIAL | Plan upload/start in one-click; progress monitored every 2 s; completion only on progress matching the uploaded plan | Coverage = PX4 mission progress, not camera footprint; multi-sector sequencing manual |
| Sector coordination | PARTIAL | Partitioning/assignment exist; preflight now fails empty or foreign-assigned sectors, warns idle scouts | No airspace deconfliction between scouts/D3 (R3) |
| Survivor detection | PARTIAL | Ingestion, validation, dedupe, operator confirm/reject tested; overlay only from attributed, accepted, recent detections | Onboard detector not in repo; must send `camera_metadata.camera_id` |
| Camera streaming | BLOCKED BY HARDWARE | Token/auth/state logic unit-tested against a **mocked** gateway API; 20/20 live API checks with no gateway | No real MediaMTX, camera or Pi tested |
| Aid delivery | NOT IMPLEMENTED (release) / PARTIAL | States, safety gates, energy-model gate, arrival from fresh position, confirmation-only DELIVERED | GCS has no payload actuator command (R1) |
| Geofence | PASS (software) | Preflight requires fence; upload must be accepted by every aircraft before arming; goto checked against the aircraft's mission fence | PX4 `GF_ACTION` never verified (R2) |
| RTL and failsafes | PARTIAL | RTL-all re-sends every press; abort RTLs unknown-in-air; failsafe-mode alerts correct | PX4 failsafe params never read (R2) |
| Emergency abort | PASS (software) | Per-aircraft result; PARTIAL_ABORT_FAILURE on any non-compliance; restart during abort closes as outcome-unknown | Bench test |
| Telemetry verification | PASS (software) | Freshness policy, evidence must arrive after the command, existing suites | Bench test |
| Operator workspaces | PASS (smoke) | 9 workspaces × 3 widths, no layout/script errors; launch outcome now shown per aircraft | Planning E2E not re-run (needs approved DB copy) |
| Deployment security | PARTIAL | Bench/field now refuse default `SECRET_KEY` and placeholder keys | No `.env`; demo accounts in `nidar_gcs`; HTTP signalling (R13) |

## 2. One-Click Start: execution path (verified in code and tests)

1. **Button**: Planning → Launch step → "Launch mission"
   (`frontend/src/workspaces/Planning.tsx`, `LaunchStep`), disabled unless
   operator role, planning state, and a passing preflight < 2 min old.
2. **Client**: `api.startMission` → `POST /api/v1/missions/{id}/start`.
3. **Endpoint**: `app/api/missions.py::start_mission` (OPERATOR role).
4. **Orchestrator**: `MissionManager.start` (`app/services/mission_manager.py`),
   under a per-mission lock:
   1. `run_preflight` → `PreflightService.run`: mission config, conflicting
      missions, geofence present, plan (per-sector waypoints, aircraft on the
      mission), and per aircraft: link, **identity verified**, telemetry
      freshness, GPS 3D fix/satellites, battery ≥ takeoff minimum, health,
      home, not already armed, inside geofence; D3: payload + energy model.
      Any FAIL → back to READY, `PreflightFailedError`. No override.
   2. `UPLOAD_GEOFENCE` to every aircraft — must be accepted by all.
   3. `UPLOAD_MISSION` of each scout's first ASSIGNED sector — must be accepted.
      Refusal of 2 or 3 → READY, **nothing armed**.
   4. `ARM` all → verified `armed=True`; any failure → disarm the others, FAILED.
   5. `TAKEOFF` all → verified `in_air=True`; any failure → held in TAKEOFF.
   6. `START_MISSION` scouts → verified `flight_mode=MISSION`; sector →
      IN_PROGRESS per scout. None → held in TAKEOFF; some → SEARCHING with the
      failures named.
5. **Commands**: `CommandService.execute` → preconditions (link, identity,
   freshness, battery/GPS for flight commands) → `MavsdkDroneAdapter` →
   verification on telemetry that arrived *after* sending.
6. **Monitoring**: `SearchSectorManager` progress loop (2 s),
   `SafetyEngine` (alerts), delivery arrival monitors, websocket broadcast.

Operator-visible distinctions: *accepted* (HTTP 200 + per-aircraft
"acknowledged only"), *started* (SEARCHING, "observed in telemetry"),
*in progress* (sector %, measured), *completed* (sector COMPLETED on matching
progress), *unknown* (TIMEOUT/UNKNOWN command states; restart-interrupted
workflows recorded as such).

## 3. Defects found and fixed

| # | Severity | Defect | Fix | Regression test |
|---|---|---|---|---|
| F1 | CRITICAL | Workflow idempotency keys were fixed per mission, so a **second RTL-ALL sent no RTL**, a second pause sent nothing yet marked the mission PAUSED, sector-start retries and geofence re-uploads replayed old results | Per-run keys in `mission_manager`, `search_manager`, `api/geofences` | `test_second_rtl_all_sends_rtl_again`, `test_second_pause_in_a_mission_reaches_the_aircraft` |
| F2 | CRITICAL | Geofence upload result ignored; aircraft armed without an onboard fence | Upload before ARMING; any refusal → READY, nothing armed | `test_refused_geofence_stops_the_start_before_anything_arms` |
| F3 | HIGH | "Start" ended at takeoff; mission SEARCHING while scouts hovered | Plan upload on ground, START_MISSION after takeoff, SEARCHING on MISSION-mode evidence | `test_one_click_start_…`, `test_refused_search_plan_…`, `test_no_confirmed_search_…`, `test_partial_search_start_…`, `test_acknowledged_but_unobserved_start_…` |
| F4 | HIGH | Launch UI discarded the workflow result and moved on after any HTTP 200 | `LaunchOutcome` panel; only SEARCHING + all confirmed navigates | type check + build |
| F5 | HIGH | Abort sent DISARM when in-air state was unknown | DISARM only if known on ground, else RTL | `test_abort_disarms_only_aircraft_known_to_be_on_the_ground` (5 cases) |
| F6 | HIGH | No detection of arming without a GCS command | `UNCOMMANDED_ARMING` critical alert (persisted, audited) | `test_arming_without_a_gcs_command_is_alerted`, `test_gcs_arming_is_not_alerted_and_disarm_resets` |
| F7 | HIGH | Failsafe-mode alert fired after every GCS RTL, and was suppressed for D3 during delivery | Compare with last GCS-commanded mode | `test_commanded_rtl_is_not_reported_as_a_failsafe`, `test_px4_failsafe_on_the_delivery_aircraft_is_alerted` |
| F8 | HIGH | Search progress only updated on a manual "sync" | Background progress loop | `test_progress_loop_runs_without_an_operator` |
| F9 | MEDIUM | Any mission progress could complete a sector | Must match the uploaded item count, link connected | `test_sector_completes_only_on_progress_for_the_uploaded_plan` |
| F10 | HIGH | Backend restart lost mission/fence/clock/sector/delivery context; restart during abort left an un-abortable mission | `restore_active`, `restore_assignments`, `restore_monitors` at start-up | read-only SQL check against real schema; startup log `live_context_restored` |
| F11 | MEDIUM | Delivery AT_TARGET could be declared from a stale position | Requires FRESH position and live link | `test_arrival_is_recorded_from_a_fresh_position`, `test_stale_position_…` |
| F12 | MEDIUM | `goto` without `mission_id` skipped the geofence | Falls back to the aircraft's mission | code review (API) |
| F13 | MEDIUM | Preflight passed an assigned sector with no waypoints / on a foreign aircraft | Per-sector check; idle-scout warning | read-only SQL check |
| F14 | MEDIUM | Partial pause/resume reported as full | Detail names unconfirmed aircraft | `test_partial_pause_names_the_aircraft_that_did_not_pause` |
| F15 | MEDIUM | Release endpoint said "Release commanded" though nothing is sent | Honest wording, `release_commanded: false` | code review |
| F16 | HIGH | Bench/field would start with default `SECRET_KEY` and placeholder keys | Config validator refuses outside development | `test_bench_and_field_refuse_placeholder_secrets` |

## 4. Tests run

| Suite | Result |
|---|---|
| Backend unit (`tests/unit`) | **383 passed, 0 failed** (23 new for this audit + 31 camera gateway) |
| Lint (ruff, `app` + `tests/unit`) | clean |
| Backend integration (`tests/integration`) | **16 skipped** — no disposable PostGIS database available (see R8) |
| Hardware (`tests/hardware`) | **not run** — talks to real flight controllers |
| Frontend unit | 34 passed |
| Type check / production build | pass / pass; one copy of React |
| Frontend lint | not available (no linter configured) |
| Workspace smoke (9 × 1600/1366/1024) | no layout or script errors |
| Live API (camera admission, running backend) | 20/20 |
| New SQL against the real schema | 17 SELECTs, transaction rolled back, nothing written |
| Planning E2E | **not re-run** (needs approved database copy) |

## 5. Remaining defects and blockers

| # | Severity | Item | What is needed |
|---|---|---|---|
| R1 | FLIGHT BLOCKER | No payload release command (no gripper/servo binding in the adapter) | Payload hardware, its MAVLink/actuator interface, bench test |
| R2 | FLIGHT BLOCKER | GCS never reads PX4 failsafe parameters (`NAV_DLL_ACT`, `COM_DL_LOSS_T`, `COM_LOW_BAT_ACT`, `BAT_*_THR`, `GF_ACTION`, `RTL_RETURN_ALT`); the "PX4 owns failsafes" design is unverified | Read-only param check in preflight (needs SITL to build/verify), or a signed bench checklist per airframe |
| R3 | FLIGHT BLOCKER | All aircraft, including D3, take off from the launch point to the same altitude at the same time; D3 then hovers for the whole search | Operations decision: per-aircraft altitude separation and/or staggered takeoff |
| R4 | HIGH | Behaviour after a sector plan ends is PX4 default (loiter); RTL-after-mission is never set | Decide and configure; bench test |
| R5 | MEDIUM | One sector per scout auto-started; remaining sectors and mission completion are manual | Acceptable for bench; design before flight |
| R6 | MEDIUM | Delivery EN_ROUTE on GOTO acknowledgement (arrival is evidence-based) | Optional movement verification |
| R7 | MEDIUM | Camera playback tokens reusable within 60 s (bound to camera + gateway path) | Single-use nonce once MediaMTX hook behaviour is confirmed |
| R8 | MEDIUM | Integration tests need PostGIS; `gcs` cannot create the extension, and copying `nidar_gcs` would copy production data | Your approval for either a superuser-created empty PostGIS DB or a template copy |
| R9 | MEDIUM | Onboard detector not in this repository; overlay needs `camera_id` | Companion software + contract test |
| R10 | HIGH (bench) | `expected_hardware_uid` is null for D1–D3: identity is system-id only | Record UIDs at first bench contact |
| R11 | HIGH (bench) | `nidar_gcs` contains demo accounts with a published password (one ADMIN) | Disable/rotate before any bench session on a shared network |
| R12 | MEDIUM | Restart during ARMING/TAKEOFF raises a CRITICAL event but cannot know the outcome | Operator procedure |
| R13 | MEDIUM | No `.env`; backend binds 127.0.0.1; WHEP signalling/auth hook over HTTP | Bench `.env`, mission-network binding, trusted LAN |

## 6. Hardware and equipment required

Three PX4 airframes (D1, D2 scouts; D3 delivery) with propellers removable;
three Raspberry Pi 5 companions; RGB cameras (×3) and a thermal camera (D1);
telemetry radios / mission-network router; ground station laptop; payload
mechanism for D3; RC transmitters with safety pilots; bench power supplies;
a stopwatch/display for latency tests.

## 7. Bench validation checklist (props off), in priority order

Preconditions: `.env` with real secrets and `ENVIRONMENT=bench`; demo
accounts disabled; backend bound to the mission network; a dedicated bench
database (not `nidar_gcs`).

1. **Identity**: each aircraft connects; system id and hardware UID read;
   UIDs written to `fleet.yaml`; swap two radios → REJECTED and commands refused.
2. **Telemetry**: freshness, GPS, battery, mode, armed/in-air on all three;
   unplug a radio → STALE → link-lost alert.
3. **PX4 failsafe parameters** (R2): read and record per airframe; trigger
   data-link loss and low-battery on the bench, observe PX4 mode change and
   the GCS `AUTOPILOT_FAILSAFE_MODE` alert.
4. **Uncommanded arming**: arm from RC → `UNCOMMANDED_ARMING` alert.
5. **Geofence**: upload; reject on one aircraft (wrong fence) → start stops,
   nothing arms; read back the fence from PX4.
6. **One-click start, props off**: preflight → upload → ARM verified →
   TAKEOFF acknowledged (aircraft will not leave the ground: record exactly
   what PX4 reports) → abort → DISARM verified.
7. **RTL-ALL twice / pause twice**: second press reaches each aircraft (command log).
8. **Backend restart mid-mission**: context restored; abort still works.
9. **Mission upload**: plan read back from PX4 matches waypoints; START_MISSION mode change.
10. **Cameras**: `docs/video-gateway.md` section 7.
11. **Delivery**: dispatch gating, arrival, confirmation endpoint; payload (R1) once integrated.

## 8. Files changed in this audit

Backend: `app/services/mission_manager.py`, `app/services/search_manager.py`,
`app/services/command_service.py`, `app/services/safety_engine.py`,
`app/services/delivery_manager.py`, `app/services/preflight.py`,
`app/drone/state.py`, `app/drone/connection.py`, `app/container.py`,
`app/core/config.py`, `app/api/drones.py`, `app/api/geofences.py`.
Frontend: `frontend/src/workspaces/Planning.tsx`.
Tests: `tests/unit/test_readiness_fixes.py` (new),
`tests/unit/test_readiness_evidence.py` (new),
`tests/unit/test_identity_status.py` (bench settings now need a real secret).
Docs: this file.
(Camera pipeline and UI redesign changes from earlier sessions are also
uncommitted in the tree; nothing was committed or pushed.)

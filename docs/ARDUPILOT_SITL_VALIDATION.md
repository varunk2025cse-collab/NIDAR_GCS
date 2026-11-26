# ArduPilot SITL validation — RescueSwarm GCS

Date: 2026-11-26 · Fleet: D1, D2, D3 — all ArduCopter · Real hardware: **untouched**
(D1 stays telemetry-only on COM12; no command, heartbeat, parameter write or
mission was sent to any real aircraft).

## 1. Status in one paragraph

**ArduPilot SITL has NOT been run on this ground station yet.** The Windows
SITL build (`ArduCopter.elf`, ArduPilot's "CopterStable" build for Mission
Planner) was downloaded to `D:\ardupilot-sitl\CopterStable\`, but executing it
was blocked by this session's permission policy (an unsigned downloaded
executable). WSL is not installed (`wsl -l` → "Class not registered") and
Docker Desktop is not running, so the Linux SITL route is not available
either. Installing WSL or allowing the binary is a decision for the operator.
Everything that could be done without running ArduPilot has been done: the
command adapter, a three-vehicle **MAVLink protocol simulator** test suite,
the SITL launch kit and an automated SITL validation runner that is ready to
run. **No capability in this document is claimed as SITL-validated.**

## 2. Three evidence classes (never mixed)

| Class | What it is | Proves | Does not prove |
|---|---|---|---|
| **Unit / mock** | `FakeDroneAdapter` (tests/fakes.py) and pure functions | GCS orchestration and safety logic | anything about MAVLink or ArduPilot |
| **Protocol simulator** | `tests/mavlink_sim.py`: a stand-in vehicle speaking real MAVLink 2 over loopback TCP, encoded/decoded by pymavlink, following ArduCopter's protocol behaviour (custom modes, COMMAND_ACK, mission protocol with item 0 = home, MISSION_CURRENT/ITEM_REACHED, refusal of AUTO without a mission, refusal of in-flight disarm, PreArm STATUSTEXT) | the GCS side of every exchange, three-vehicle isolation, failure handling | ArduPilot's real responses, timing, EKF/arming behaviour, flight dynamics, failsafes |
| **ArduPilot SITL** | ArduPilot's own code (`ArduCopter.elf`) | real ArduCopter protocol and mode behaviour in simulation | hardware, sensors, RF links, real flight |

Real hardware (D1 bench) is a fourth class, recorded in
`REAL_HARDWARE_VALIDATION_LOG.md`.

## 3. Results

### 3.1 Automated tests (run 2026-11-26)

| Suite | Result |
|---|---|
| Backend unit tests (`tests/unit`) | **535 passed** (487 before this work + 48 new) |
| `tests/unit/test_ardupilot_command_link.py` (adapter vs protocol simulator, plus gates and rules) | 39 passed |
| `tests/unit/test_ardupilot_fleet_sim.py` (full GCS stack vs 3 protocol-simulator vehicles) | 9 passed (repeated 6× to check for timing flakiness; one test-side race fixed) |
| Frontend unit tests / type check / production build | 37 passed / clean / built |
| `ruff` (app, tests, scripts) | clean |
| Integration tests (`tests/integration`, need PostGIS) | not run in this session |
| Hardware tests (`tests/hardware`) | not run (no flight hardware commands are allowed) |

### 3.2 SITL scenario matrix

`PASS (sim)` = passed against the protocol simulator. **No row has an SITL result.**

| # | Scenario (task §6) | Protocol simulator test | SITL |
|---|---|---|---|
| 1 | Connect all three vehicles | `test_three_vehicles_connect_with_independent_verified_identities` — PASS (sim), passive identity probe on, fail-closed | NOT RUN |
| 2 | Verify identities independently | same; plus `test_wrong_system_id_is_never_adopted` — PASS (sim) | NOT RUN |
| 3 | Telemetry and health | `test_sitl_link_identity_heartbeat_and_telemetry` — PASS (sim) | NOT RUN |
| 4 | Safety parameters | read path unit-tested in Phase 2 and on real D1 (read-only); runner scenario ready | NOT RUN |
| 5 | Flight-mode changes | `test_mode_commands_use_arducopter_custom_modes` (LOITER/RTL/LAND via DO_SET_MODE) — PASS (sim) | NOT RUN |
| 6 | Upload and verify missions | `test_mission_upload_is_read_back_and_verified`, `test_mission_readback_mismatch_is_rejected`, `test_refused_upload_is_reported`, `test_fence_upload_and_clear` — PASS (sim) | NOT RUN |
| 7 | Takeoff and search missions | `test_takeoff_is_guided_then_nav_takeoff`, `test_one_click_start_pause_resume_and_return_all` — PASS (sim) | NOT RUN |
| 8 | Waypoint and progress tracking | `test_progress_counts_gcs_waypoints_not_home_or_do_items`, `test_search_mission_start_pause_resume_complete` — PASS (sim) | NOT RUN |
| 9 | Pause and resume | same two tests — PASS (sim) | NOT RUN |
| 10 | RTL and LAND | mode tests + return-all workflow (landed and disarmed observed) — PASS (sim) | NOT RUN |
| 11 | One drone loses connection | `test_three_vehicles_stay_isolated`, `test_abort_with_one_link_lost_is_a_partial_failure` — PASS (sim) | NOT RUN |
| 12 | No state mixing after disconnect | same two tests — PASS (sim) | NOT RUN |
| 13 | Rejection and timeout | `test_rejected_arm_reports_the_prearm_reason`, `test_unanswered_command_is_retried_then_reported_unacknowledged`, `test_in_progress_waits_for_the_final_result`, `test_link_loss_during_a_command_is_link_lost_not_success`, `test_disarm_in_flight_is_refused_by_the_autopilot`, `test_auto_without_a_mission_is_refused`, `test_unacknowledged_command_ends_unknown_not_completed` — PASS (sim) | NOT RUN |
| 14 | Abort and return-all | `test_abort_with_one_link_lost_is_a_partial_failure`, `test_failed_arm_on_one_aircraft_disarms_the_others`, return-all in the one-click test — PASS (sim) | NOT RUN |
| 15 | Actual outcomes, not assumed success | every workflow assertion checks the simulated vehicle's own state; GOTO stays ACKNOWLEDGED (never COMPLETED); TAKEOFF completes only at the requested height | NOT RUN |

### 3.3 Final test counts

535 backend unit tests passed (2026-11-26, 158 s); ruff clean; frontend 37
tests passed, type check clean, production build OK. Existing tests were not
removed; one Phase 2 fixture ("fully configured aircraft") gained the two new
SmartRTL parameters so it still describes a fully configured aircraft.

## 4. Defects found by the simulator work (fixed)

| Defect | Effect on ArduPilot | Fix |
|---|---|---|
| TAKEOFF counted as completed when `in_air` became true (≈6 m of a 30 m takeoff) | The launch workflow switched scouts to AUTO while still climbing from low altitude, sending them across the ground low | TAKEOFF now completes only when the aircraft reports ≥ requested height − max(1 m, 10 %); verification window sized to the climb (`command_service.takeoff_reached`) |
| RESUME sent AUTO to every mission aircraft | ArduPilot refuses AUTO on an aircraft with no mission (D3 holding on station) → resume reported as failed | Resume targets only the aircraft that were flying a plan when paused; others are reported "left holding" |
| START/RESUME/GOTO accepted on the ground | AUTO on the ground with a plan that has no takeoff item leaves an armed aircraft sitting; DO_REPOSITION on the ground only changes mode | `AIRBORNE` precondition for GOTO, START_MISSION, RESUME_MISSION |
| GCS heartbeat started before the simulator was confirmed | A real FC routed to a loopback port (MAVProxy) would have received heartbeats | Adapter enables commands and heartbeat only after the vehicle answers `SIM_SPEEDUP` (SITL-only parameter); otherwise stays telemetry-only (`test_a_real_autopilot_on_a_loopback_route_stays_telemetry_only`) |

## 5. Reproducing SITL validation (when the operator allows it)

One-time:

1. Allow ArduPilot's Windows SITL to run (operator decision). Either
   * allow `D:\ardupilot-sitl\CopterStable\ArduCopter.elf` (already downloaded
     from `https://firmware.ardupilot.org/Tools/MissionPlanner/sitl/CopterStable/`;
     `git.txt` in that folder records the exact ArduPilot commit), or
   * install WSL 2 (`wsl --install`, admin, reboot) and build/run SITL there
     (`Tools/environment_install/install-prereqs-ubuntu.sh`, then
     `sim_vehicle.py -v ArduCopter -I0 --sysid 1` etc., exposing tcp 5760/5770/5780).
2. Put ArduPilot's `copter.parm` next to `ArduCopter.elf`
   (`https://raw.githubusercontent.com/ArduPilot/ardupilot/master/Tools/autotest/default_params/copter.parm`).

Each run (PowerShell, from `D:\GCS`):

```powershell
# 1. three simulated ArduCopters: D1 tcp 5760 (sysid 1), D2 5770 (2), D3 5780 (3)
.\deploy\sitl\start_sitl_fleet.ps1 -SitlDir D:\ardupilot-sitl\CopterStable -Wipe

# 2. drive the GCS stack through scenarios 1-15 and write evidence JSON to run\
.venv\Scripts\python.exe -m scripts.sitl_validate

# 3. stop the simulators
.\deploy\sitl\start_sitl_fleet.ps1 -Stop
```

Optional, the full console against SITL (the bench `.env` must not override
D1–D3 endpoints; a `commands: sitl` entry pointed at COM12 is refused):

```powershell
$env:FLEET_CONFIG_FILE = "config/fleet.sitl.yaml"; $env:ENVIRONMENT = "development"
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

Automated tests (no SITL needed):

```powershell
.venv\Scripts\python.exe -m pytest tests/unit -q
.venv\Scripts\python.exe -m pytest tests/unit/test_ardupilot_command_link.py tests/unit/test_ardupilot_fleet_sim.py -q
.venv\Scripts\python.exe -m ruff check app tests scripts
cd frontend; npm test; npm run build
```

`scripts/sitl_validate.py` refuses to run unless every aircraft is
`commands: sitl` and answers `SIM_SPEEDUP`; checked on 2026-11-26 against the
protocol simulators with `SIM_SPEEDUP` absent: it stopped after the identity
step having sent only `SET_MESSAGE_INTERVAL` and `REQUEST_MESSAGE`.

## 6. What SITL will still not prove

Real sensors (D1 has no GPS, compass or battery monitor fitted today), RF
telemetry links, wind, real battery behaviour, the D3 payload mechanism, and
ArduPilot's failsafes on the actual parameter sets of D1–D3. Those need the
bench and then a safety-piloted flight programme.

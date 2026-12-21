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
| Outbound telemetry requests preceded the simulator check | An unintended local forwarder could receive MAVLink traffic before the previous parameter guard | `commands: sitl` now requires a launcher manifest whose exact ArduCopter process owns each loopback listener before any socket opens. The first MAVLink transmission is `PARAM_REQUEST_READ(SIM_SPEEDUP)` after system/component/type heartbeat verification. Telemetry requests and the GCS heartbeat follow only after a positive SITL parameter response. This gate is unit-tested; actual ArduPilot SITL is still not validated. |

## 5. Reproducing SITL validation (when the operator allows it)

One-time:

1. Allow ArduPilot's Windows SITL to run (operator decision). Either
   * allow `D:\ardupilot-sitl\CopterStable\ArduCopter.elf` (already downloaded
     from `https://firmware.ardupilot.org/Tools/MissionPlanner/sitl/CopterStable/`;
     `git.txt` in that folder records the exact ArduPilot commit), or
   * install WSL 2 (`wsl --install`, admin, reboot) and build/run SITL there
     (`Tools/environment_install/install-prereqs-ubuntu.sh`, then
     `sim_vehicle.py -v ArduCopter -I0 --sysid 1` etc., exposing tcp 5760/5770/5780).
2. Provide ArduPilot's official `copter.parm`
   (`https://raw.githubusercontent.com/ArduPilot/ardupilot/master/Tools/autotest/default_params/copter.parm`)
   next to the binary or with `-CopterParamFile`.

Each run (PowerShell, from `D:\GCS`):

```powershell
# Obtain this value from verified build provenance or an administrator-approved source.
$verifiedBuildSha256 = '<approved 64-character SHA-256>'
# Starts exactly D1/1, D2/2, D3/3; prints a unique ignored run directory.
$start = .\deploy\sitl\start_sitl_fleet.ps1 -SitlDir D:\ardupilot-sitl\CopterStable `
  -TrustedExecutableSha256 $verifiedBuildSha256 `
  -CopterParamFile D:\GCS\run\sitl-assets\copter.parm
$manifest = ($start | Select-String '^SITL manifest: ').ToString().Substring(15)

# Validate using the launcher manifest and write evidence under run\.
.venv\Scripts\python.exe -m scripts.sitl_validate --manifest $manifest `
  --trusted-executable D:\ardupilot-sitl\CopterStable\ArduCopter.elf `
  --trusted-sha256 $verifiedBuildSha256

# Stop only processes recorded in that exact manifest.
$runDir = Split-Path $manifest
.\deploy\sitl\start_sitl_fleet.ps1 -Stop -RunDir $runDir `
  -SitlDir D:\ardupilot-sitl\CopterStable -TrustedExecutableSha256 $verifiedBuildSha256
```

Optional, run the full console against SITL. These process-scoped values select the SITL fleet and manifest without changing `.env`:

```powershell
$env:FLEET_CONFIG_FILE = 'config/fleet.sitl.yaml'
$env:ENVIRONMENT = 'development'
$env:CONNECTION__SITL_MANIFEST_FILE = $manifest
$env:CONNECTION__SITL_EXECUTABLE_PATH = 'D:\ardupilot-sitl\CopterStable\ArduCopter.elf'
$env:CONNECTION__SITL_EXECUTABLE_SHA256 = $verifiedBuildSha256
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

The digest must come from verified build provenance or an administrator-approved source. Do not compute a hash from an arbitrary downloaded binary and treat that as a trust root. The launcher records the computed hash and refuses a mismatch; the GCS compares it with the separately supplied trusted digest. Local manifests, PIDs, Windows process paths and socket ownership are consistency checks, not cryptographic proof against a same-account process able to tamper with live local state. The active TCP connection is checked against its expected server process after the socket opens; a point-in-time Windows query cannot remove every local race.

The runner requires exactly D1/D2/D3 and the launcher manifest. The adapter checks each process path, process start time, loopback listener ownership and established TCP socket owner before starting its MAVLink reader. Without a valid manifest it fails before opening even the passive identity-probe socket. The only outbound MAVLink frame before verification is `PARAM_REQUEST_READ(SIM_SPEEDUP)` after the expected ArduCopter heartbeat; after missing or invalid verification, the adapter closes the link and sends no more messages. Telemetry requests and the GCS heartbeat follow only a finite positive response from the expected system/component. The runner does not connect to a database; database-backed reassignment needs a dedicated test database.

MAVLink messages are accepted for state, parameter waiters, acknowledgements and mission exchanges only when both source system and component match the configured vehicle and autopilot component. The current profile intentionally accepts component 1 only; camera or companion components do not satisfy GCS command verification.

The launcher never overwrites a manifest. Use a new `-RunDir` for each run. `-Stop` requires that exact directory and checks process identity before stopping anything. `-Wipe` is opt-in and resets only simulator EEPROM state.

Automated tests (no SITL needed; protocol-simulator tests are not actual ArduPilot SITL):

```powershell
.venv\Scripts\python.exe -m pytest tests/unit -q
.venv\Scripts\python.exe -m pytest tests/unit/test_ardupilot_command_link.py tests/unit/test_ardupilot_fleet_sim.py -q
.venv\Scripts\python.exe -m ruff check app tests scripts
Invoke-Pester -Script tests/sitl/sitl_lifecycle.Tests.ps1
cd frontend; npm test; npm run build
```

## Validation status

- Phases 1 and 2 (software safety gate and launcher) are implemented, subject to offline tests and static review.
- Phase 3 was blocked by Windows Application Control when the previous ArduCopter launch was attempted.
- Actual ArduPilot SITL has not been run or validated in this workspace.
- Protocol-simulator tests use test doubles/protocol simulators; they are not ArduPilot SITL tests.
- No three-vehicle validation has been demonstrated.
- The previous SIM_SPEEDUP failure note claiming `SET_MESSAGE_INTERVAL` and `REQUEST_MESSAGE` were sent is obsolete and removed. Current code is intended to send only the SIM_SPEEDUP parameter request before the gate; this still requires safe offline tests and later separately approved SITL verification.

## SITL security remediation status (2026-12-18)

The runtime SHA-256 is an operator-supplied expected value (`--trusted-sha256`,
`-TrustedExecutableSha256`, or `CONNECTION__SITL_EXECUTABLE_SHA256`). It is not
an approved digest and it has no independent provenance in this repository.
No digest has been invented, computed for approval, or accepted as a trust
root. The current guard still hashes a path and cannot prove which image the
Windows loader mapped. The launcher re-hashes immediately before each
`Start-Process`, which narrows the replacement window but does not eliminate
it.

### Required artifact approval workflow

Before a digest can be approved, the project owner and an independent reviewer
must preserve an evidence bundle containing:

1. The exact ArduPilot release tag and commit, plus the upstream repository URL.
   Verify a tag signature only if the selected tag is actually signed and its
   signing-key fingerprint has been confirmed through an independent trusted
   channel. Never infer that a tag is signed.
2. The acquisition URL, retrieval time, TLS endpoint/certificate record,
   original filename, and a SHA-256 calculated after download. A checksum
   calculated from the same unverified download does not verify provenance.
3. Either a cryptographically verifiable publisher/build attestation for the
   exact artifact, or a controlled build record pinned to the source commit,
   submodules, toolchain/container image and build instructions. Prefer a
   second independent reproducible build and byte-for-byte comparison.
4. Two-person review of the evidence and digest, followed by recording the
   approved digest and evidence location in a reviewed project change.

ArduPilot publishes stable and latest SITL artifacts on its firmware server,
and its prebuilt-binary guide distinguishes stable releases from development
builds. The server's version metadata can identify source version, but a
version string alone is not a detached cryptographic artifact signature.
Review the [prebuilt binary guide](https://logs.ardupilot.org/dev/docs/pre-built-binaries.html),
[stable SITL artifact directory](https://firmware.ardupilot.org/Copter/stable/sitl/),
and [release procedure](https://ardupilot.org/dev/docs/release-procedures.html)
for the selected build. Verify any signature/tag with a separately trusted
key; Git provides `verify-tag`, but that command does not establish that a
particular ArduPilot tag is signed or that its key is trusted
([Git verify-tag](https://git-scm.com/docs/git-verify-tag.html)).

### Launch and Windows identity limits

The launcher now re-hashes the canonical executable path immediately before
each process creation. Store the approved binary under an administrator-
controlled directory whose ACL denies write, delete, rename and reparse-point
replacement to the account running the GCS. Do not stage the executable in the
workspace or another directory writable by that account. The current
`Start-Process` path releases the hash read handle before process creation, so
a residual hash-to-launch race remains. Eliminating that race needs a reviewed
native launcher that opens the approved file while denying write/delete
sharing, holds that handle across `CreateProcessW`, and uses a controlled
staging directory with restrictive ACLs. Windows documents that share modes
remain in force until the handle closes ([CreateFile sharing modes](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilea)).
This design still requires Windows integration validation and careful review
of process creation semantics. Even then, a path hash is not proof of the
image actually mapped by the Windows loader. Windows code-integrity policy or
a verifiable signed build attestation would be needed for stronger loaded-image
trust.

The Python guard no longer launches PowerShell or uses `SystemRoot` to select
an executable. It reads process image path and creation time through
`OpenProcess`, `QueryFullProcessImageNameW`, and `GetProcessTimes`, and owner-PID
TCP rows through `GetExtendedTcpTable` ([process image query](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-queryfullprocessimagenamew),
[process times](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getprocesstimes),
[TCP owner-PID table](https://learn.microsoft.com/en-us/windows/desktop/api/iphlpapi/nf-iphlpapi-getextendedtcptable)).
API failures fail closed. These are
point-in-time observations: they do not cryptographically bind a process
image, and process/socket tables can change between checks. Windows integration
tests on the supported Windows version are required to validate the ctypes
structures, address/port byte order, access rights and race behavior. The
offline tests only mock these API results.

### Shutdown and fleet invariant changes

The launcher now waits on the process object and checks `HasExited` before it
reports a verified process stopped. Partial-start cleanup uses the same
confirmation and reports cleanup failures with the startup error. The offline
Pester tests exercise the lifecycle helper with callbacks; they do not execute
the launcher or `Start-Process`.

`DroneConnection` no longer accepts a caller-supplied `fleet_validated` flag.
SITL construction and start require the complete exact D1/D2/D3 `FleetConfig`,
which is revalidated and compared against the connection's own vehicle
configuration. Physical fleet isolation and `receive_only` defaults are
unchanged.

### Validation evidence boundary

The Python guard and gate tests are offline tests with mocked Windows API
results. Pester lifecycle tests use mocked process callbacks. MAVLink protocol
simulator tests exercise a test protocol peer and are not Windows API tests or
ArduPilot SITL tests. No actual ArduPilot SITL or Windows process/socket API
integration validation is claimed here. The system remains **NOT READY for
SITL execution** until artifact provenance and digest approval are established,
Windows integration tests pass, and a separate execution authorization is
provided.

The Windows integration suite should run only on a dedicated Windows CI host
and use a benign test executable that opens a loopback TCP listener. It should
compare the PID, process creation time and image path returned by the native
APIs with the actual test child; verify listener and established-connection
owner PIDs and address/port tuples; close the child between process and socket
queries; inject API access failures; and exercise concurrent replace/rename
attempts against a staged artifact held with write/delete sharing denied. These
tests must be labelled Windows integration tests, not mocks. They do not
substitute for a later, separately approved run against actual ArduPilot SITL.

## 6. What SITL will still not prove

Real sensors (D1 has no GPS, compass or battery monitor fitted today), RF
telemetry links, wind, real battery behaviour, the D3 payload mechanism, and
ArduPilot's failsafes on the actual parameter sets of D1–D3. Those need the
bench and then a safety-piloted flight programme.

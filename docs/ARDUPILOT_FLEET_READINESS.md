# ArduPilot fleet readiness — D1, D2, D3

Date: 2026-11-26 · All three aircraft: ArduCopter · GCS identity 245/190 (unchanged)

**Verdict: not flight-ready.** The GCS now has a complete ArduPilot command
path, but it is validated only against a MAVLink protocol simulator. It has
not run against ArduPilot SITL (blocked on this PC, see
`ARDUPILOT_SITL_VALIDATION.md` §1) and is **switched off for every real
aircraft**: D1 remains telemetry-only on COM12. No real aircraft has received
a command, heartbeat, mission or parameter write.

## 1. Evidence table

Unit = automated tests with mocks or pure functions. Sim = the protocol
simulator (real MAVLink over loopback TCP, not ArduPilot). SITL = ArduPilot's
own code. Real = physical aircraft.

| Capability | Implementation | Unit tests | SITL | Real hardware |
|---|---|---|---|---|
| Telemetry | pymavlink adapter (serial, tcpout, udpin); per-vehicle system-id filter | PASS (unit + sim, 3 vehicles) | NOT RUN | **D1 PASS** (bench, USB, props off) |
| Heartbeat | GCS heartbeat 1 Hz, 245/190, `MAV_TYPE_GCS` — only on a confirmed-SITL link | PASS (sim): sent on SITL; never on telemetry-only or unproven links | NOT RUN | **Not enabled** (decision: HOLD; `SYSID_MYGCS` on D1 = 255) |
| Flight modes | ArduCopter custom modes via `MAV_CMD_DO_SET_MODE`; meanings for verification | PASS (unit + sim) | NOT RUN | Mode *names* read on D1 (STABILIZE); no mode change sent |
| Mission upload | MAVLink mission protocol, item 0 = home, DO_CHANGE_SPEED, read-back compare; fence via mission type FENCE | PASS (sim): accept, mismatch, refusal, fence | NOT RUN | NOT TESTED |
| Takeoff | GUIDED → `NAV_TAKEOFF`; complete only at requested height | PASS (unit + sim) | NOT RUN | NOT TESTED |
| Search execution | AUTO; progress in GCS waypoints from MISSION_CURRENT / MISSION_ITEM_REACHED / mission_state | PASS (unit + sim) | NOT RUN | NOT TESTED |
| Pause/resume | LOITER / AUTO (resumes current item); resume only aircraft that were flying a plan | PASS (sim) | NOT RUN | NOT TESTED |
| RTL/LAND | RTL / LAND modes; verified by mode meaning, then landed + disarmed | PASS (sim) | NOT RUN | NOT TESTED |
| Multi-drone coordination | one adapter per aircraft; one-click start, return-all, abort, partial failure | PASS (sim, 3 vehicles incl. one link lost) | NOT RUN | Only D1 exists on the bench |
| Safety preflight | read-only parameter rules (+ SmartRTL), COMMAND_LINK gate, per-aircraft blockers | PASS (unit) | NOT RUN | **D1 read** (70 params; 10 blockers) |

## 2. What is and is not switched on

| | Real aircraft (D1 today; D2/D3 later) | ArduPilot SITL (`config/fleet.sitl.yaml`) |
|---|---|---|
| Config | `commands: disabled` (default) | `commands: sitl` |
| Allowed endpoints | serial / radio | loopback `tcpout://127.0.0.1:…` / `udpin://127.0.0.1:…` only; anything else is refused at config load |
| Extra proof required | — | vehicle must answer `SIM_SPEEDUP` (SITL-only parameter) or the link stays telemetry-only |
| Environment | any | refused with `ENVIRONMENT=field/production` |
| Heartbeat | none | 1 Hz |
| Commands | none (LINK_SUPPORT + AUTOPILOT_SUPPORT gates) | all except RELEASE_PAYLOAD |
| Console | "Command link: TELEMETRY ONLY" | "Command link: SITL SIMULATOR" |

There is no configuration value that enables commands on a real aircraft.
Doing so needs new code plus a separately approved plan (see the migration plan, phase H).

## 3. Launch blockers per aircraft

### D1 (ArduCopter 4.6.3, COM12, bench)

Read from the aircraft (read-only) on 2026-11-25; nothing changed since:

| Blocker | Source | Owner |
|---|---|---|
| Link is telemetry-only (`COMMAND_LINK` FAIL) | GCS gate, by design | Software: needs SITL evidence, then approved bench activation |
| `SYSID_MYGCS` 255 ≠ 245; `FS_GCS_ENABLE` cannot see RescueSwarm | parameters | Operator decision (HOLD) |
| No battery monitor (`BATT_MONITOR` 0); `BATT_LOW_VOLT` set but unmeasured; `BATT_CRT_VOLT` 0; `BATT_FS_*_ACT` 0 | parameters | Team: power module + values |
| No compass (`COMPASS_DEV_ID` 0 with `COMPASS_USE` 1) | parameters + PreArm | Team: hardware |
| No GPS detected | telemetry | Team: hardware |
| No RC receiver ("PreArm: RC not found") | PreArm | Team: hardware |
| Fence off (`FENCE_ENABLE` 0); `FENCE_ALT_MAX` 10 m | parameters | Team: confirm values first |
| `RTL_ALT` 0 (no return-altitude separation) | parameters | Team: confirm values first |
| SmartRTL rows (`SRTL_POINTS`, `SRTL_ACCURACY`) | new rules; not yet read from D1 | Read on next connect (read-only) |

### D2, D3

Not configured (`DRONE_D2_ENABLED=false`, `DRONE_D3_ENABLED=false` in the
bench `.env`). **Nothing has been read from them.** Their blockers are unknown
and will not be assumed equal to D1's: the same read-only inspection runs per
aircraft when each is connected. D3 additionally: payload release not
implemented; delivery energy model uncalibrated.

## 4. Known safety limitations (software)

1. **Not SITL-validated.** ArduPilot's real answers (e.g. whether
   `DO_SET_MISSION_CURRENT`, `DO_REPOSITION` and fence upload behave as
   implemented on 4.6.x) are expected from ArduPilot documentation and source,
   not observed.
2. **Arm-then-takeoff timing.** ArduCopter disarms an armed vehicle that does
   not take off within `DISARM_DELAY` (default 10 s). The launch arms all
   aircraft, then takes them off; slow arm verification on one aircraft could
   let another auto-disarm and its takeoff would then be refused (reported,
   mission held in TAKEOFF). Needs SITL timing evidence.
3. **Acceptance radius / yaw per waypoint** are sent (param2/param4) but
   ArduCopter may use `WPNAV_RADIUS` and `WP_YAW_BEHAVIOR` instead —
   unverified.
4. **Fence upload ≠ enforcement.** ArduPilot enforces the uploaded polygon only
   with `FENCE_ENABLE=1` and `FENCE_TYPE` bit 4; the GCS reports these
   read-only and never sets them.
5. **Progress after a GCS restart** is not tracked until the plan is
   re-uploaded (the waypoint map is built from the read-back of the GCS's own
   upload).
6. **Mission/telemetry stream rates** are fixed in the adapter, not taken from
   `TelemetryRatesConfig` (audit S13, open).
7. Command record state `SENT_TO_MAVSDK` is a historical name meaning "handed
   to the link adapter" (stored enum; not renamed to avoid a data migration).

## 5. Separate autonomy gaps (not delivered by this work)

| Gap | Depends on | Order |
|---|---|---|
| ArduPilot SITL run of this command path | operator allows SITL (WSL or the Windows binary) | 1 |
| Approved activation of heartbeat + recovery commands on the D1 bench (props off) | 1, `SYSID_MYGCS` decision, D1 hardware fixes | 2 |
| Automatic sector reassignment after a scout failure | 1 (command path), DB-backed search manager | 3 |
| Battery-based autonomy (GCS-side return decisions) | battery monitors fitted and calibrated; ArduPilot battery failsafes configured | 4 |
| Onboard survivor detection / companion-computer software | camera + companion hardware; detector model | 3 (parallel) |
| D3 payload release and physical delivery | mechanism + release sensor; `DO_GRIPPER`/`DO_SET_SERVO` binding | 5 |
| Full search → detect → confirm → deliver validation | all of the above, in SITL first, then flight trials | 6 |

None of these is claimed complete.

## 6. Test results backing this document (2026-11-26)

| Check | Result |
|---|---|
| Backend unit tests | 535 passed |
| ArduPilot command link (protocol simulator, gates, rules) | 39 passed |
| ArduPilot three-vehicle fleet (protocol simulator) | 9 passed |
| Frontend tests / type check / build | 37 passed / clean / built |
| Lint (ruff) | clean |
| SITL | not run (blocked) |
| Real hardware | unchanged since the Phase 2 read-only session; nothing sent |

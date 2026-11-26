# End-to-end autonomy validation

Date: 2026-11-26. Real aircraft untouched: D1 remains telemetry-only on COM12;
no command, heartbeat, mission or parameter was sent to any real drone; no
existing database was modified (migration 0002 **not** applied anywhere).

## 1. Evidence table

Status words: **PASS** = automated test passed with the evidence class named;
**—** = not done; **N/A** = not applicable.

| Capability | Code implemented | Unit tests | Recorded video tests | Camera hardware | SITL | Real flight |
|---|---|---|---|---|---|---|
| Camera input | yes (OpenCV device/RTSP/file, image folder, synthetic) | PASS (dropout/reopen with a fake driver; image folder) | — | — (no camera) | N/A | — |
| AI detection | yes (YOLOX ONNX, tiling, NMS) | PASS + real-model inference on 1 COCO photo | — (no aerial footage) | — | N/A | — |
| Tracking | yes (IoU + velocity, min hits, re-send interval) | PASS (scripted) | — | — | N/A | — |
| Geolocation | yes (companion pinhole + GCS pose-at-capture) | PASS (geometry, refusal cases, companion/GCS agreement) | — | — (no calibration) | — | — |
| GCS detection ingestion | yes (schema v1, auth, evidence endpoint) | PASS (HTTP contract, companion uplink → GCS) | — | — | — | — |
| Survivor confirmation | yes (independent sightings + location quality; single-shot off) | PASS (policy); DB path in tests/integration — **not run** (no PostGIS test DB) | — | — | — | — |
| Scout failure detection | yes (state machine, debounce, recovery) | PASS (pure + protocol simulator) | N/A | N/A | — | — |
| Unfinished-sector calculation | yes | PASS | N/A | N/A | — | — |
| Reassignment feasibility | yes (10 checks) | PASS | N/A | N/A | — | — |
| Reassignment execution | yes (command service, read-back upload, handover on telemetry) | PASS (protocol simulator, autonomous_sitl + operator approval) | N/A | N/A | — | — |
| Three-drone integration | yes | PASS (protocol simulator: D1/D2 search, D3 standby, isolation) | — | — | — | — |

"Protocol simulator" = `tests/mavlink_sim.py`: real MAVLink over loopback TCP
following ArduCopter's protocol behaviour — **not ArduPilot SITL**.

## 2. Full simulated workflow (Part 6) — `tests/unit/test_end_to_end_autonomy_sim.py`

| Step | Result |
|---|---|
| 1. D1 and D2 search separate sectors | PASS (protocol simulator, AUTO) — **not SITL** |
| 2. Simulated camera detections | PASS — *scripted* boxes through the real companion pipeline |
| 3. Detections reach the GCS | PASS — companion uplink over HTTP to the real router |
| 4. Duplicates merged | PASS |
| 5. Survivor confirmed by policy | PASS — 2 independent sightings (revisit) + VALID location; a single sighting is not enough |
| 6–8. D1 lost, detected, unfinished work identified | PASS — DEGRADED → SUSPECTED_FAILURE → UNAVAILABLE; resume from last confirmed waypoint − 1 |
| 9–11. D2 evaluated, proposed, executed (autonomous_sitl) | PASS — all checks PASS; upload read back; AUTO verified |
| 12. D2 executes the remaining plan | PASS — handover only on telemetry |
| 13. D3 remains for delivery | PASS — no search plan; auto-dispatch off |
| 14. Audit trail | PASS — availability + reassignment events, proposal audit list |

Separate reassignment scenarios (`tests/unit/test_sector_reassignment.py`, 27
passed): D1/D2 disconnect, temporary packet loss (no trigger), persistent loss,
unexpected landing (only after airborne), battery warning (critical, and NO DATA
never triggers), recovery (RECOVERED, not restored), replacement unavailable /
both scouts lost (BLOCKED, work preserved), insufficient energy (FAIL),
uncalibrated energy (WARN → operator), overlapping areas (WARN), partially
completed sectors, upload refused (FAILED, ownership unchanged), GCS restart
mid-execution (INTERRUPTED), operator-approval mode, real aircraft on a
telemetry-only link (COMMAND_LINK FAIL).

## 3. Test results (this session)

| Check | Result |
|---|---|
| Backend unit tests (`tests/unit`) | **621 passed** (4 min 22 s) after the second-pass review; 535 before this work |
| Companion tests (`companion/tests`, own venv) | **27 passed** |
| Frontend unit tests / type check / production build | 37 passed / clean / built |
| Lint (ruff: app, tests, scripts, alembic, companion) | clean |
| Migration 0002 | renders upgrade and downgrade SQL offline; **not applied** to any database |
| Integration tests (`tests/integration`, PostGIS) | **not run**: creating an isolated test DB worked, but enabling PostGIS needs a database superuser (the throwaway DB was removed) |
| ArduPilot SITL | **not run** (execution of the SITL binary blocked on this PC) |
| Hardware | none |

Measured performance (laptop CPU, not edge): YOLOX-nano 16 ms/frame, YOLOX-s
154 ms/frame, nano tiled 51 ms/frame; reassignment decision compute ≈ 1.7 ms
for 400-waypoint sectors (decision latency is dominated by the 1 s monitor
interval plus the configured confirmation times).

## 4. Reproduce

```powershell
cd D:\GCS
.venv\Scripts\python.exe -m pytest tests/unit -q
.venv\Scripts\python.exe -m pytest tests/unit/test_end_to_end_autonomy_sim.py tests/unit/test_sector_reassignment.py tests/unit/test_companion_to_gcs.py -q
.venv\Scripts\python.exe -m ruff check app tests scripts alembic
cd companion
py -3.11 -m venv .venv; .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
sh scripts/fetch_models.sh        # or download the three files listed in it
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe -m rescueswarm_companion bench --model models/yolox_nano.onnx --size 416 --images testdata
cd ..\frontend; npm test; npm run build
```

Integration tests need a PostGIS database created by a superuser:
`CREATE DATABASE rescueswarm_it; \c rescueswarm_it; CREATE EXTENSION postgis;`
then `TEST_DATABASE_URL=postgresql+asyncpg://…/rescueswarm_it pytest tests/integration`.

## 4a. Software review, 2026-11-26 (second pass)

Edge cases found and fixed, each with a test:

| Edge case | Fix |
|---|---|
| Lost scout may still be flying its plan; replacement would share its airspace at the same altitude | `FAILED_SCOUT_CLEAR` check; WARN (operator) unless evidence it left |
| Decisions about a lost scout used cleared (NO DATA) telemetry | last in-contact evidence + cached safety config |
| Old MISSION_CURRENT of equal length could confirm a handover | only progress reported after the start counts |
| Reassignment during PAUSED/RTL/ABORT would restart a scout | `MISSION_PHASE` check (SEARCHING only) |
| Lost scout reappears on its old plan over reassigned work | one-time CONFLICT alert + audit entry |
| Companion with a wrong clock: all detections refused | GCS corrects by the `sent_at` offset (> 5 s), keeps raw times |
| Disk full / evidence write error stopped the pipeline | detection still queued without evidence; queue failure counted, pipeline continues |
| Camera driver buffering made frames older than their pose | OpenCV buffer size 1 |
| Stale availability shown as healthy if the monitor stopped | `evaluated_at`; UI shows NOT EVALUATED after 5 s |

## 5. Remaining safety blockers

1. ArduPilot SITL run of the command path and of autonomous reassignment.
2. No companion computer, camera, calibration or aerial validation data.
3. D1 hardware (battery monitor, GPS, compass, RC) and team safety values.
4. Real-aircraft command activation is deliberately absent (separate approval).
5. Migration 0002 to be applied to the bench database only with approval.
6. Integration tests on PostGIS (superuser needed for the extension).

## 6. Next recommended phase

1. Allow SITL (Windows binary or WSL) → run `scripts/sitl_validate.py`, then
   repeat the reassignment workflow against three SITL vehicles.
2. Hardware team: choose and fit the companion + camera on one scout (bench,
   props off), calibrate, record aerial footage over volunteers on the ground.
3. Evaluate and fine-tune the detector on that footage + licensed SAR datasets.
4. Approve migration 0002 and the PostGIS test database; run integration tests.

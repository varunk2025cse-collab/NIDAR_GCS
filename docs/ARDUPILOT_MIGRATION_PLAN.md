# ArduPilot migration plan

Phased, smallest-risk first. Each phase lists what changes, what must not
change, and how we know it passed. Hardware steps are propeller-removed. No
firmware flashing; no flight-controller parameter is changed without the
operator's explicit approval of that specific change. References (S#, A#)
point to `ARDUPILOT_MIGRATION_AUDIT.md`.

## Phase 0 — Protect what works (done, keep enforcing)

D1 on COM12, pymavlink, telemetry-only, identity verified. Every later phase
re-runs the D1 telemetry check and the before/after parameter comparison.

## Phase 1 — Truthful ArduPilot vocabulary (software only, no aircraft behaviour change)

| Change | Ref | Risk |
|---|---|---|
| Show ArduPilot mode names (STABILIZE, LOITER, AUTO, GUIDED, RTL, SMART_RTL, LAND, BRAKE, POSHOLD…) in the console; keep an internal *meaning* (holding / plan / returning / landing / manual) for verification | S1 | Low: telemetry-only; unit tests for every mode |
| Failsafe-mode detection includes SMART_RTL, AUTO_RTL, BRAKE (meaning: returning/stopping) | S1 | Low |
| `SENT_TO_PX4` → `SENT_TO_AUTOPILOT` (old value still read; small data migration) | A1 | Low |
| Health component `px4` → `autopilot` (API returns both during transition) | A2 | Low |
| Config defaults `autopilot: ARDUPILOT`, `link: pymavlink`; PX4 accepted only so a PX4 board is *rejected* on the wire | A3 | Low |
| API description, comments, docs: PX4 → ArduPilot/autopilot; retire PX4 procedures (`PX4_BENCH_VALIDATION.md` → ArduPilot bench guide) | A5, §5 | None |
| pymavlink adapter uses `TelemetryRatesConfig` | S13 | Low |
| Surface "PreArm: …" STATUSTEXT as a list in Fleet → Health | S12 | Low |

Pass: all tests green; D1 still CONNECTED/VERIFIED with parameters unchanged;
console shows "STABILIZE" for D1.

## Phase 2 — Read-only ArduPilot safety configuration (preflight)

Read (never write) per aircraft at connect and before launch, using
`PARAM_REQUEST_READ` (added to the allow-list):

| Group | Parameters | Preflight rule |
|---|---|---|
| Identity | `SYSID_THISMAV`, `SYSID_MYGCS` | THISMAV must equal fleet.yaml; MYGCS must match RescueSwarm's GCS id (decision G1) |
| Battery | `BATT_MONITOR`, `BATT_CAPACITY`, `BATT_LOW_VOLT`, `BATT_CRT_VOLT`, `BATT_FS_LOW_ACT`, `BATT_FS_CRT_ACT` | Monitor configured and failsafe actions non-zero |
| Link loss | `FS_GCS_ENABLE`, `FS_GCS_TIMEOUT`, `FS_THR_ENABLE` | Enabled |
| Fence | `FENCE_ENABLE`, `FENCE_TYPE`, `FENCE_ACTION`, `FENCE_ALT_MAX` | Enabled, polygon bit set, action RTL/LAND |
| Return | `RTL_ALT`, `RTL_ALT_FINAL` | Non-zero and above obstacles/separation altitude |
| EKF | `FS_EKF_ACTION` | Non-zero |
| Arming | `ARMING_CHECK` | All checks on |

Shown in Fleet → Health & failsafe; failing items block launch. D1 today
would fail Battery, Return and Fence — correctly.

Decision **G1** (operator): RescueSwarm's GCS system id. Recommended: set
`CONNECTION__GCS_SYSTEM_ID=255` on the GCS side (matches ArduPilot's default
`SYSID_MYGCS`) rather than changing each aircraft.

Pass: values match an independent read; parameters unchanged afterwards.

## Phase 3 — ArduPilot recovery commands on the bench (props off)

One command at a time, each with an ArduPilot implementation in the pymavlink
adapter, an allow-list entry, a verification rule and a bench test:

1. **GCS heartbeat** (needed for FS_GCS; decision G1) — verify ArduPilot sees the GCS.
2. **Mode change to LOITER / RTL / LAND** via `MAV_CMD_DO_SET_MODE` — verify by
   heartbeat custom_mode. On the bench (disarmed, no GPS) ArduPilot may refuse
   RTL/LOITER; the expected result is an honest REJECTED/ACK + no mode change.
3. **DISARM** — verify `armed=false`.

Only then does `LINK_SUPPORT` allow these on D1. ARM stays blocked.

Pass: each command shows REJECTED or COMPLETED truthfully; never COMPLETED
without the observed mode/armed change.

## Phase 4 — D1 vehicle readiness (hardware work by the team)

Not software: GPS module, battery monitor (`BATT_MONITOR` + calibration),
compass calibration, RC receiver, then Phase 2 parameters set by the team
(each change approved and logged). Pass: Phase 2 preflight all green, no
"PreArm:" messages.

## Phase 5 — D2 and D3 onboarding (when their hardware is available)

Per aircraft: `SYSID_THISMAV`, close QGC, COM port, `.env` mapping, enable,
identity + telemetry + parameter comparison, unplug/replug, isolation test
(D1 and D2 both connected; each command record and telemetry stays per aircraft).

## Phase 6 — ArduPilot missions and flight commands (props off, then with a safety pilot)

| Item | Ref |
|---|---|
| Mission upload via MAVLink mission protocol with item 0 = home; read-back verification | S4, S5 |
| Progress from `MISSION_CURRENT` adjusted for ArduPilot numbering; verified on the bench before trusting completion | S4 |
| Append `NAV_RETURN_TO_LAUNCH` (or agreed end behaviour) | S6 |
| Takeoff: GUIDED + ARM + `NAV_TAKEOFF`; ARM enabled last | S7 |
| Fence upload (fence mission type) + Phase 2 checks | S8 |
| Pause/resume via `DO_PAUSE_CONTINUE` or LOITER/BRAKE (decide; verify) | S3 |
| Delivery fly-to in GUIDED | S2 |
| Takeoff separation: per-aircraft altitude and/or staggered launch (readiness audit R3) | — |

Each enabled only after props-off verification; flight testing only after an
independent review, with a safety pilot.

## Phase 7 — Payload (D3)

Depends on the mechanism: gripper (`MAV_CMD_DO_GRIPPER`, `GRIP_*`) or servo
(`MAV_CMD_DO_SET_SERVO`); release confirmation sensor. Not hardware-ready
until the mechanism and sensor exist.

## Phase 8 — Retire PX4/MAVSDK code

After phases 1–6 pass: remove or archive the MAVSDK adapter, mavsdk
dependencies, `mavsdk_server_port` settings, PX4 hardware tests and PX4
documents. Not before — they are reference material until the ArduPilot
path covers the same ground.

## Compatibility risks to watch

- Renaming stored enum values (A1) needs a data migration on the bench DB.
- Changing mode labels touches tests and the frontend together (S1).
- Any new outgoing message must be added to the adapter allow-list with a test.
- `SYSID_MYGCS` / GCS id must be settled before GCS heartbeats are sent (S10).
- Mission numbering (S4) must be verified on hardware before sector completion is trusted.

## Status — 2026-11-26

| Phase | Status |
|---|---|
| 0 Protect what works | Holding: D1 telemetry-only, identity verified, no parameter change |
| 1 Vocabulary | **Done** |
| 2 Read-only safety configuration | **Done** for D1; SmartRTL rules added; D2/D3 not connected |
| Decision G1 (GCS id) | Superseded: keep **245**; `SYSID_MYGCS=245` on aircraft is **HOLD** (`GCS_SYSTEM_ID_DECISION.md`) |
| 3 Recovery commands on the bench | Software **implemented and protocol-sim tested**; **not activated** on D1 (WAIT) |
| 4 D1 hardware readiness | Team (battery monitor, GPS, compass, RC receiver) |
| 5 D2/D3 onboarding | Waiting for hardware |
| 6 Missions and flight commands | Software **implemented and protocol-sim tested**: mission/fence upload with read-back, takeoff, AUTO + progress, pause/resume, GOTO, abort/return-all. **SITL not run** (blocked) |
| 7 Payload | Not started (mechanism undefined) |
| 8 Retire PX4/MAVSDK | Not started (MAVSDK adapter kept as reference) |

### New phase S — ArduPilot SITL validation (next)

Run `deploy/sitl/start_sitl_fleet.ps1` + `python -m scripts.sitl_validate`
(three SITL vehicles, system ids 1–3). Pass: every scenario in
`ARDUPILOT_SITL_VALIDATION.md` §3.2 PASS on SITL, evidence JSON stored, any
ArduPilot behaviour that differs from the implementation fixed and re-run.
Blocked until the operator allows SITL (Windows binary or WSL).

### New phase H — hardware command activation (separately approved, later)

Not implemented on purpose: there is no configuration that enables commands
for a real aircraft. Prerequisites: phase S passed; D1 hardware fixes; team
values for `RTL_ALT`, `FENCE_*`, battery failsafes; approved `SYSID_MYGCS`.
Then, props off, one item at a time: heartbeat → DISARM → LOITER/RTL/LAND
(expected honest refusals without GPS) → mission upload/read-back → ARM →
takeoff only with a safety pilot in a flight programme.

# Real PX4 hardware integration — report

> **Superseded — PX4 era.** RescueSwarm's fleet is ArduPilot-only (decision
> 2026-11-25). This document is kept as a historical record. Current guidance:
> [ARDUPILOT_FLEET_ARCHITECTURE.md](ARDUPILOT_FLEET_ARCHITECTURE.md),
> [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md),
> [REAL_HARDWARE_VALIDATION_LOG.md](REAL_HARDWARE_VALIDATION_LOG.md).


Date: 2026-11-25 · Branch `main`, uncommitted (nothing committed or pushed).

**Was real PX4 hardware connected? No.** This computer reports no serial
ports. Every result below is a software test with mocks or fake adapters.
Nothing in this report is PX4 hardware validation.

## 1. What already existed

| Part | Where | State before this work |
|---|---|---|
| Per-aircraft MAVSDK connection, one `mavsdk_server` per aircraft | `app/drone/mavsdk_adapter.py`, `app/drone/manager.py` | Implemented; `serial://COM3:57600` is a valid MAVSDK endpoint |
| Passive identity probe (pymavlink, listens only) | `app/drone/identity.py` | Implemented; serial translated to `COM3,57600` |
| Fail-closed identity, system-id and hardware-UID gates | `app/drone/connection.py` | Implemented |
| Connection states, freshness, NO_DATA instead of frozen values, reconnect with backoff | `app/drone/connection.py`, `app/drone/state.py`, `app/core/freshness.py` | Implemented and unit-tested |
| `DRONE_<ID>_CONNECTION` / `_HARDWARE_UID` overrides | `app/core/config.py` | **Only read from real environment variables, not from `.env`** |
| Fleet workspace with diagnosis | `frontend/src/workspaces/Fleet.tsx` | Implemented; no port-level causes |
| Gated hardware tests | `tests/hardware/test_px4_stages.py` | Present, unchanged, not run |

Defects found that blocked USB use:

1. **pyserial was not installed**, so pymavlink could not open a COM port and
   the identity probe would have failed on every `serial://` endpoint.
2. `DRONE_D1_CONNECTION` written in `.env` was **silently ignored**.
3. An override could put **two aircraft on one COM port** (`COM3` and `com3`)
   with no error.
4. A busy or missing port surfaced as a raw exception under a generic ERROR,
   with no hint that QGroundControl was holding it.
5. Aircraft with `enabled: false` disappeared from the console instead of
   showing NOT CONFIGURED.
6. There was no startup script, no environment check, no port listing and no
   read-only diagnostic.

## 2. What was implemented

| Item | Status |
|---|---|
| pyserial (+ python-dotenv) declared; pyserial installed into `.venv` | IMPLEMENTED AND TESTED |
| `.env` per-aircraft overrides, `DRONE_<ID>_ENABLED`, uniqueness re-checked after overrides (one aircraft per port) | IMPLEMENTED AND TESTED |
| Serial port discovery (`app/drone/serial_ports.py`): list, label (PX4 FMU / radio), never select; open-check; busy / not found explanations | IMPLEMENTED AND TESTED (mocked pyserial) |
| Link causes carried to the operator: PORT_NOT_FOUND, PORT_BUSY, PORT_OPEN_FAILED, NO_HEARTBEAT, IDENTITY_REJECTED, CONNECT_FAILED | IMPLEMENTED AND TESTED (fake adapters); HARDWARE NOT TESTED |
| Fleet card fields: port, configured vs observed system id, hardware UID, last contact, last error, reconnect attempts; NOT CONFIGURED list | IMPLEMENTED AND TESTED |
| Fleet UI: port and cause on roster cards, specific fixes per cause, NOT CONFIGURED cards, configured/observed system id | IMPLEMENTED AND TESTED (type check, build, unit, screenshots) |
| `scripts/bench_env.py` `init` / `check` / `ports` | IMPLEMENTED AND TESTED |
| `scripts/hw_diagnose.py` passive diagnostics, `--watch` link monitor | IMPLEMENTED; verdict logic TESTED; serial listening HARDWARE NOT TESTED |
| `START_RESCUESWARM.ps1` / `.bat`, `STOP_RESCUESWARM.ps1` | IMPLEMENTED AND TESTED (development mode end to end) |
| Bench mode refuses placeholder secrets (from the readiness audit) | IMPLEMENTED AND TESTED |
| Real serial connection, heartbeat, identity, telemetry, link loss/recovery on a physical PX4 | BLOCKED BY MISSING HARDWARE |

Unchanged on purpose: the MAVSDK command path (no second MAVLink path), the
identity rules, PX4 failsafes, and the hardware-test permission gates.

## 3. Files

New: `app/drone/serial_ports.py`, `scripts/bench_env.py`,
`scripts/hw_diagnose.py`, `START_RESCUESWARM.ps1`, `START_RESCUESWARM.bat`,
`STOP_RESCUESWARM.ps1`, `frontend/src/lib/link.ts`,
`frontend/tests/link.test.ts`, `tests/unit/test_hardware_setup.py`,
`docs/REAL_DRONE_USB_SETUP.md`, `docs/WINDOWS_ONE_CLICK_STARTUP.md`, this file.

Modified: `app/core/config.py`, `app/drone/identity.py`,
`app/drone/connection.py`, `app/drone/state.py`, `app/schemas/drone.py`,
`app/services/fleet_manager.py`, `frontend/src/api/types.ts`,
`frontend/src/workspaces/Fleet.tsx`, `frontend/src/styles/cockpit.css`,
`.env.example`, `.gitignore` (`run/`), `requirements.txt`, `pyproject.toml`,
`docs/PX4_BENCH_VALIDATION.md`.

## 4. One-click startup

First time: [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md) steps 1–4. Then
double-click `START_RESCUESWARM.bat`; stop with `STOP_RESCUESWARM.ps1`.
Details: [WINDOWS_ONE_CLICK_STARTUP.md](WINDOWS_ONE_CLICK_STARTUP.md).

## 5. Required hardware

PX4 flight controller for D1 with `MAV_SYS_ID=1`, propellers removed; USB data
cable; power; RC transmitter with kill switch; the Windows ground station.
Later: D2/D3 with their own ports (`MAV_SYS_ID` 2 and 3).

## 6. Required configuration (all verified against `app/core/config.py`)

`ENVIRONMENT=bench`, `SECRET_KEY` (≥ 32 chars), `DATABASE_URL` (separate
bench DB with PostGIS), `ENABLE_DRONE_CONNECTIONS=true`,
`CONNECTION__REQUIRE_IDENTITY_PROBE=true`, `CONNECTION__FAIL_CLOSED_ON_IDENTITY=true`,
`DRONE_D1_CONNECTION=serial://COM<n>:57600`, `DRONE_D2_ENABLED=false`,
`DRONE_D3_ENABLED=false`, `COMPANION_API_KEYS`, optionally
`DRONE_D1_HARDWARE_UID` after first contact. `scripts.bench_env init` writes
all of them with generated secrets.

## 7. Tests and exact results

| Suite | Result |
|---|---|
| Backend unit (`tests/unit`) | **418 passed, 0 failed** (34 new in `test_hardware_setup.py`) |
| ruff (`app`, new scripts, `tests/unit`) | clean |
| Frontend unit | **36 passed** (2 new) |
| TypeScript / production build / React copies | pass / pass / 1 |
| Frontend lint | not configured in this repository |
| Launcher, development mode: start → health → console → duplicate-start refused → stop → port released → repeat stop harmless | passed |
| Launcher parse (PowerShell parser) | 0 errors, both scripts |
| `bench_env check` / `ports` / `hw_diagnose` with no `.env` and no ports | fail clearly / report no ports / skip cleanly |
| Fleet screen at 1366, 1600, 1024 px | no layout or script errors |
| Integration tests (PostGIS) | not run: no approved bench database |
| Hardware tests (`tests/hardware`) | not run: no aircraft, and gated by design |

What the new tests cover: port parsing; busy / not-found classification
(mocked pyserial); identity probe raising PORT_BUSY; `.env` overrides and the
environment taking precedence; one-port-per-aircraft refusal; invalid enable
flag; each link cause leaving the aircraft not connected and its telemetry
empty; verified link showing the observed system id; not-configured listing;
bench check refusing development mode, a development database, placeholder
secrets and a disabled identity probe; `init` never printing or overwriting
secrets; port report; diagnostic verdicts; launchers contain no command calls.

## 8. Remaining hardware dependencies

- The first real connection on `serial://COM<n>`: probe and MAVSDK opening the
  port one after the other on Windows, PX4 USB stream rates, hardware UID
  reporting — all to be confirmed with the flight controller.
- `hw_diagnose` against a real port; link-loss timing by unplugging.
- PX4_BENCH_VALIDATION.md steps 1–10.
- A bench PostgreSQL database created by an administrator (PostGIS needs superuser).

## 9. Remaining safety blockers (from the readiness audit, unchanged)

Before any flight: payload release not implemented; PX4 failsafe parameters
not read or verified by the GCS; no altitude/time deconfliction for
simultaneous takeoff; post-mission behaviour unset. Before bench: demo
accounts must not be on the bench database (the check enforces this).

## 10. About autonomy

RescueSwarm's autonomy is built and runs on top of this link: one-click start
(preflight → geofence → search-plan upload → arm → takeoff → search start,
each step verified on telemetry), continuous search-progress monitoring,
survivor detection ingestion and validation, and delivery dispatch (automatic
dispatch exists behind `AUTO_DISPATCH_DELIVERIES`, off by default). None of it
can be trusted on an aircraft until this telemetry path is proven on real
hardware, so this work deliberately stops at **observing** the aircraft. The
path to flying autonomy is: bench validation of this link → the four flight
blockers above → props-off one-click start on the bench → tethered/low-altitude
flight tests with a safety pilot.

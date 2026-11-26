# PX4 bench validation (Phase 2)

> **Superseded — PX4 era.** RescueSwarm's fleet is ArduPilot-only (decision
> 2026-11-25). This document is kept as a historical record. Current guidance:
> [ARDUPILOT_FLEET_ARCHITECTURE.md](ARDUPILOT_FLEET_ARCHITECTURE.md),
> [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md),
> [REAL_HARDWARE_VALIDATION_LOG.md](REAL_HARDWARE_VALIDATION_LOG.md).


**Current result: BLOCKED — no PX4 hardware has been connected.**
Every step below is unexecuted. Phase 2 is not complete until each step has
passed on a real flight controller and its evidence is recorded in the results
table.

This is the initial bench procedure only. Flight stages 5 and 6 are in
[hardware-validation.md](hardware-validation.md) and are out of scope here.

## Safety rules (non-negotiable)

- **Propellers removed** for every step, on every aircraft. Confirm visually before powering up.
- **No take-off, flight, goto or mission execution.** Run the backend with `ENVIRONMENT=bench`; the console then never offers take-off or fly-to.
- **Nothing arms automatically.** ARM is sent only in step 9, by a named operator, on a secured airframe, with a second person watching.
- **Do not weaken any safety rule** to make a step pass. A failing step is recorded as FAILED with its evidence.
- **Safety pilot.** Keep an RC transmitter bound with a kill switch assigned throughout.
- **PX4 failsafes stay enabled.** The GCS does not replace them.

## Preparation

| Item | Value to record |
|---|---|
| Flight controller (model, serial) | |
| PX4 firmware version (`ver all`) | |
| Airframe / `SYS_AUTOSTART` | |
| `MAV_SYS_ID` (must match `fleet.yaml`) | |
| Link (USB / radio model / MAVLink Router) | |
| GCS endpoint used | e.g. `serial://COM3:57600` or `udpin://0.0.0.0:14541` |
| GCS commit / working-tree state | |
| Operator(s) | |
| Date / time | |

Backend for the bench session (Windows, USB): follow
[REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md) steps 1–4. That gives a
bench `.env` (`ENVIRONMENT=bench`, random secrets, a separate bench database,
`DRONE_D1_CONNECTION=serial://COM3:57600`, D2/D3 disabled, identity probe on
and fail-closed). Then:

```powershell
.venv\Scripts\python.exe -m scripts.bench_env check     # config + bench DB, read-only
.venv\Scripts\python.exe -m scripts.hw_diagnose          # optional: passive 10 s listen, GCS stopped
.\START_RESCUESWARM.ps1                                  # one-click start
```

Keep the identity probe **on**. `NOT_PROBED` is not an acceptable result for
this procedure. Bench mode refuses to start with placeholder secrets.

Link causes shown in Fleet when step 1 does not reach CONNECTED:
`PORT NOT FOUND`, `PORT BUSY` (close QGroundControl), `NO HEARTBEAT`,
`IDENTITY REJECTED`, `CONNECT FAILED`. Record which one you saw.

## Steps

| # | Step | Pass criterion | Automated helper |
|---|---|---|---|
| 1 | **Link and identity.** Power the FC (props off). Watch Fleet → D1. | Goes through IDENTIFYING and reaches CONNECTED. Identity chip shows `ID OK` / `IDENTITY VERIFIED`. The system id shows as observed, not *configured*. | `pytest tests/hardware --run-hardware -k stage1` |
| 2 | **Wrong identity.** Set `MAV_SYS_ID` to a different value (or point D2's endpoint at D1), then reconnect. | Identity REJECTED, link refused, IDENTITY_REJECTED critical alert raised, every command disabled with "Identity rejected". Restore `MAV_SYS_ID` afterwards. | manual |
| 3 | **Hardware UID.** Read the UID from `GET /api/v1/drones/registry`, put it in `expected_hardware_uid`, restart. | Still VERIFIED. A deliberately wrong UID gives REJECTED with "hardware uid mismatch". | manual |
| 4 | **Telemetry.** Check every row of Telemetry freshness. | Position, attitude, heading, battery, GPS, health, armed, in air, flight mode and landed state are FRESH with plausible values: battery % matches the FC, attitude follows hand tilt, heading follows rotation, and armed=false, in air=false, landed state=ON_GROUND. Rejected telemetry: `none`, or explained. | `pytest tests/hardware --run-hardware -k "stage2 and plausible"` |
| 5 | **Freshness and link loss.** Unplug the link (or power off the radio). | DEGRADED at about 3 s, DISCONNECTED at about 10 s. All values go to NO_DATA (never frozen), the last known position is labelled, and a single LINK_LOST critical alert holds through the retries. Reconnect: back to VERIFIED and CONNECTED, and the alert clears once. | `pytest tests/hardware --run-hardware -k "stage2 and link_loss"` |
| 6 | **HOLD** (disarmed, props off). | The command reaches ACKNOWLEDGED, then COMPLETED with `flight_mode=HOLD` received after the send. If the FC was already in HOLD, the result must still rest on a post-send reading. | manual, from the Fleet console. `pytest tests/hardware --run-hardware --stage3 -k stage3` separately checks the acknowledgement path with a geofence upload. |
| 7 | **RTL / LAND refusals on the ground.** | The console disables both ("reported on the ground"). If sent through the API, the result is PX4's REJECTED, or UNKNOWN with a reason, and never COMPLETED. | manual |
| 8 | **Command during link loss.** Send HOLD, then pull the link within 1 s. | UNKNOWN with "link was lost before the state change could be observed", or FAILED/LINK_LOST if the link was lost before dispatch. Never COMPLETED. | manual |
| 9 | **ARM / DISARM** (airframe secured, props off, safety pilot ready, operator named). | ARM: ACKNOWLEDGED, then COMPLETED on `armed=true`. DISARM: COMPLETED on `armed=false`. Also check that PX4's own arming checks are respected: if PX4 refuses, the result is REJECTED with PX4's reason. | `pytest tests/hardware --run-hardware --stage4 -k stage4` |
| 10 | **Multi-aircraft isolation** (if more than one FC is available). | Each aircraft keeps its own identity, telemetry and command lock. A command to D1 never changes D2's state or record. | manual |

## Results

| # | Result | Evidence (log lines, screenshots, command ids) | Operator | Date |
|---|---|---|---|---|
| 1 | BLOCKED — no hardware | | | |
| 2 | BLOCKED — no hardware | | | |
| 3 | BLOCKED — no hardware | | | |
| 4 | BLOCKED — no hardware | | | |
| 5 | BLOCKED — no hardware | | | |
| 6 | BLOCKED — no hardware | | | |
| 7 | BLOCKED — no hardware | | | |
| 8 | BLOCKED — no hardware | | | |
| 9 | BLOCKED — no hardware | | | |
| 10 | BLOCKED — no hardware | | | |

Allowed results:

- **PASS:** evidence attached.
- **FAILED:** evidence attached; open an issue.
- **BLOCKED:** state the reason.

Results from test doubles, SITL or simulation are not hardware evidence and
must not be entered here.

## What was verified without hardware

This is software evidence only, not hardware validation.

- **A real connection supervisor, with no aircraft.** A bench backend with real connection supervisors and nothing attached shows D1–D3 as IDENTIFYING, then ERROR/UNVERIFIED, with the reason "no vehicle heartbeat on udpin://0.0.0.0:1454x within 3.0s".
  - Reconnects use backoff.
  - Telemetry shows NO_DATA; nothing is invented.
  - There is one LINK_LOST alert per aircraft, held across retries.
  - No identity-mismatch claim is made.
  - Commands are disabled with "No link".
- **Automated tests** against labelled test doubles:
  - telemetry validation;
  - identity statuses;
  - command verification (stale-evidence rejection, link-epoch UNKNOWN, FAILED/LINK_LOST);
  - fleet card publishing;
  - console command rules.

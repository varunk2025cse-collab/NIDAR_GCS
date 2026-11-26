# Phase 2 — Real PX4 integration

> **Superseded — PX4 era.** RescueSwarm's fleet is ArduPilot-only (decision
> 2026-11-25). This document is kept as a historical record. Current guidance:
> [ARDUPILOT_FLEET_ARCHITECTURE.md](ARDUPILOT_FLEET_ARCHITECTURE.md),
> [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md),
> [REAL_HARDWARE_VALIDATION_LOG.md](REAL_HARDWARE_VALIDATION_LOG.md).


**Status: software complete, physical validation BLOCKED.**
No PX4 flight controller has been connected to this GCS yet. Everything below
is implemented and covered by automated tests that use labelled test doubles;
none of it has been exercised against a real aircraft. Phase 2 is not complete
until every step in [PX4_BENCH_VALIDATION.md](PX4_BENCH_VALIDATION.md) has
passed on hardware with the evidence recorded there.

Related references:

- [TELEMETRY_REFERENCE.md](TELEMETRY_REFERENCE.md): streams, plausibility bounds, freshness.
- [COMMAND_VERIFICATION.md](COMMAND_VERIFICATION.md): command lifecycle and evidence rules.
- [hardware-validation.md](hardware-validation.md): the full six-stage hardware programme.

## What the GCS does and does not own

| Concern | Owner | GCS role |
|---|---|---|
| Geofence, battery, RC-loss and datalink-loss failsafes | **PX4 on the aircraft** | Reports what PX4 says. It never replaces or overrides a PX4 failsafe. |
| Link supervision, identity, telemetry plausibility | GCS | Refuses unknown aircraft, rejects implausible samples, marks data STALE / NO_DATA. |
| Commands | GCS sends, PX4 decides | A command is COMPLETED only when fresh telemetry shows the state change. |
| Re-tasking after a failure | **Nobody, automatically** | Phase 2 never re-tasks an aircraft. The operator decides. |

If the GCS link drops, the aircraft is on its own PX4 failsafes. The GCS cannot
help it, and the console says so instead of showing a last-known value as live.

## Architecture

```
fleet.yaml ──► DroneConnectionManager ──► DroneConnection (one per aircraft)
                                            │
                1. passive identity probe ──┤  pymavlink, listen-only, transmits nothing
                2. MAVSDK attach ───────────┤  MavsdkAdapter
                3. telemetry streams ───────┤  → telemetry_validation → DroneState (TimedValue)
                4. heartbeat watchdog ──────┘  DEGRADED after 3 s, DISCONNECTED after 10 s
                                                   │
           SafetyEngine (alerts) ◄── DroneState ──► TelemetryService ──► WebSocket /ws/fleet
           CommandService (verify) ◄──┘                                     │
                                                                  Fleet workspace (console)
```

Key files:

- `app/drone/connection.py`: lifecycle, identity gate, telemetry intake, watchdog, reconnect backoff.
- `app/drone/identity.py`: passive probe and endpoint translation.
- `app/drone/telemetry_validation.py`: pure plausibility checks.
- `app/drone/state.py`: freshness-aware state and the aircraft card.
- `app/services/command_service.py`: command lifecycle and verification.
- `app/services/safety_engine.py`: alerts (LINK_LOST, LINK_DEGRADED, IDENTITY_REJECTED, …).
- `frontend/src/lib/aircraft.ts`: the single rule set for which commands the console offers.
- `frontend/src/workspaces/Fleet.tsx`: the Fleet workspace.

### Connection lifecycle

`DISCOVERING → CONNECTING → IDENTIFYING → CONNECTED ⇄ DEGRADED → DISCONNECTED / ERROR`, then reconnect.

- **CONNECTED** is entered only after real MAVLink traffic, never because a socket opened.
- **DEGRADED**: no heartbeat for `heartbeat_degraded_s` (3 s). Only HOLD, RTL and LAND are offered.
- **DISCONNECTED**: no heartbeat for `heartbeat_lost_s` (10 s). Every telemetry value is cleared to NO_DATA, and `last_known_position` is kept separately and labelled as such.
- **Reconnect** uses exponential backoff: 1 s, doubling, capped at 30 s. Retries do not clear the LINK_LOST alert; it clears only on a real CONNECTED.
- **Fast reconnects.** Each link has an epoch (`connected_since`). A command being verified when the link drops ends UNKNOWN, even if the link comes back within one poll interval.

### Identity

Before MAVSDK attaches, a listen-only pymavlink probe waits for a vehicle
HEARTBEAT on the endpoint and compares its system id with `fleet.yaml`.

| `identity_status` | Meaning | Commands |
|---|---|---|
| `VERIFIED` | The expected system id was observed on the wire (and the hardware UID matched, if configured). | Allowed, subject to the other checks. |
| `NOT_PROBED` | The probe is disabled by configuration (bench only). The system id is taken from `fleet.yaml`, not observed. | Allowed. The console shows a warning chip and notice. |
| `UNVERIFIED` | Nothing answered, or the endpoint cannot be probed. Also set after any link loss until the probe passes again. | Blocked. |
| `REJECTED` | A **different** aircraft answered, or the hardware UID differs. | Blocked. The link is refused, an IDENTITY_REJECTED critical alert is raised, and a `DRONE_IDENTITY_MISMATCH` event is emitted. |

Silence is never reported as a mismatch. Only an observed, different airframe
is REJECTED.

`ENVIRONMENT=field` and `ENVIRONMENT=production` refuse to start unless
`require_identity_probe` and `fail_closed_on_identity` are both true.

## Configuration

Settings use `__` as the nested delimiter.

| Variable | Default | Purpose |
|---|---|---|
| `ENABLE_DRONE_CONNECTIONS` | `true` | Start real connection supervisors. Set `false` only for UI or unit work: then no link is attempted and the console shows NO DATA, never invented values. |
| `ENVIRONMENT` | `development` | In `bench`, the console never offers take-off or fly-to. `field` and `production` enforce the identity probe. |
| `DRONE_D1_CONNECTION` (`D2`, `D3`, …) | `fleet.yaml` | Per-aircraft endpoint override. |
| `CONNECTION__REQUIRE_IDENTITY_PROBE` | `true` | `false` gives `NOT_PROBED` (bench only). |
| `CONNECTION__FAIL_CLOSED_ON_IDENTITY` | `true` | Refuse the link when identity cannot be verified. |
| `CONNECTION__IDENTITY_PROBE_TIMEOUT_S` | `15` | How long the probe waits for a heartbeat. |
| `CONNECTION__HEARTBEAT_DEGRADED_S` / `CONNECTION__HEARTBEAT_LOST_S` | `3` / `10` | Watchdog thresholds. |
| `CONNECTION__CONNECT_TIMEOUT_S` | `30` | MAVSDK attach timeout. |
| `CONNECTION__MAVSDK_SERVER_BIN` | bundled | Path to an external `mavsdk_server` binary, if needed. |

`expected_hardware_uid` in `fleet.yaml` enables the hardware-UID gate. Read the
UID from `GET /api/v1/drones/registry` after the first verified connection.

### Endpoint formats

| Link | Endpoint | Notes |
|---|---|---|
| USB or telemetry radio on Windows | `serial://COM3:57600` | Use **two** slashes on Windows. `serial:///COM3:…` translates to `/COM3` for the probe and will not open. |
| USB or telemetry radio on Linux | `serial:///dev/ttyACM0:57600` | |
| MAVLink Router, companion or SITL forwarding to the GCS | `udpin://0.0.0.0:14541` | The default layout: one UDP port per aircraft. |
| TCP server on the GCS | `tcpin://0.0.0.0:5760` | |
| `udpout://…` | Not supported. | Cannot be probed passively; route it to a `udpin` port instead. |

USB serial baud rates are nominal (PX4 ignores them on USB CDC). For a
telemetry radio, use the radio's configured air/serial rate, typically 57600.

## Console (Fleet workspace)

- The aircraft list shows connection state, an identity chip (`ID OK`, `ID NOT PROBED`, `WRONG AIRCRAFT`, `ID ?`), battery and contact age.
- **Identity panel:** system id (marked *configured* until it is observed), endpoint, hardware UID, autopilot, firmware.
- **Link panel:** state and its duration, connected since, last contact, reconnect attempts, streams, identity, last error, rejected-telemetry counts per stream.
- **Telemetry freshness:** every stream with FRESH / STALE / NO_DATA.
- **Failsafe and mission:** flight mode, armed, in air, landed state, each with its own freshness.
- **Commands:** every button is either enabled or carries the precise reason it is not offered (`frontend/src/lib/aircraft.ts`).
  - In `bench`, take-off and fly-to are never offered.
  - An unknown armed state is never treated as disarmed.
  - Disarm is not offered while airborne.
  - A degraded link offers HOLD, RTL and LAND only.
  - One command per aircraft at a time.

## Known limitations

- **Physical validation is BLOCKED.** No hardware, no claims.
- **Live state transitions.** `DRONE_STATE_UPDATED` events carry a partial payload; the console relies on the 1 s `FLEET_SNAPSHOT` frame for connection-state transitions (up to about 1 s latency).
- **Unexpected arming.** There is no alert when an aircraft arms without a GCS command. Planned.
- **Health.** Airspeed-sensor and rangefinder health are not collected and are shown as NOT IMPLEMENTED.
- **Persisted alerts at startup.** Alerts persisted by a previous backend process are resolved at startup and re-raised when the new process observes the same condition (one transition per restart, not per retry).
- **Serial probing on Windows** is implemented through pymavlink but has only been unit-tested for endpoint translation. Stage 1 of the bench procedure must confirm it on hardware.

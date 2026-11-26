# RescueSwarm system architecture

Plain-English overview of how an aircraft's data reaches the operator, and
where each responsibility lives. Kept current with the code; sections are
added as the system grows.

## The path from a flight controller to the screen

```
 Flight controller (ArduPilot or PX4)
        │  MAVLink over USB / telemetry radio  (one COM port per aircraft)
        ▼
 Link adapter (one per aircraft, chosen by `link:` in config/fleet.yaml)
   ├─ MavsdkDroneAdapter        link: mavsdk     → mavsdk_server.exe (PX4)
   └─ PymavlinkArduPilotAdapter link: pymavlink  → pymavlink in Python (ArduPilot)
        │  the same DroneAdapter interface: connect, 14 telemetry streams, commands
        ▼
 DroneConnection (app/drone/connection.py) — one per aircraft
   identity probe → attach adapter → telemetry validation → freshness → watchdog
        ▼
 DroneState (app/drone/state.py) — the GCS's belief about the aircraft,
   every value with its age; stale values become NO_DATA, never frozen
        ▼
 FleetManager / SafetyEngine / CommandService (app/services/)
        ▼
 FastAPI backend: REST /api/v1/... and WebSocket /ws/fleet (1 Hz fleet frames)
        ▼
 Operator console (React, served at /console) — Fleet, Live Ops, etc.
```

## Key terms

| Term | Meaning here |
|---|---|
| COM port | Windows' name for a serial link. Each aircraft is mapped to its own by `DRONE_<ID>_CONNECTION`; never guessed. |
| MAVLink | The message protocol drones and ground stations speak. |
| Heartbeat | A 1 Hz "alive, and this is who I am" message. Proves presence and identity, not telemetry health. |
| System ID / component ID | Which aircraft (D1=1, D2=2, D3=3) and which part of it (1 = autopilot) sent a message. |
| Identity probe | `app/drone/identity.py`: listens (never sends) for a heartbeat and checks system id and autopilot type before any link is attached. |
| Adapter | The code that actually talks to one aircraft. Exactly one per aircraft. |

## Why two adapters

- **MAVSDK** (`link: mavsdk`) was the original path, built for PX4. It runs
  a helper program, `mavsdk_server.exe`. Windows Smart App Control blocks
  that program on this ground station because it is not digitally signed.
- **pymavlink** (`link: pymavlink`) runs inside Python, which Windows allows,
  and speaks ArduPilot natively. D1 runs ArduCopter 4.6.3, so D1 uses it.

Both implement `app/drone/adapter.py::DroneAdapter`, so everything above the
adapter — identity rules, validation, freshness, safety engine, console — is
shared and unchanged. A `link: pymavlink` aircraft must declare
`autopilot: ARDUPILOT` (enforced in config).

## Who may send what (current stage)

| Layer | Rule |
|---|---|
| pymavlink adapter | May transmit only SET_MESSAGE_INTERVAL and REQUEST_MESSAGE (allow-list in code). No heartbeat, parameter write, mode change, arming or actuator command. |
| CommandService `LINK_SUPPORT` | A link that cannot carry a command refuses it before it is recorded as sent. The pymavlink link carries no commands yet. |
| CommandService `AUTOPILOT_SUPPORT` | On ArduPilot, movement/upload commands are refused until validated there. RTL, LAND, HOLD and DISARM stay permitted by policy. |
| Identity | Wrong system id or wrong autopilot type on a port → IDENTITY REJECTED, no commands. |

There is one serial connection per aircraft: the identity probe opens the
port, listens and closes it; only then does the adapter open it.

## Where things live

| Concern | File |
|---|---|
| Fleet / per-aircraft config (`system_id`, `autopilot`, `link`) | `config/fleet.yaml`, `app/core/config.py` |
| Serial port discovery and busy/missing explanations | `app/drone/serial_ports.py` |
| Identity probe | `app/drone/identity.py` |
| Adapters | `app/drone/mavsdk_adapter.py`, `app/drone/pymavlink_adapter.py` |
| Connection lifecycle, link causes | `app/drone/connection.py` |
| Telemetry validation / freshness | `app/drone/telemetry_validation.py`, `app/core/freshness.py` |
| Commands and their preconditions | `app/services/command_service.py` |
| Alerts (incl. uncommanded arming) | `app/services/safety_engine.py` |
| Startup / diagnostics | `START_RESCUESWARM.ps1`, `scripts/bench_env.py`, `scripts/hw_diagnose.py` |

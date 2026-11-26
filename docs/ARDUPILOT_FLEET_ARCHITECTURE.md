# ArduPilot fleet architecture (official)

**RescueSwarm GCS → MAVLink → ArduPilot → D1, D2, D3.** There is no PX4
aircraft in this project.

| Aircraft | Role | Firmware | MAVLink system id | Link | Status (2026-11-25) |
|---|---|---|---|---|---|
| D1 | Scout 1 | ArduCopter (4.6.3 observed) | 1 | pymavlink, `serial://COM12:115200` | Bench: identity + telemetry verified; **not flight-ready** (no GPS, no battery monitor, compass unhealthy, no RC) |
| D2 | Scout 2 | ArduCopter | 2 | pymavlink | Disabled until its port is mapped; not hardware-validated |
| D3 | Delivery | ArduCopter | 3 | pymavlink | Disabled until its port is mapped; not hardware-validated |

## Layers

```
 Operator console (React)  ──REST / WebSocket──►  FastAPI backend
                                                   │ services: missions, search, delivery,
                                                   │ safety engine, command service
                                                   ▼
                              DroneConnection (one per aircraft)
                     identity probe (system id + ArduPilot on the wire, fail-closed)
                     → link adapter → telemetry validation → freshness → watchdog
                                                   ▼
                     PymavlinkArduPilotAdapter (one per aircraft, one serial port each)
                                                   ▼  MAVLink 2
                                   ArduCopter flight controller (D1 / D2 / D3)
```

## Principles

1. **MAVLink is the protocol; ArduPilot is the authority.** ArduPilot owns
   failsafes, the onboard fence and flight. The GCS supervises, reports and
   commands; it never replaces an ArduPilot failsafe.
2. **One link per aircraft, explicit mapping.** Each aircraft has exactly one
   adapter and one port, set in `.env` (`DRONE_<ID>_CONNECTION`). Ports are
   never guessed; two aircraft can never share one.
3. **Identity before anything.** System id and autopilot type are checked on
   the wire before a link attaches. A different aircraft or firmware on a
   port is REJECTED and every command blocked.
4. **ArduPilot vocabulary to the operator.** The console should show
   ArduPilot's own names (LOITER, AUTO, GUIDED, RTL, SMART_RTL…). Internally
   the GCS keeps a small set of *meanings* (holding, flying a plan, returning,
   landing) used for verification and failsafe detection — see the plan, phase 1.
5. **A command is enabled only after it is validated on ArduPilot.** Each
   command gets an ArduPilot-specific implementation, an observable
   verification rule, and a props-off bench test before the
   `AUTOPILOT_SUPPORT` gate opens for it. Recovery commands (RTL, LAND,
   HOLD/LOITER, DISARM) come first.
6. **The pymavlink adapter sends only allow-listed messages.** The allow-list
   grows one validated command at a time; it never becomes a generic MAVLink
   pass-through.
7. **Honest telemetry.** Missing sensors are NO DATA, never zero; a
   heartbeat proves presence, not health.

## ArduPilot specifics the GCS must respect

| Topic | ArduPilot behaviour | GCS responsibility |
|---|---|---|
| Telemetry streams | Off until requested (`SRn_*` = 0 on D1) | Request with `SET_MESSAGE_INTERVAL` (runtime only, not saved — verified) |
| Modes | Copter custom modes (STABILIZE, LOITER, AUTO, GUIDED, RTL, SMART_RTL, LAND, BRAKE…) | Show ArduPilot names; map to meanings for verification |
| Pre-arm | Failures arrive as STATUSTEXT "PreArm: …" | Surface them; never arm while any is active |
| GCS failsafe | Tracks heartbeats from `SYSID_MYGCS` | Decide RescueSwarm's GCS id and heartbeat before commands are enabled |
| Fence | Enforced only if `FENCE_ENABLE`, `FENCE_TYPE`, `FENCE_ACTION` set | Read and verify in preflight; upload polygon via mission protocol (fence type) |
| Missions | Item 0 = home; speed via `DO_CHANGE_SPEED` | Upload/verify accordingly; verify progress against ArduPilot numbering |
| Fly-to | GUIDED mode position target | Delivery dispatch through GUIDED |
| Payload | Gripper (`DO_GRIPPER`, `GRIP_*`) or servo (`DO_SET_SERVO`) | Integrate once the D3 mechanism is known |
| Identity | `AUTOPILOT_VERSION.uid/uid2` may be 0 (D1) | Combine system id + autopilot type + recorded USB serial (USB links); define a rule for radio links |

## What stays from the earlier design

Mission planning, sectors, coverage, survivor ingestion, delivery workflow,
safety engine, alerts, audit log, console, bench database and launcher are
autopilot-neutral and stay. The MAVSDK adapter remains in the code but is
**not used** by the fleet (it cannot run on this ground station and has no
ArduPilot validation); it is not deleted until the migration plan says so.

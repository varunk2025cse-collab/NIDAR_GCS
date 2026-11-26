# Command verification

A command is never reported as done because it was sent, or because the autopilot
acknowledged it. It is **COMPLETED** only when telemetry received *after the
command was sent* shows the aircraft in the commanded state. Everything short
of that is reported as exactly what it is.

Implementation: `app/services/command_service.py`.
Tests (test doubles, labelled as such):

- `tests/unit/test_command_verification.py`
- `tests/unit/test_command_service.py`
- `frontend/tests/aircraft.test.ts`

**Status:** verified against test doubles only. No command has been verified
against real hardware yet. The fleet is ArduPilot-only; on ArduPilot every command is
refused until validated there (see [ARDUPILOT_MIGRATION_PLAN.md](ARDUPILOT_MIGRATION_PLAN.md)).

## Pipeline

1. **Idempotency.** A repeated `idempotency_key` (request body) returns the original record. No second command is sent, and the response says it is a replay.
2. **Preconditions.** Each check passes, warns or fails; any failure blocks the command. The response is `409 DRONE_NOT_READY` with every check listed. The attempt is audited, but no command record is created.
   - `CONNECTION`: commandable link required. DEGRADED is accepted only for recovery commands (HOLD, RTL, LAND) or an explicit override.
   - `IDENTITY`: the identity must be verified (or `NOT_PROBED` on the bench).
   - `TELEMETRY_FRESHNESS`: telemetry no older than 5 s. This is only a warning for recovery commands.
   - Flight commands also need battery, GPS and health. Take-off needs not airborne and an altitude between 0 and 500 m. Disarm needs not airborne. Arm warns if already armed.
3. **Exclusivity.** One command per aircraft at a time. A second request gets `409 COMMAND_IN_PROGRESS`, and the card's `busy_with_command` names the command running.
4. **Dispatch.** The record goes `REQUESTED → SENT_TO_MAVSDK`, the send time is taken from the monotonic clock, then the MAVSDK call runs under a per-command timeout.
5. **Acknowledgement.** On the MAVSDK result, the record goes to `SENT_TO_AUTOPILOT`, then:
   - **No acknowledgement:** `UNKNOWN`. The autopilot may or may not have acted.
   - **The autopilot refused** (denied, failed, unsupported, …): `REJECTED`. The response is `409 COMMAND_REJECTED` with the autopilot's result code.
   - **Accepted:** `ACKNOWLEDGED`. This is **not** COMPLETED.
6. **Verification.** The service polls the aircraft state every 0.5 s for up to 20 s (`COMMAND__VERIFICATION_TIMEOUT_S`) until the predicate holds on fresh evidence:
   - holds: `STATE_CHANGED` is recorded, then `COMPLETED`;
   - otherwise: `UNKNOWN`, with the reason.
7. **Finalise, audit, publish.** Every outcome is written to the command record and the audit log, and published as `COMMAND_UPDATED`.

## States

| State | Terminal | Meaning |
|---|---|---|
| `REQUESTED` | | Record created; preconditions passed. |
| `SENT_TO_MAVSDK` | | Handed to MAVSDK. |
| `SENT_TO_AUTOPILOT` | | The transport returned a result from the autopilot. Stored as `SENT_TO_PX4` before 2026-11-25; old records read back as `SENT_TO_AUTOPILOT`. |
| `ACKNOWLEDGED` | | The autopilot accepted it. **Not** proof the aircraft did it. |
| `STATE_CHANGED` | | Fresh telemetry shows the commanded state (recorded transition). |
| `COMPLETED` | ✔ | Acknowledged **and** the state change was observed. |
| `REJECTED` | ✔ | Blocked by a precondition, or refused by the autopilot. |
| `TIMEOUT` | ✔ | No response from the autopilot within the command timeout. |
| `FAILED` | ✔ | Transport error, or the link was lost before dispatch (`LINK_LOST`). |
| `UNKNOWN` | ✔ | Acknowledged (or unacknowledged) but the outcome could not be observed. The aircraft's state must be checked. |

Mapping to the Phase 2 directive's vocabulary:

| Directive term | State here |
|---|---|
| ACCEPTED | `ACKNOWLEDGED` |
| IN_PROGRESS | `SENT_TO_MAVSDK`, `SENT_TO_AUTOPILOT`, `STATE_CHANGED` |
| REFUSED | `REJECTED` |
| COMPLETED | `COMPLETED` |
| TIMEOUT | `TIMEOUT`, or `UNKNOWN` when the autopilot acknowledged but no state change was seen |

## Evidence rules

| Command | Predicate | Evidence field(s) | Timeout |
|---|---|---|---|
| ARM | `armed is True` | `armed` | 15 s |
| DISARM | `armed is False` | `armed` | 15 s |
| HOLD | `flight_mode == "HOLD"` | `flight_mode` | 15 s |
| RTL | `flight_mode == "RETURN_TO_LAUNCH"` | `flight_mode` | 30 s |
| LAND | `in_air is False` or `landed_state == "ON_GROUND"` | `in_air`, `landed_state` | 180 s |
| TAKEOFF | `in_air is True` | `in_air` | 60 s |
| START / RESUME MISSION | `flight_mode == "MISSION"` | `flight_mode` | 15 s |
| PAUSE MISSION | `flight_mode in ("HOLD", "PAUSED")` | `flight_mode` | 15 s |

The timeout bounds the MAVSDK call. Verification then has its own 20 s window.

- **Only post-send readings count.** An evidence field counts only if it was received *strictly after* the send time. A reading that already matched before the command (for example, HOLD when the aircraft was already holding) is **not** evidence. The comparison is a strict `>` because the Windows monotonic clock ticks at 15.6 ms, and a reading in the same tick as the send cannot be proven to follow it.
- **Link epoch.** Verification records `connected_since` when it starts. If the link drops, or drops and comes back (a new `connected_since`), verification stops at once with `link_lost: true`. The command ends `UNKNOWN`, and the detail says the link was lost after acknowledgement. Telemetry from a new link is never taken as evidence for a command sent on the old one.
- **Link lost before dispatch.** If the adapter is gone by the time the command would be sent, the record is closed as `FAILED / LINK_LOST`, audited and published, rather than left in flight.

## Console behaviour

`frontend/src/lib/aircraft.ts` decides what is offered. Each disabled button
carries its reason:

- **Role:** viewers are read-only.
- **Environment:** in `bench`, take-off and fly-to are never offered.
- **Identity:** REJECTED blocks everything; UNVERIFIED blocks everything.
- **Link:** none, so nothing is offered; DEGRADED offers HOLD, RTL and LAND only.
- **Busy:** another command is executing.
- **State:**
  - an unknown armed state blocks arm and disarm;
  - disarm is blocked while airborne;
  - land and RTL are blocked when the aircraft reports it is on the ground.

The backend enforces its own preconditions independently. The console rules
only keep the operator from sending something the backend would refuse.

ARM is never sent automatically by anything in this GCS.

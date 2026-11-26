# GCS MAVLink system ID — investigation (decision G1, deferred)

Status: **investigation only. Nothing changed** — RescueSwarm still uses
system id 245; no flight-controller parameter was written.

## 1. What D1 reports (read-only)

Read four times on 2026-11-25 (`PARAM_REQUEST_READ` only; files in
`D:\gcs-e2e-profiles\d1_params_*.json`), identical every time:

| Parameter | D1 value | Meaning |
|---|---|---|
| `SYSID_THISMAV` | 1 | D1's own system id (matches fleet.yaml) |
| `SYSID_MYGCS` | **255** | The GCS system id ArduPilot watches for its GCS failsafe |
| `SYSID_ENFORCE` | 0 | ArduPilot accepts MAVLink commands from any system id |
| `FS_GCS_ENABLE` | 1 | GCS-loss failsafe enabled |
| `FS_GCS_TIMEOUT` | 5 s | Time without a GCS heartbeat before it acts |
| `MAV_GCS_SYSID` | not present | Newer firmware name for the same setting (not in 4.6.3) |

Fresh read (session 8, 2026-11-25, after the Phase 1 changes): identical —
`SYSID_MYGCS` = 255, `SYSID_THISMAV` = 1, `SYSID_ENFORCE` = 0,
`FS_GCS_ENABLE` = 1, `FS_GCS_TIMEOUT` = 5.

## 2. Where RescueSwarm defines its own identity

| Location | Value | Transmits? |
|---|---|---|
| `app/core/config.py` `ConnectionConfig.gcs_system_id` / `gcs_component_id` | **245 / 190** (no `.env` override) | — |
| `app/drone/pymavlink_adapter.py` (fleet link) | uses 245/190 | Yes: only SET_MESSAGE_INTERVAL / REQUEST_MESSAGE. **No heartbeat.** |
| `app/drone/mavsdk_adapter.py` (unused by the fleet) | 245/190 | Would send MAVSDK heartbeats |
| `app/drone/identity.py` probe | source 255 | No (listen only) |
| `scripts/hw_diagnose.py` | source 255 | No (listen only) |
| `.env.example` | `CONNECTION__GCS_SYSTEM_ID=245` | — |

## 3. Conflicts

- Aircraft use 1, 2, 3; RescueSwarm 245 — no clash.
- **255 is the default of Mission Planner, QGroundControl and MAVProxy.** Any
  of them on the same link (e.g. via a radio + MAVLink Router in the field)
  would share 255 with RescueSwarm if RescueSwarm switched to 255.
- A companion computer talking MAVLink to its autopilot uses the vehicle's
  system id with its own component id — no clash with a GCS id.

## 4. How ArduPilot's GCS failsafe behaves

ArduPilot only counts heartbeats from `SYSID_MYGCS`. The GCS failsafe is armed
once such a heartbeat has been seen; if they then stop for `FS_GCS_TIMEOUT`
while the aircraft is armed, `FS_GCS_ENABLE` decides the action.

Today: RescueSwarm sends **no** heartbeat and identifies as 245, so D1's GCS
failsafe never tracks RescueSwarm. That is acceptable only while RescueSwarm
is telemetry-only (Phase 1/2); it must be settled before Phase 3.

## 5. Options

| | A. Keep 245, set `SYSID_MYGCS=245` on each aircraft | B. Switch RescueSwarm to 255 |
|---|---|---|
| Flight-controller change | One approved, logged parameter write per aircraft | None |
| Failsafe tracks | **RescueSwarm specifically** | Any GCS using 255 (Mission Planner/QGC/MAVProxy too) |
| Masking risk | A diagnostic Mission Planner session cannot hide a lost RescueSwarm link | If another 255 GCS is connected, losing RescueSwarm's link would not trigger the failsafe |
| Protocol ambiguity | None | Two GCS with the same id can confuse parameter/mission transactions |
| Later hardening | `SYSID_ENFORCE=1` would let only RescueSwarm command the aircraft | `SYSID_ENFORCE=1` would still admit any 255 GCS |

## 6. Recommendation

**Option A — keep RescueSwarm at 245 and, in Phase 2/3, set
`SYSID_MYGCS=245` on D1, D2 and D3** (each change approved by the operator,
read back and logged). This revises the earlier tentative suggestion of 255:
with the evidence above, a unique GCS identity is the safer design because a
lost RescueSwarm link can never be masked by another ground station.

Expected configuration once approved:

| Aircraft | `SYSID_THISMAV` | `SYSID_MYGCS` | `FS_GCS_ENABLE` | RescueSwarm sends |
|---|---|---|---|---|
| D1 | 1 | 245 | ≥ 1 (action agreed by the team) | heartbeat as 245/190 (Phase 3) |
| D2 | 2 | 245 | ≥ 1 | same |
| D3 | 3 | 245 | ≥ 1 | same |

Order of work (none started): fresh read on replug → operator approves the
write → write one aircraft → read back → log → only then add the GCS
heartbeat (Phase 3).

# Three-drone autonomy integration

Date: 2026-11-26. Fleet: D1 scout, D2 scout, D3 delivery — all ArduPilot.

## 1. Operational architecture

```
 D1 camera + companion ──(HTTPS, detections v1)──┐
 D2 camera + companion ──(HTTPS, detections v1)──┤
                                                 ▼
                       GCS  ┌─ survivor ingestion ─ validator ─ dedupe ─ confirmation policy ─► map / Survivors
                            │
 D1 ArduPilot ─MAVLink─┐    ├─ telemetry (one pymavlink adapter per aircraft, system-id filtered)
 D2 ArduPilot ─MAVLink─┼───►├─ search progress (sync_progress, per sector, per plan segment)
 D3 ArduPilot ─MAVLink─┘    ├─ scout availability (state machine per scout)
                            ├─ unfinished-sector analysis → proposal → operator approval
                            │                                   └─ (SITL only) autonomous execution
                            └─ delivery tasks (D3) — only for CONFIRMED survivors, dispatch manual by default
```

## 2. Isolation guarantees (and the tests that hold them)

| Guarantee | How | Test |
|---|---|---|
| Telemetry never mixed | one adapter per aircraft; messages with another system id dropped; identity probe fail-closed | `test_three_vehicles_stay_isolated`, `test_wrong_system_id_is_never_adopted` |
| Commands reach one aircraft | per-aircraft adapter + command record | `test_commands_are_verified_from_telemetry_per_aircraft` |
| Missions per aircraft | separate mission storage on each vehicle; read-back per upload | `test_three_vehicles_stay_isolated` |
| Detections per aircraft | key bound to drone id (403 otherwise); records keyed by (drone, detection id) | `test_a_scout_cannot_post_as_another_aircraft`, `test_d1_and_d2_detections_arrive_simultaneously_and_stay_separate` |
| A failed scout does not corrupt the other's mission | handover only after the replacement's telemetry confirms; failures leave ownership unchanged | `test_upload_refused_fails_without_changing_ownership` |
| D3 never drafted into search | ROLE check; D3 receives no search plan | `test_both_scouts_lost_blocks_and_preserves_the_work`, `test_search_detect_confirm_lose_a_scout_reassign` |
| Reassignment does not touch survivors/deliveries | separate services and tables; reassignment writes only sectors/assignments/proposals | code review; e2e test |

## 3. Concurrency

* Detection ingestion is an HTTP request handler; it reads fleet state but never
  waits on an adapter, so it cannot block telemetry. Telemetry is read by each
  adapter's own thread and handed to the event loop.
* The availability monitor runs every `interval_s` (1 s) and only *reads* state;
  executing a reassignment goes through the command service like any operator
  command.
* Simultaneous D1/D2 detection posts were exercised concurrently
  (`test_d1_and_d2_detections_arrive_simultaneously_and_stay_separate`).

## 4. D3 (delivery)

Becomes eligible for a task only when a survivor is CONFIRMED (policy or
operator) and reaches PENDING_DELIVERY. Dispatch is manual
(`AUTO_DISPATCH_DELIVERIES=false` default); payload release is not implemented.
D3 is never a search replacement.

## 5. What is and is not integrated on real aircraft

All of the above runs in software today. On the real fleet: D1 is
telemetry-only (no commands, no heartbeat), D2/D3 are not connected, no
companion computer or camera is fitted. See `END_TO_END_AUTONOMY_VALIDATION.md`.

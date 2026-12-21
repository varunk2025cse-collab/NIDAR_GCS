# Autonomous mission orchestrator (Stage D)

Status per phase. Evidence classes: **DESIGNED**, **IMPLEMENTED + SOFTWARE
TESTED**, **DEMONSTRATED ON REAL HARDWARE** (nothing here is claimed at that
level). Audit and design: [STAGE_D_D0_AUDIT.md](STAGE_D_D0_AUDIT.md).

| Phase | Status |
|---|---|
| D0 repository audit | done |
| D1 task model | IMPLEMENTED + SOFTWARE TESTED (live caller since D3) |
| D2 eligibility + assignment | IMPLEMENTED + SOFTWARE TESTED (unit, rollback-only smoke on `nidar_gcs_test`, integration on `nidar_gcs_itest`: 11/11, three runs) |
| D3 live orchestrator integration | IMPLEMENTED + SOFTWARE TESTED (unit 29, integration on `nidar_gcs_itest`: 25/25, three runs together with D2's 11). Reachable only through an authorised start, which this build refuses. |
| D4–D8 | DESIGNED |

## D1 — task model

A **task** is one unit of work the orchestrator gives an aircraft. Tasks sit
*under* the mission state machine (`MissionState`). They never change the
mission state, and they never command an aircraft. Assigning a task records
who owns the work. Flying it is a separate step that goes through the existing
execution-gated services, which refuse every aircraft action in this build.

### Types and references

| Task type | Must reference | Base priority |
|---|---|---|
| RECOVER_AIRCRAFT | `subject_drone_uuid` (aircraft to recover) | 400 |
| REASSIGN_TASK | `parent_task_id` + `subject_drone_uuid` (lost owner) | 300 |
| DELIVER_SURVIVOR_KIT | `survivor_id` (`delivery_task_id` is set later by Stage F) | 250 |
| VERIFY_DETECTION | `survivor_id` | 200 |
| SEARCH_SECTOR | `sector_id` | 100 + sector priority (clamped 0–99) |

- A higher priority number is more urgent, as with `SearchSector.priority`. Search can never outrank survivor work.
- Processing order: highest priority, then oldest, then task id. The order is deterministic.

### States (`TASK_TRANSITIONS` in `app/core/enums.py`)

```
PENDING -> ELIGIBILITY_CHECK -> ASSIGNED -> IN_PROGRESS -> COMPLETED
              |  ^                 |            |
              v  |                 v            v
            BLOCKED <---------- REASSIGNED / FAILED
   BLOCKED/FAILED -> PENDING  = retry (counted in `attempt`, limit 3)
   any non-terminal -> CANCELLED;   COMPLETED, CANCELLED are terminal
```

- A task never goes from PENDING straight to ASSIGNED: the eligibility check always comes first.
- COMPLETED is reachable only from IN_PROGRESS.
- ASSIGNED requires the aircraft that takes the task.
- When the owner gives a task up (REASSIGNED, BLOCKED, FAILED, CANCELLED), the owner field is cleared. The timeline keeps the previous owner.
- On COMPLETED, the owner is kept as the record of who did the work.
- After the retry limit, a further retry is refused with `TASK_RETRY_LIMIT`. The orchestrator then raises MISSION_RECOVERY_REQUIRED (phase D4).

### Sector consistency

`SearchSector.state` keeps meaning *coverage*. The task state means the
*assignment lifecycle*. `SECTOR_STATES_FOR_TASK` lists the sector states that
agree with each task state. A unit test checks every task transition: whatever
agreeing state the sector is in, it can either stay there or make one move
allowed by `SECTOR_TRANSITIONS`. The two machines can therefore always be kept
in step without forcing either one. Route generation, including the 1 cm
inset, is unchanged.

### Storage

- Table `mission_tasks`, created by migration `0003_mission_tasks`. It is additive and idempotent.
- The migration was applied to `nidar_gcs_test` only, on 2026-12-20. The bench DB is not migrated.
- Partial unique indexes allow at most one open task per sector, and one open task of each type per survivor.

### Records

- Every state change writes a `TASK_STATE_CHANGED` row to `mission_events`, in the caller's transaction, with from/to, attempt, owner and previous owner.
- Decisions (`app/services/decision_log.py`, now with an optional `task_id`):
  - TASK_CREATED and TASK_PRIORITISED when a task is created;
  - TASK_PRIORITISED on a priority change;
  - TASK_BLOCKED, TASK_FAILED and TASK_RETRIED on those changes.
- All 14 Stage D decision kinds are defined. *Superseded by D3:* the orchestrator now calls the task service, and every Stage D kind except MISSION_PROGRESS_UPDATED is in `EMITTED_KINDS`.

### Evidence

- `tests/unit/test_mission_tasks.py`: 56 tests covering the transition table, sector consistency for every transition, reference validation, ownership, retries, records and ordering.
- Rollback-only smoke test on `nidar_gcs_test`: create → transition → duplicate open sector task refused by the index → new task allowed after cancel → 0 rows left.

## D2 — aircraft eligibility and deterministic assignment

Two separate questions, answered by separate code:

| Question | Module | Writes? |
|---|---|---|
| May this aircraft do this task now? | `app/services/eligibility.py` (pure) | no |
| What evidence is there? | `app/services/eligibility_facts.py` | no (reads) |
| Which eligible aircraft is best? | `app/services/assignment.py` `select_aircraft_for_task` (pure) | no |
| Make it so | `AssignmentService.commit` → `TaskService.transition` | yes, in the caller's transaction |

Nothing in D2 is connected to a live mission (phase D3), and nothing in D2 can command an aircraft.

### Inputs and authoritative sources

| Input | Authoritative source | Freshness requirement | Missing-data behaviour |
|---|---|---|---|
| Registry id, enabled, configured role, payload capacity | fleet configuration (`FleetManager.drone_config` / `drone_uuid`) | static | not configured → `AIRCRAFT_NOT_REGISTERED`; capacity missing → `PAYLOAD_CAPACITY_UNKNOWN` |
| Stored aircraft record | `drones` row with the same `drone_id` | static | missing or different id → `IDENTITY_RECORD_MISMATCH` |
| Mission membership | `mission_drones`, `released_at IS NULL` | at evaluation | not a member → `NOT_MISSION_MEMBER` / `MEMBER_OF_OTHER_MISSION` |
| Link state | `DroneState.connection_state` | live | not CONNECTED → `LINK_DEGRADED` / `LINK_DOWN` / `LINK_NOT_ESTABLISHED` |
| Identity | `DroneState.identity_status` + `identity_verified` (both must agree) | live | `IDENTITY_UNVERIFIED` / `IDENTITY_REJECTED` |
| Battery | `DroneState.battery` judged by `FreshnessPolicy` | FRESH (≤ `battery_fresh_s`, default 5 s) | `BATTERY_UNKNOWN` / `BATTERY_STALE`, never a number |
| Position | `DroneState.position` judged by `FreshnessPolicy` | FRESH (≤ `position_fresh_s`, default 2 s) | `POSITION_UNKNOWN` / `POSITION_STALE`, never zero distance |
| On ground / flying | `DroneState.in_air` | not NO_DATA | `FLIGHT_STATE_UNKNOWN` |
| Autopilot health | `DroneState.health` | not NO_DATA | `HEALTH_UNKNOWN`; failing checks → `HEALTH_FAULT` (not-armable on the ground excepted, as in the safety engine) |
| Safety restrictions | `SafetyEngine.active_alerts()` (CRITICAL / EMERGENCY for this aircraft), `DroneState.geofence_status` | live | breached → `GEOFENCE_BREACHED`; unknown while flying → `GEOFENCE_STATUS_UNKNOWN` |
| Command in progress | `DroneState.busy_with_command` | live | `COMMAND_IN_PROGRESS` |
| Search sensor | camera configuration (`VideoService.cameras`) | static | none → `SEARCH_SENSOR_NOT_CONFIGURED` |
| Existing commitments | `mission_tasks` held (ASSIGNED / IN_PROGRESS) by the aircraft | at evaluation | — |
| Task location, route length | the task's sector waypoints / survivor location | at evaluation | no route → `SEARCH_ROUTE_MISSING`; for costing → `ENERGY_COST_UNKNOWN` |
| Thresholds | `settings.safety` and the energy model | static | — |

### Capability and role derivation

Capabilities are derived from configuration, following the approved D0 decision. Each capability records the source that supports it:

- **SEARCH** comes from either of two sources:
  - an enabled VISIBLE or THERMAL camera configured for the aircraft that the onboard detector uses (`camera_with_onboard_detector`);
  - an enabled imaging camera plus the configured role SCOUT (`configured_role+imaging_camera`).
- **DELIVERY** requires a configured `payload_capacity_g` above 0.
- **Logical role** is derived from the capabilities: `SEARCH`, `DELIVERY`, `SEARCH_AND_DELIVERY` or `NONE`. It is computed on every evaluation and never stored.

Names, callsigns and `drone_id` never contribute; `AircraftFacts` has no name field. RECOVERY_SUPPORT is not implemented, because the architecture has no aircraft that recovers another one.

Task requirements:

| Task type | Requirements |
|---|---|
| SEARCH_SECTOR | SEARCH capability and a generated route |
| VERIFY_DETECTION | SEARCH capability |
| DELIVER_SURVIVOR_KIT | DELIVERY capability, a known kit mass within capacity, and evidence that a kit is loaded. No source exists yet for the last two (Stage F), so delivery is honestly blocked (`PAYLOAD_COMPATIBILITY_UNKNOWN`, `PAYLOAD_LOADED_UNKNOWN`) |
| RECOVER_AIRCRAFT | Only the aircraft being recovered, with a verified identity and a CONNECTED link. Battery, safety alerts and existing tasks do not block it, because they are why it is being recovered |
| REASSIGN_TASK | Never held by an aircraft (`TASK_NOT_AIRCRAFT_ASSIGNABLE`). The replacement is selected for the parent task |

### Battery policy

The policy uses the existing thresholds and adds none:

- **Thresholds:** `settings.safety` (critical 25 %, take-off minimum 50 %, delivery minimum 45 %, reserve 25 %) and the energy model.
- **Always:** battery at or below critical → `BATTERY_CRITICAL`.
- **Energy model uncalibrated** (the state of this build: no `config/energy_model.yaml`):
  - Search or verification on the ground needs only the configured take-off minimum. The result carries `ENERGY_NOT_COSTED` (INFO), stating that the task's energy was not costed.
  - A flying aircraft taking new work → `ENERGY_MODEL_UNCALIBRATED` (blocks). This is the existing reassignment rule; the WARN now blocks, as approved in D0.
  - Delivery → `ENERGY_MODEL_UNCALIBRATED` (blocks), unless the existing `allow_uncalibrated_delivery` switch is set.
- **Energy model calibrated:**
  - Search costs transit + route + return to home.
  - Delivery follows the same structure as `EnergyModelConfig.estimate`: loaded outbound leg, hover, empty return.
  - Environmental and safety factors, plus take-off overhead on the ground, are applied.
  - The battery left must be at least max(safety reserve, energy-model reserve). Otherwise `BATTERY_INSUFFICIENT_FOR_TASK`.
  - Missing position, task location, home or route → `ENERGY_COST_UNKNOWN`.
- **Limitation:** the remaining mission time is not checked yet. That is phase D3/D5.

### Ranking policy (`D2-assignment-1`)

Eligibility is a hard gate: ineligible aircraft are never ranked. Eligible aircraft are ordered lexicographically. A weighted score would claim precision the evidence does not have.

1. **Role fit.** A single-role aircraft ranks before a multi-role one, keeping multi-role aircraft free.
2. **Distance** to the task's first point, in 50 m buckets so GPS jitter cannot flip the order. Unknown distance ranks after any known one; it is never zero.
3. **Battery**, higher first, in 5 % buckets. Unknown ranks last.
4. **`drone_id`**, ascending.

**Hysteresis:** an eligible current owner keeps the task unless a challenger has a better role fit or is at least 150 m closer.

**Determinism:**
- Candidates are sorted before evaluation.
- No randomness, and no wall-clock reads inside the pure functions; time is passed in.
- Identical inputs give an identical recommendation in any input order (tested with 20 shuffles).

### Commitment boundary and concurrency

`preview` and `select_aircraft_for_task` write nothing: no task change, no event, no decision. A recommendation is labelled `"kind": "RECOMMENDATION", "committed": false`.

`AssignmentService.commit(session, mission_id, recommendation)` runs in the caller's transaction:

1. Lock the task row (`SELECT … FOR UPDATE`).
2. Refuse if:
   - the mission does not match (`ASSIGNMENT_CROSS_MISSION`);
   - no aircraft was selected (`NO_ELIGIBLE_AIRCRAFT`);
   - the recommendation is older than `command_requires_telemetry_age_s`, 5 s (`EVALUATION_STALE`);
   - the task is not in ELIGIBILITY_CHECK or REASSIGNED (`TASK_NOT_ASSIGNABLE`). Completed tasks are therefore refused.
3. Lock the aircraft's `drones` row (`FOR UPDATE`). This serialises every commit for one aircraft.
4. Re-read the evidence and re-evaluate. If the aircraft is no longer eligible → `ELIGIBILITY_CHANGED`.
5. Assign through `TaskService.transition` inside a savepoint.
6. Database backstop: migration `0004_one_task_per_aircraft` adds a partial unique index allowing one held task per aircraft. It is needed because `TaskService.transition` is also reachable from future D3/D4 paths that skip the lock. A violation → `ASSIGNMENT_CONFLICT`.

Every refusal is recorded as a decision and returned (`AssignmentOutcome`), not raised. The caller can therefore commit the explanation even though no assignment happened.

**Limitation:** a SEARCH_SECTOR commit does not yet move the sector to ASSIGNED. Keeping sector and task in step (`SECTOR_STATES_FOR_TASK`) is the orchestrator's job in D3, in the same transaction.

### Decision records

All decisions are written only by `commit`, carry `task_id` and policy versions, and hold decision-time values rather than raw telemetry:

| Event | Kind / outcome |
|---|---|
| Eligible candidate | `AIRCRAFT_ELIGIBILITY_EVALUATED` / APPLIED |
| Ineligible candidate | `AIRCRAFT_REJECTED` / REJECTED, with blocker codes |
| Assignment made | `AIRCRAFT_SELECTED` / APPLIED, with the full ranking |
| No eligible aircraft | `ALLOCATION_BLOCKED` / BLOCKED, with a blocker summary |
| Stale, cross-mission or changed eligibility | `AIRCRAFT_REJECTED` / REJECTED |
| Conflict | `AIRCRAFT_REJECTED` / BLOCKED |

*Superseded by D3:* the orchestrator calls `commit`, so these kinds moved to `EMITTED_KINDS`.

### API

Both endpoints are VIEWER, GET only, and mission-scoped:

- `GET /api/v1/missions/{id}/tasks`: the task list. `orchestrator_live` is true only while the D3 reconcile loop runs in this process.
- `GET /api/v1/missions/{id}/tasks/{task_id}/assignment-preview`: eligibility of every mission aircraft plus the recommendation, labelled a planning preview.

There is no route that commits, assigns or reaches an aircraft. There are no frontend changes in D2; the GCS panels come in D3/D6.

### Evidence

- `tests/unit/test_eligibility_assignment.py`: 52 tests. They cover eligibility cases 1–15 from the D2 brief, assignment cases 1–12, role derivation, hysteresis and serialisation.
- `tests/unit/test_integration_db_guard.py`: 6 tests. The integration fixture refuses `nidar_gcs_test`, the bench database and the production database.
- Rollback-only smoke test on `nidar_gcs_test` with synthetic aircraft and in-memory telemetry:
  - the delivery aircraft was excluded (`SEARCH_SENSOR_NOT_CONFIGURED`);
  - SYN-S1 was committed;
  - the second task went to SYN-S2 because SYN-S1 was committed (`AIRCRAFT_COMMITTED`);
  - a bypass assignment was refused by the 0004 index;
  - no rows remained.
- `tests/integration/test_orchestrator_assignment.py`: 11 tests covering preview without writes, commit and decisions, ownership history, ineligible / stale / cross-mission refusals, a busy aircraft, the index backstop, two concurrency races, a completed task, and the D1 lifecycle.
  - Run 2026-12-20 against `nidar_gcs_itest` (127.0.0.1:5432, PostGIS 3.6.2): **11 passed, three consecutive runs**.
  - Read-only fingerprints of the bench database and `nidar_gcs_test`, taken before and after the runs, were identical.

### Known limitations

- Remaining mission time is not part of eligibility yet (D3/D5).
- ~~Sector state is not moved by `commit` (D3).~~ The D3 orchestrator moves the sector in the same savepoint as the commit.
- Delivery is blocked until Stage F supplies kit mass and kit-loaded evidence.
- With the energy model uncalibrated, ground search eligibility is threshold-only, and it is labelled so.
- No real-hardware evidence of any kind.

## D3 — audit before integration (2026-12-20)

**1. Existing working integration**
- **Planning:** `auto_planner` partitions the area into one sector per mission scout, routes each one, and calls `search.auto_assign`.
- **`MissionManager.start`:** gated first by `require_execution_authorization(START_MISSION)`, which refuses in this build. It then runs preflight and READY → PRECHECK, uploads geofences and plans (one ASSIGNED sector per scout, from `startable_sectors`), and goes through ARMING → TAKEOFF → SEARCHING.
- **Sector evidence:** `search.mark_started` (IN_PROGRESS on confirmed start) and `search.sync_progress` (COMPLETED from fresh telemetry, assigned aircraft only).
- **Reassignment:** `sector_reassignment` proposes, assesses, executes and hands over. Ownership moves only after telemetry shows the replacement flying.
- **D1/D2:** both exist, but nothing calls them from the mission lifecycle.

**2. Missing integration**
- No task is created when a mission starts.
- Task state never follows sector evidence.
- D2 is not used for start-time or queued assignment.
- No reconciliation after restart, or after missed bus events.
- Survivor-dependent tasks are not created anywhere.

**3. State-transition rules in force**
- `MISSION_TRANSITIONS` via `MissionManager.transition` (the only writer of mission state).
- `SECTOR_TRANSITIONS` via `SearchSectorManager._transition` (no-op when unchanged).
- `TASK_TRANSITIONS` via `TaskService.transition`.
- `SECTOR_STATES_FOR_TASK` (D1).
- One held task per aircraft (D2, index 0004).

**4. Transaction and concurrency risks**
- `MissionManager.transition` emits bus events *before* the caller commits, and the bus drops events when its queue is full. A handler must not trust the event: it must re-read persisted state, and a periodic reconcile must cover lost events.
- `SearchSectorManager.assign` also writes in-memory fleet state and emits bus events. If a database savepoint rolls back, that in-memory pointer can be stale until restart or restore.
- Two reconcilers (a timer and an event) can run for one mission at once. Serialise them with a mission row lock.
- A takeover gives the replacement *two* sectors in one combined plan, which conflicts with the one-held-task rule (see 5B).

**5. The three coupling problems**
- **A. `task_dispatcher`** listens for `SURVIVOR_CONFIRMED`, which is emitted for detection-evidence confirmation *and* for `confirm_manually` (operator). The event carries no source.
- **B. `sector_reassignment`** auto-approves only in `mode=autonomous_sitl` with a SITL replacement. Otherwise every proposal waits for an operator. In addition, `_execute` calls the execution gate without catching its refusal.
- **C. `search.auto_assign`** draws from `fleet.scouts()` filtered by `is_commandable`, i.e. every connected scout, while `auto_planner` sized the partition from mission members. `search.assign` has no membership check. The reassignment candidate pool (`_scouts()`) is also fleet-wide.

**6. Files to modify**
- New: `app/services/orchestrator.py`.
- Modified:
  - `mission_manager.py` (start hook)
  - `search_manager.py` (membership)
  - `sector_reassignment.py` + `reassignment_store.py` (policy, gate refusal, membership)
  - `task_dispatcher.py` + `survivor_manager.py` (confirmation source)
  - `assignment.py` (plan owner as incumbent)
  - `decision_log.py` (kinds)
  - `core/config.py` (reassignment mode)
  - `container.py` (wiring)
  - `api/orchestrator.py` (live flag)

**7. Tests needed**
- The 14 cases in the D3 brief.
- Unit tests for the pure follow/mapping rules, the confirmation-source filter and the reassignment policy.
- Integration tests on `nidar_gcs_itest` for start → tasks, idempotency, cross-mission, sector following, rollback consistency, membership, ineligibility, ownership history, stale/duplicate events, concurrency, and survivors.

## D3 — live orchestrator integration (implemented 2026-12-20)

Code: `app/services/orchestrator.py` (`MissionOrchestrator`, policy
`D3-orchestrator-1`). It owns no state. Tasks change only through
`TaskService`, sectors only through `SearchSectorManager`, and aircraft are
chosen only by D2's `AssignmentService`. The mission state is changed only by
`MissionManager.transition`, which the orchestrator never calls.

### Flow

1. **Authorised start.** `MissionManager.start` checks the execution gate, then preflight, then moves DRAFT→READY→PRECHECK.
2. **`prepare_execution`.** It runs in the *same* transaction, before any geofence or plan upload, and holds the mission row lock (`FOR UPDATE`) plus a per-mission asyncio lock:
   - one SEARCH_SECTOR task per planned sector (UNASSIGNED / ASSIGNED / BLOCKED). An open task already present is counted, not duplicated (index `uq_mission_tasks_open_sector` is the backstop);
   - an unrouted sector gets a task that is BLOCKED "no route", and the sector is BLOCKED;
   - a sector that was BLOCKED in the plan gets a task that is BLOCKED with the sector's reason;
   - each waiting task goes to D2. See *Allocation*;
   - finally, any ASSIGNED sector that no task holds is released, so start can never upload a plan nobody owns;
   - one `MISSION_SCHEDULED` decision with the counts.
3. **Start continues.** It uploads exactly the sectors left ASSIGNED. If start fails at any later point, the whole transaction rolls back, tasks and decisions included. This is tested.
4. **`reconcile(mission_id)`.** It runs in its own transaction, from a 5 s loop and from bus hints. `SEARCH_SECTOR_UPDATED`, `MISSION_STATE_CHANGED`, `SECTOR_REASSIGNMENT_UPDATED` and `SURVIVOR_CONFIRMED` only mark the mission for a look; the bus handler never does the work. Each pass:
   - takes the mission row with `FOR UPDATE SKIP LOCKED`. If another workflow (e.g. a start) holds it, the pass is skipped and the next one retries;
   - locks the mission's sectors (ordered by id), then the open tasks;
   - on a terminal mission, cancels every open task and moves ASSIGNED / IN_PROGRESS / BLOCKED sectors to ABORTED, closing their open ownership row;
   - otherwise follows sector evidence, retries its own blocks, records survivor work and allocates waiting tasks. Retry, survivor work and allocation run only in PRECHECK, ARMING, TAKEOFF, SEARCHING, SURVIVOR_RESPONSE or DELIVERY; following continues while the mission is paused, in RTL or in an emergency;
   - re-syncs the in-memory "scout → sector" pointers from the database.

### Task ↔ sector rule (pure function `follow_sector`)

The sector is the evidence and the task follows it, never the reverse.

| Task | Sector evidence | Task moves to |
|---|---|---|
| ASSIGNED | IN_PROGRESS (same owner) | IN_PROGRESS (`TASK_STARTED`) |
| ASSIGNED / IN_PROGRESS | COMPLETED | via IN_PROGRESS → COMPLETED (`TASK_COMPLETED`) |
| held | UNASSIGNED (released) | REASSIGNED; the work is kept and re-allocated |
| any non-terminal | BLOCKED | BLOCKED |
| any non-terminal | ABORTED | CANCELLED |
| held / unheld | owned by *another* aircraft | **no transition** (remediation D-2): an owner change outside `record_handover` is reported `TASK_SECTOR_INCONSISTENT` once, never adopted |
| anything else (e.g. PENDING over a flying sector, IN_PROGRESS over ASSIGNED) | — | no transition; `MISSION_RECOVERY_REQUIRED` recorded **once** per task and cause |

An exhaustive unit test walks every (task state × sector state × owner)
combination. It checks that every step is legal under `TASK_TRANSITIONS` and
that, after a move, the task agrees with `SECTOR_STATES_FOR_TASK`.

### Allocation (D2, not re-implemented)

- Candidates are the mission's active members only: D2's `candidate_ids`. `SearchSectorManager.assign` and `auto_assign` now also refuse non-members, and the reassignment service skips them.
- Order: priority, then sector code, then id.
- `preview(incumbent=planned sector owner)`: hysteresis keeps the planner's owner unless a challenger is clearly better.
- Outcomes:
  - **Selected.** → ELIGIBILITY_CHECK → `commit` (locks the task then the aircraft, re-checks eligibility, assigns through the task service). The sector is then assigned to the winner, after releasing the old owner, in the **same savepoint**.
  - **Every candidate refused only for `AIRCRAFT_COMMITTED`.** The task waits in PENDING and the sector is UNASSIGNED. At start this is explained once with `ALLOCATION_BLOCKED` `ALL_AIRCRAFT_COMMITTED`; later passes write nothing until something changes.
  - **Any other blocker.** One `AIRCRAFT_REJECTED` per candidate, plus D2's `ALLOCATION_BLOCKED`. The task becomes BLOCKED (`NO_ELIGIBLE_AIRCRAFT: …`) and the sector BLOCKED (`[orchestrator] …`).
  - **Commit refused** (stale, eligibility changed, race). The task goes back to PENDING and the next pass judges it again from fresh evidence.
- **Retry.** Only blocks the orchestrator made, after `retry_cooldown_s` (30 s), through `TaskService`. The retry is counted, the limit is 3, and the sector is released. Once the limit is reached the task becomes FAILED (sector stays BLOCKED) and one `MISSION_RECOVERY_REQUIRED` is recorded. The operator's remaining actions are Abort and Recall.
- **No in-flight dispatch.** A task assigned during flight is an ownership record only; plans are uploaded solely by the start path. In-flight dispatch is D4.

### Couplings resolved

- **A — survivors.**
  - `SurvivorManager.transition` tags each confirmation `OPERATOR` or `DETECTION_EVIDENCE`.
  - `TaskDispatcher` ignores everything except `DETECTION_EVIDENCE`, and then also requires `survivor_evidence.detection_confirmed`. That check needs:
    - a persisted survivor in this mission, in CONFIRMED or PENDING_DELIVERY;
    - at least one accepted detection;
    - SURVIVOR_CONFIRMED timeline rows with no operator.
  - The orchestrator creates DELIVER_SURVIVOR_KIT tasks only under the same check, and holds them PENDING (`DELIVERY_ALLOCATION_NOT_IMPLEMENTED`; Stage F).
  - No real detection source exists, so no survivor work is created in practice.
- **B — reassignment.** `REASSIGNMENT__MODE` now defaults to `autonomous`:
  - a proposal is approved by policy only when every check PASSes;
  - any WARN, BLOCKED or FAIL blocks it (no operator prompt), with the work preserved;
  - an approved proposal still goes through the execution gate. In this build the gate refuses, and the proposal ends FAILED "execution not authorised" with ownership unchanged;
  - `autonomous_sitl` and `propose` are kept.
- **C — membership.** `auto_assign`, `assign` and reassignment candidates are limited to mission members; eligibility runs before ranking (D2).

### Transactions and recovery

- Every task step (task change + sector change + decisions) runs in its own savepoint. A failure rolls the step back as a whole and records `ALLOCATION_BLOCKED`/FAILED. For a task that was being followed, it records `MISSION_RECOVERY_REQUIRED` once.
- A handover adoption is a separate step from "release the failed owner", so a refused adoption leaves the truthful REASSIGNED, not a rollback to a lie.
- What one transaction cannot cover, and the recovery for it:
  - **Bus events** sent by `SearchSectorManager` inside a step that later rolls back. Consumers treat events as hints; the UI corrects on the next real update.
  - **In-memory fleet pointers.** Corrected from the database at the end of every pass.
  - **Reconcile vs. the progress monitor.** A deadlock aborts the pass as a whole; the next pass retries.
  - **Restarts.** The loop re-reads everything; "recovery required" is de-duplicated against the stored decisions.

### Decision kinds now emitted

`MISSION_SCHEDULED`, `TASK_CREATED`, `TASK_PRIORITISED`,
`AIRCRAFT_ELIGIBILITY_EVALUATED`, `AIRCRAFT_SELECTED`, `AIRCRAFT_REJECTED`,
`SECTOR_ASSIGNED`, `SECTOR_REASSIGNED`, `ALLOCATION_BLOCKED`, `TASK_STARTED`,
`TASK_COMPLETED`, `TASK_CANCELLED`, `TASK_BLOCKED`, `TASK_FAILED`,
`TASK_RETRIED`, `MISSION_RECOVERY_REQUIRED`, and `ORCHESTRATION_EVENT_IGNORED`
(a duplicate suppressed). These are written in the step's transaction, never
before it. `MISSION_PROGRESS_UPDATED` stays future.

### Evidence

- `tests/unit/test_orchestrator.py` (29):
  - the follow rule, including the exhaustive legality and agreement walk;
  - the loop's live flag and hints;
  - start ordering: gate → preflight → PRECHECK → orchestration → first upload, with no tasks when the gate or preflight refuses;
  - the dispatcher's confirmation filter;
  - the autonomous reassignment policy (PASS → gate refusal → FAILED; WARN → BLOCKED; propose waits; members only).
- `tests/integration/test_orchestrator_lifecycle.py` (25), on `nidar_gcs_itest`, 127.0.0.1:5432, PostGIS 3.6.2. These cover brief cases 1–12 and 14:
  - creation and idempotency;
  - cross-mission isolation;
  - start→progress→completion;
  - release→re-allocation;
  - invalid transitions;
  - rollback consistency (one step, and the whole start);
  - members only;
  - ineligibility, retry, failure and recovery;
  - a quiet queue;
  - handover history, and a busy replacement flagged;
  - stale and duplicate hints;
  - concurrent starts, missions and reconciles, plus a held mission row being skipped;
  - no survivor work without a valid record;
  - mission state never moved, and work cancelled on abort.
- **Result.** 36/36 (D2 + D3) on three consecutive runs.
- **Protected databases.** Read-only fingerprints of the bench database and `nidar_gcs_test` were identical before and after.
- **No survivor or detection rows were created**, synthetic or otherwise. The positive survivor path (a valid detection-confirmed survivor creates a task) is covered by logic review only.

### Known limitations (D3)

- A takeover that gives the replacement a second sector (the reassignment service's combined plan) cannot be represented under one-task-per-aircraft. It is flagged `HANDOVER_OWNER_COMMITTED` / recovery required. Multi-segment ownership is D4.
- No plan upload or dispatch in flight (D4). Delivery allocation is Stage F.
- The full execution path (start → tasks → upload) runs only in tests with a stubbed gate. In this build `require_execution_authorization` refuses, so in the running app the orchestrator creates nothing until execution is authorised.
- No real-hardware evidence of any kind.

> The D3 sections above describe the first implementation. The acceptance
> review (2026-12-20) found defects D-1 to D-4; the section below supersedes
> anything above that it contradicts.

## D3 — acceptance remediation (2026-12-20)

### D-1 — queueing decided by capable aircraft only

- Pure `assess_allocation(candidates, selected)` replaces `only_waiting`. Verdicts:
  - `ASSIGNABLE`;
  - `WAIT`: at least one candidate without a *structural* blocker;
  - `NO_CAPABLE_AIRCRAFT`;
  - `TASK_UNWORKABLE`: a task fact, e.g. `SEARCH_ROUTE_MISSING`.
- **Structural blockers** (`STRUCTURAL_CODES`):
  - missing search or delivery capability;
  - payload capacity or compatibility not configured, or too heavy;
  - not a member, or a member of another mission;
  - disabled, unregistered or identity-record mismatch;
  - not the recovery subject.
- **Everything else is temporary and means WAIT:** battery, link, stale or UNKNOWN telemetry, health, geofence, commitments, command in progress, unverified identity.
- **WAIT.** The task stays PENDING and the sector UNASSIGNED; no retry is counted and the task is never failed. A delivery-only aircraft can no longer turn a wait into a block.
  - One `ALLOCATION_BLOCKED` `WAITING_FOR_CAPABLE_AIRCRAFT` (with `capable` / `not_capable`) and one `AIRCRAFT_REJECTED` per candidate are written per *entry* into the wait. The check is de-duplicated against the persisted log since the task's last state change, so it holds across restarts.
- **Block and retry.** Only `NO_CAPABLE_AIRCRAFT: …` and `TASK_UNWORKABLE: …` blocks (and legacy `NO_ELIGIBLE_AIRCRAFT`) are retried, bounded at 3. They then become FAILED with one recovery record.

### D-2 — every ownership change goes through D2

- **`MissionOrchestrator.record_handover`** (used by `DbReassignmentStore.handover`). In one savepoint:
  1. task → REASSIGNED → ELIGIBILITY_CHECK;
  2. `AssignmentService.recommend_for` evaluates the replacement alone;
  3. `commit` (row locks, fresh re-check, one task per aircraft);
  4. `SearchSectorManager.transfer_ownership`: closes the old history row and opens the new one in the same flush;
  5. the task follows the coverage (IN_PROGRESS / COMPLETED);
  6. `SECTOR_REASSIGNED` is written.
  - A refusal rolls back all segments of the proposal. It persists `AIRCRAFT_REJECTED` plus `MISSION_RECOVERY_REQUIRED` `HANDOVER_REFUSED_*` (the replacement may already be flying) and raises `HandoverRefusedError`. The proposal then ends FAILED: "ownership NOT moved; recovery required".
- **`precheck_handover`** (read-only, own session): D2's verdict on the replacement *before any upload*. An unset check, a database outage or an exception means no execution.
- **Operator routes** `POST /sectors/{id}/assign` and `/release` call `assign_sector_by_request` / `release_sector_by_request`:
  - *Planning* (DRAFT/READY, no task): D2 `evaluate_for_sector` on the requested aircraft. `search.assign` closes the previous owner's row atomically. A repeat request is a no-op.
  - *Waiting task* (PENDING/REASSIGNED): D2 selects only the requested aircraft, or refuses.
  - *Held or flying work* is never moved by a request (`TASK_NOT_REQUESTABLE`); release is refused while a task exists (`ORCHESTRATION_OWNS_SECTOR`).
  - Refused while a start is executing or the mission is closed.
  - Refusals are committed as `AIRCRAFT_REJECTED`, then returned as 409 with the blockers.
- **`search.assign`.** Same owner → no new row. Different owner (only from ASSIGNED) → old row closed in the same flush. A non-SCOUT role is accepted only when `capability_verified_by="D2"`.
- **`auto_assign` and `clear_plan`** refuse while open tasks exist.

### D-3 — durable start protocol (`MissionManager.start`, `ExecutionJournal`)

- **Tables** (migration `0005_execution_journal`: applied to `nidar_gcs_test` only, 2026-12-20; **not** on the bench):
  - `mission_executions`: one per authorised start, with `run_token`. A partial unique index allows one PREPARED/DISPATCHING execution per mission.
  - `mission_execution_steps`: an outbox row per command, with the command's idempotency key, unique.
- **Order.**
  1. Lock the mission row and re-read it. Refuse if an execution is active (`EXECUTION_IN_PROGRESS`) or an earlier one is UNCERTAIN (`EXECUTION_UNCERTAIN`).
  2. Gate, preflight and PRECHECK.
  3. Orchestration (tasks through D2), then the execution is PREPARED.
  4. For each phase (fence, plans, arm, takeoff, start search, post-failure disarm):
     1. steps are written DISPATCHING;
     2. **commit**;
     3. send;
     4. outcomes are recorded (ACKNOWLEDGED / REJECTED / NOT_SENT / UNCERTAIN);
     5. **commit**.
  5. The mission advances only on persisted acknowledgements.
  6. `finish` (COMPLETED / STOPPED / FAILED, or UNCERTAIN if any step was) is committed before the result is returned.
- **If an outcome cannot be persisted:** rollback, `ExecutionStateUncertainError` (503). The steps stay DISPATCHING on record. Nothing claims a rollback happened on the aircraft. A transport error after transmission is UNCERTAIN, not "not sent".
- **Restart.** `journal.recover` turns DISPATCHING steps into UNCERTAIN and the execution into UNCERTAIN (or INTERRUPTED if nothing was sent), with one `MISSION_RECOVERY_REQUIRED` `EXECUTION_INTERRUPTED`. Nothing is resumed or re-sent. `reconcile_uncertain` then resolves steps from the command service's persisted `drone_commands` row with the same idempotency key.
- **Locks.** No database row lock is held across radio I/O: every checkpoint commits. The *logical* reservations stay in place for the whole operation: persisted task ownership (`uq_mission_tasks_one_held_per_drone`), the active-execution unique index, and the orchestrator skipping a mission with an active execution. That is how "do not release aircraft/task locks for long external operations" is implemented.
- **Ground stop** → `release_after_ground_stop` cancels the open tasks (`TASK_CANCELLED`) and frees the sectors and history rows.
- **The real gate is unchanged:** `require_execution_authorization` still refuses in the running app. These paths run only in tests, with a synthetic command service that has no link.

### D-4 — reassignment persistence

- `DbReassignmentStore.save` raises `PersistenceError` when there is no session or any write or commit fails. It no longer logs and continues.
- `_propose`: a proposal that is not persisted becomes FAILED with `PERSISTENCE_FAILED`. Nothing is approved or executed.
- `_execute`, in order:
  1. gate;
  2. D2 `handover_check`;
  3. **EXECUTING must be saved**, otherwise FAILED `PERSISTENCE_FAILED` and nothing is uploaded;
  4. upload;
  5. start.
- If AWAITING_HANDOVER cannot be saved after the aircraft started, this is logged as `PERSISTENCE_UNCERTAIN`; the command records hold the truth.
- Reject and re-evaluate restore the in-memory state when the save fails, and the 503 reaches the operator.
- `AIRCRAFT_UNAVAILABLE` now has a writer: a held task whose owner the reassignment tracker reports UNAVAILABLE / REASSIGNMENT_PENDING / REASSIGNED gets one `AIRCRAFT_UNAVAILABLE` and one `MISSION_RECOVERY_REQUIRED` `TASK_OWNER_UNAVAILABLE`. The work stays held.

### Reliability findings

| # | Finding | Status |
|---|---|---|
| 1 | Ground-stop left tasks holding aircraft | fixed (`release_after_ground_stop`) |
| 2 | `clear_plan` cascaded tasks away | fixed: `mission_tasks.sector_id` is `ON DELETE SET NULL` (model + migration 0005); the route cancels open tasks with history first; `clear_plan` refuses open tasks |
| 3 | Reassignment used a second eligibility engine | D2 is now authoritative (pre-upload `handover_check`, handover through `record_handover`); the geometric `assess` remains only as a feasibility filter |
| 4 | Unavailable owner left work IN_PROGRESS silently | reported once (`AIRCRAFT_UNAVAILABLE` + recovery); automatic move of flying work is D4 |
| 5 | One locked row stalled the loop | `SET LOCAL lock_timeout` (3 s) per reconcile; a timed-out step rolls back and is retried next pass |
| 6 | Failure records repeated every 5 s | allocation step failures carry the task id and are de-duplicated per task/step/cause (15 min window); recovery records once per task and cause |
| 7 | Temporary ineligibility became permanent | fixed (D-1) |
| 8 | Capability checks differed between D2 and `search.assign` | operator and orchestrator assignment use D2; planning `auto_assign` still uses the SCOUT role, but every planned owner is re-judged by D2 at start |
| 9 | Mid-transaction DB failure insufficiently tested | integration tests with a real SQL error and a lock timeout inside a step |

### Evidence

- **Unit.** `tests/unit/test_orchestrator.py`: 46 tests, all passing; 15 repeated runs green. Full unit suite: 1000 passed, with the 3 failures and 19 errors that were there before this work (bench-configuration and SITL-fixture tests).
- **Integration** on `nidar_gcs_itest` (127.0.0.1:5432, PostGIS 3.6.2): `test_orchestrator_assignment.py` (11), `test_orchestrator_lifecycle.py` (29) and `test_d3_remediation.py` (23). 63/63 on three consecutive runs.
- **Protected databases.** Bench and `nidar_gcs_test` fingerprints were identical before and after.

### Deferred to D4 (now addressed, see below)

- Plan upload or dispatch for work assigned in flight. *(D4: gated, journalled dispatch.)*
- Automatic move of flying work away from an unavailable owner. *(D4: release on confirmation.)*
- Multi-sector takeover: refused as `MULTI_SECTOR_HANDOVER_UNSUPPORTED` / `AIRCRAFT_COMMITTED`. *(D4: the orchestrator queues follow-on work; reassignment proposals are not used for orchestrated missions.)*
- Operator-driven reconciliation of an UNCERTAIN execution. Until then the mission needs Abort/Recall, and a new start is refused.
- An execution left DISPATCHING after an in-process persistence failure stays active until restart recovery. Fail-closed: the mission is not re-started or reconciled meanwhile.
- **Migration 0005 is on `nidar_gcs_test` only. Any other database (bench included, still at 0002) needs it, and 0003/0004, applied with approval before this code runs against it.**

## D4 — failure handling and reassignment (implemented 2026-12-20)

Built on the four approved decisions: an ordered task queue, release on confirmed loss, auto-rejoin for new work only, and battery prediction only when the energy model is calibrated. **No migration was needed.** `QUEUED` is a new value of the existing non-native enum column. Dispatch and recovery data live in the existing JSONB columns (`mission_tasks.evidence`, `search_sectors.attributes`) and in the 0005 journal.

### Flow after an aircraft is lost

1. **Detect.** The reassignment tracker confirms `UNAVAILABLE` (link lost ≥ 20 s, a failsafe mode, an unexpected landing, critical battery held ≥ 3 s, or an operator mark). `SUSPECTED_FAILURE` moves nothing.
2. **Release** (`_recover_lost_owners` → `_release_work`, one savepoint):
   - Every committed task of that aircraft (active **and** queued) goes to `REASSIGNED` through `TaskService`.
   - The sector is released, and its `search_assignments` row is closed with reason `lost: <drone> <trigger>`.
   - Progress is kept.
   - `attributes["recovery"]` records who lost it, why, when, the progress, and the remaining work from `remaining_work(alive=False)`: the leg in progress is re-flown (`resume_index`, `uncertain_leg`).
   - `attributes["released_by"]` lists the aircraft that lost it.
   - One `AIRCRAFT_UNAVAILABLE` decision (`TASK_RELEASED`) is written.
3. **Airspace hold** (`_airspace_clear`).
   - The work is not re-allocated until `SectorReassignmentService.airspace_check` → `failed_scout_clear` returns PASS: last seen on the ground, landing, returning, or an FS_GCS failsafe on a link that sends heartbeats.
   - Until then the task waits, with `ALLOCATION_BLOCKED` and `MISSION_RECOVERY_REQUIRED` `AIRSPACE_NOT_CLEAR` written once each.
   - A missing or failing evidence source is never treated as clear.
   - Clearance is recorded once on the sector (`RECOVERY_INITIATED` `AIRSPACE_CLEAR`).
4. **Select** (D2, unchanged ranking engine plus free-first).
   - The allocator calls `preview(..., allow_follow_on=True)` while the mission flies.
   - D2 refuses the aircraft that lost the work: `PREVIOUS_OWNER_RELEASED`, structural, so if it is the only capable aircraft the task blocks, retries up to the limit, then FAILS with a recovery record.
5. **Commit.**
   - A free aircraft gets `ASSIGNED`.
   - An aircraft flying its own search gets `QUEUED` (follow-on), when D2 allows it.
   - Either way, while the mission flies the task gets `evidence["dispatch"] = REQUIRED`.
6. **Dispatch** (`dispatch_pending`, called by the loop after each reconcile, only in `SEARCHING`).
   - Per aircraft, one plan: the rest of its active sector (resuming at its current target), then each committed follow-on sector from its resume point, with segments recorded.
   - Sent only through `MissionManager.dispatch_task_plan`:
     1. the execution gate (raises: nothing recorded, nothing sent);
     2. a journal execution (`evidence.kind = "DISPATCH"`);
     3. the tasks marked `SENDING` in the same durable checkpoint;
     4. UPLOAD, then ARM + TAKEOFF if on the ground, then START.
   - Every phase follows the D3 durable protocol.
   - Outcomes:
     - Refused before anything flew (gate, journal, upload refused, arm failed and undone) → task `BLOCKED` `DISPATCH_FAILED: …`, sector released. Retried after the cooldown, bounded by the retry limit.
     - Takeoff or start not confirmed → `INCOMPLETE`, recovery required.
     - Unknown outcome → `UNCERTAIN`, recovery required.
     - No system principal → refused.
7. **Verify** (`_verify_dispatches`). See "Durable dispatch" below.
   - `ACKNOWLEDGED` becomes `VERIFIED` only when telemetry that arrived *after the acknowledgement* shows progress with the plan's length, in PLAN mode, with the link up, and the marker matches the journal.
   - The segments are then written to each sector's `plan_segment` (so `sync_progress` maps progress per sector), and a newly assigned sector is started.
   - Not seen within `handover_timeout_s` (60 s) *of the acknowledgement* → `TIMED_OUT` plus `DISPATCH_NOT_VERIFIED` recovery.
8. **Promote** (`_promote_queued`), only on evidence:
   - plan not yet sent (`REQUIRED`): promoted to `ASSIGNED` once the owner holds nothing else; the dispatch then sends it on its own;
   - combined plan `VERIFIED`: promoted and started only when telemetry after the acknowledgement shows the aircraft inside this sector's segment (`current ≥ segment.start`). If the active task ended some other way (released, blocked) the work stays `QUEUED` until the aircraft gets there;
   - being sent, or an outcome needing recovery: stays `QUEUED`.

### Durable dispatch (D4 acceptance remediation, 2026-12-20)

Everything verification needs is persisted; nothing is kept in memory.

| Fact | Where it is stored | When |
|---|---|---|
| Plan fingerprint (SHA-256 of the ordered waypoints) and length | journal execution `evidence` **and** the task's dispatch marker | before the first command (same commit as the journal intent) |
| Journal execution id | dispatch marker | same commit |
| `acknowledged_at` | dispatch marker, state `ACKNOWLEDGED` | after START is acknowledged, **in the same commit as the journal's `COMPLETED`** (`dispatch_task_plan(on_started=…)`) |

Marker states: `REQUIRED → SENDING → ACKNOWLEDGED → VERIFIED | TIMED_OUT`, plus `FAILED` (nothing flew; retried), `INCOMPLETE` and `UNCERTAIN` (recovery). `SENT` is a legacy value, resolved like `SENDING`.

- **Plan identity (fixes D-1).** Progress counts only if its `wall_at` (arrival time) is after `acknowledged_at`. The aircraft accepted the new plan before START was acknowledged, so a report of the old plan that arrives during the upload can never count. Verification also needs the journal execution to be `COMPLETED` with the same fingerprint and length; a mismatch is `UNCERTAIN`.
- **Timeout (fixes D-2).** It runs from `acknowledged_at`, so a launch (arm, take-off) of any length is never timed out early.
- **Restart (fixes D-3, W-3).** A new process verifies from the persisted marker and journal. A `SENDING` marker whose execution is no longer active is resolved from the journal and never re-sent:

  | Journal state | Marker becomes |
  |---|---|
  | `COMPLETED` | `ACKNOWLEDGED`, at the START step's acknowledgement time |
  | `INTERRUPTED` (nothing sent) | `FAILED`, retried |
  | `STOPPED` / `FAILED` | `FAILED` or `INCOMPLETE`, by the last phase sent |
  | anything else, or no record | `UNCERTAIN`, recovery |

- **Scope of an unknown outcome (W-2).** An `UNCERTAIN` dispatch blocks further dispatches to *that aircraft* only. An uncertain mission start still blocks everything. Restart recovery now says "in-flight dispatch to X was interrupted" and names the aircraft.
- **Operator request (fixes D-6).** `assign_sector_by_request` applies the same airspace hold as automatic allocation and refuses with `AIRSPACE_NOT_CLEAR`.
- **Battery hand-off (fixes D-5).** Releases the aircraft's queued work along with its active task.

### Other D4 rules

| Rule | Where |
|---|---|
| D2 judges tracker availability: out of service FAIL; `RECOVERED`, `SUSPECTED_FAILURE` and `DEGRADED` UNKNOWN | `eligibility._check_availability` |
| Follow-on only in flight; exactly one held search task in the same mission; queue below `max_queued_per_aircraft` (1) | `eligibility.commitment_status` |
| Follow-on needs a **calibrated** estimate of the whole queue (committed route + transit + task + return), otherwise UNKNOWN `ENERGY_MODEL_UNCALIBRATED`. Time for the whole queue against the mission time left; unknown means UNKNOWN | `eligibility._check_battery`, `_check_queue_time` |
| The commit re-checks queue capacity under the aircraft row lock; it writes `QUEUED` or `ASSIGNED` | `AssignmentService.commit` |
| Free aircraft rank first (key `[busy, role_fit, distance…, battery…, drone_id]`) | `assignment.rank_key` |
| Auto-rejoin: `RECOVERED` → `AVAILABLE` after a second `recovery_stable_s` of continuous health (`reassignment.auto_rejoin`, default true). Old work is never given back | `ScoutTracker.update` |
| Battery hand-off only on a calibrated FAIL from `predict_endurance` (remaining route from position to home). The remainder is released with `alive=True` (no leg re-flown). **No RTL is sent**: the aircraft returns on its own battery failsafe or a Recall, and its work waits for the airspace hold. Uncalibrated or missing data is UNKNOWN: no action | `_watch_endurance` |
| Conflict alarm: a released aircraft seen airborne in PLAN while its old work is committed elsewhere, before any new plan of its own was verified → `LOST_AIRCRAFT_ON_OLD_PLAN`, once per task, nothing commanded | `_watch_lost_aircraft` |
| Orchestrated missions get no reassignment *proposals*; the tracker keeps running | `SectorReassignmentService._propose` + `DbReassignmentStore.orchestrated` |

### Behaviour changes from D3 (approved D4 decisions)

- An unavailable owner's work is now released, not held. The D3 test was renamed `test_unavailable_owner_releases_the_work_once` and updated to the new decision.
- `RECOVERED` returns to `AVAILABLE` by itself after the stable period. `test_recovery_needs_stable_health_and_an_explicit_decision` now runs with `auto_rejoin=False`.
- The policy versions are now `D4-eligibility-1`, `D4-assignment-1` and `D4-orchestrator-2` (`-2` after the durable-dispatch remediation).

### Evidence (D4)

- **Unit.**
  - `tests/unit/test_d4_rules.py`: 23 pure tests covering the queue, availability, released owners, the queued follow rule and battery prediction.
  - Two new tracker tests.
  - Full unit suite: 1031 passed, with the same 3 failures and 19 errors as before (bench configuration, planning geometry, SITL fixtures).
- **Integration** on `nidar_gcs_itest`: `tests/integration/test_d4_failure_handling.py`, 14 tests:
  - release with history and resume point;
  - the airspace hold;
  - a failing evidence source;
  - a rejoined aircraft refused its old work;
  - the **production gate refusal** (nothing sent, no execution row, retries bounded to FAILED);
  - journalled dispatch with telemetry verification through to completion;
  - the dispatch timeout;
  - upload refused;
  - uncalibrated never queues;
  - a calibrated queue with a combined plan, promotion and completion;
  - loss of a queue owner;
  - the conflict alarm;
  - battery hand-off, uncalibrated and calibrated.

  All D2, D3 and D4 suites: 77/77 on two consecutive runs.

  Remediation adds 10 tests (24 in the D4 file):
  - an old plan's report during the upload is ignored (D-1);
  - a slow launch is timed from the acknowledgement (D-2);
  - a restart after the acknowledgement still verifies, with nothing re-sent (D-3);
  - a `SENDING` marker is resolved from a completed journal;
  - a crash mid-dispatch is `UNCERTAIN`, never cleared by telemetry, and blocks only that aircraft;
  - concurrent dispatchers send once;
  - a failed acknowledgement + `COMPLETED` commit is `UNCERTAIN`, never acknowledged;
  - a released active task does not start the queued work (D-4);
  - a battery hand-off releases the queue (D-5);
  - an operator request waits for the airspace hold (D-6).

  The queue-owner-loss test now asserts that both tasks are released, once each. Against the pre-remediation orchestrator, 9 of the new tests fail.
- **Protected databases.** Bench and `nidar_gcs_test` fingerprints were identical before and after.

### Stage E4: re-look tasks

The orchestrator also creates and follows `VERIFY_DETECTION` tasks: one per survivor still `VALIDATING`, allocated through D2 (an aircraft that has not sighted the survivor is preferred), and flown only through the gated D4 dispatch, inside the mission fence. A failed re-look is retried through the task service, and the survivor is recorded LOST after the last attempt. A re-look never confirms a survivor. See `docs/STAGE_E_E0_AUDIT.md`, section E4.

### Known limitations (D4)

- **In this build every dispatch is refused by the execution gate.** Recovered work is therefore re-allocated, blocked as `DISPATCH_FAILED`, retried three times and then FAILED with a recovery record. The send, verify and promote path has only been exercised with the synthetic command stand-in.
- The energy model is uncalibrated, so there is no follow-on queueing and no proactive battery hand-off in practice. Only free aircraft on the ground can take recovered work (threshold check), plus the critical-battery tracker condition.
- Dispatch covers search sectors only, in `SEARCHING`. Survivor and delivery work is Stages E and F.
- Plan identity rests on arrival-after-acknowledgement, plan length and the journal fingerprint. The plan is **not read back** from the aircraft: that needs a mission download, and none was added (no new MAVLink exchange). There is no "low starting index" check either, because after a restart progress has legitimately moved on.
- `INCOMPLETE`, `UNCERTAIN` and `TIMED_OUT` dispatches need Abort/Recall. There is no automatic reconciliation.

### D4 review warnings (register)

These warnings were raised in the D4 acceptance review and kept open at acceptance. Until the Stage E audit they were recorded only in the review conversation; this is now their home. Status as of the post-Stage-E remediation (2026-12-20):

| Warning | Meaning | Status |
|---|---|---|
| W-1 | The progress record can go backwards when the leg in progress is re-flown (`search_manager.py`) | Open. Over-coverage only, not unsafe |
| W-4 | Airspace clearance was weaker than authoritative evidence: LANDING, RETURNING or a GCS failsafe passed at once, and the clearance was latched forever | **Remediated (R-3).** An expected exit now clears only after the time it needs since last contact, at deliberately slow rates plus a margin (`ReassignmentConfig.clearance_*`). Observed on the ground clears at once; an unknown altitude, home or contact time never clears. A recorded clearance is withdrawn (decision `AIRSPACE_CLEARANCE_WITHDRAWN`) when the aircraft is heard from after it and no longer shows clear. The legacy proposal path re-assesses a proposal held only by a timed wait |
| W-5 | The lost-aircraft conflict alarm is raised per task, not per aircraft (`_watch_lost_aircraft`) | Open. Duplicate alarms only |
| W-6 | A repeated airspace wait on the same task is not recorded again (`_recovery_once` without `since`) | Open |
| W-7 | Dispatch runs inline in the background loop, so a slow upload delays every mission's pass | **Remediated (M-2).** Each mission's dispatch runs as its own background task; the loop goes on with other missions and skips only a mission whose dispatch is still running. A dispatch failure counts toward the R-2 failure streak. On stop the task is cancelled; an interrupted send is recorded UNCERTAIN by restart recovery |
| W-8 | The mission-time check covers follow-on work only | Open |
| W-9 | No test that free aircraft rank first; auto-rejoin "healthy" means link + identity + no fault code, not the autopilot's own health report | **Auto-rejoin part remediated (M-6).** Automatic rejoin now also needs a fresh autopilot health report (gyro, accelerometer, compass calibration, local and global position, home) good for the whole `recovery_stable_s`; no report or a bad one keeps the aircraft RECOVERED. An operator can still return it by hand. The free-aircraft ranking test is still open |

### Post-audit remediation (2026-12-20)

- **R-2, loop isolation.** `_loop` now passes each mission separately (`_pass_one`). An unexpected error in one mission no longer stops loss handling, re-looks or dispatch for the others. The failing mission sends nothing new that pass. A durable `MISSION_RECOVERY_REQUIRED` decision (`ORCHESTRATION_PASS_FAILED`) tells the operator once per failure streak that its automatic handling is not running. Test: `test_the_background_loop_isolates_a_failing_mission`, which drives the real loop.
- **R-3:** see W-4 above. Tests: `test_a_recorded_clearance_is_withdrawn_on_newer_contact_only` (integration) and the timed-clearance and re-assessment unit tests.
- **R-5, simulator suites.** `test_sector_reassignment.py` and `test_ardupilot_fleet_sim.py` run again. The production SITL gates are unchanged; in these tests they are narrowed to exactly the in-process simulators (`tests/mavlink_sim.allow_only_these_simulators`). The D3 handover check is stubbed to approve, and every call is recorded and asserted.
- Still open from the audit: the bench database is at 0002 (see `docs/BENCH_MIGRATION_0003_0005_RUNBOOK.md`).

### MEDIUM remediation (2026-12-21)

- **M-1, availability across restarts.** On start the reassignment service restores each aircraft's last recorded availability from the timeline (`DbReassignmentStore.last_availability`). An out-of-service aircraft comes back UNAVAILABLE and a RECOVERED one stays RECOVERED, so neither returns to work without fresh evidence. Other states start from fresh evidence as before. An unreadable history is unknown (None): trackers start as before and the error is logged. Tests: `tests/integration/test_m1_availability_restore.py` and the restore unit tests.
- **M-2:** see W-7. Test: `test_a_slow_dispatch_holds_up_only_its_own_mission`.
- **M-3, plan readback.** After the start command on the dispatch path, the plan is downloaded from the aircraft and compared with what was uploaded (`verify_mission_on_aircraft`, ArduPilot adapter). A plan that differs, a timeout or no verified plan marks the dispatch UNCERTAIN: it is never VERIFIED, and the operator must resolve it. The PX4 adapter reports `NOT_SUPPORTED`, which also counts as unverified. The one-click start path does the same for each scout after its START: a scout whose plan does not read back as sent is not counted as searching, the start is recorded UNCERTAIN (so further dispatch waits for the operator), and if no scout's plan is confirmed the mission is held in TAKEOFF.
- **M-4, end of work.** Every orchestrated plan, on both the start path and the dispatch path, ends with a return to launch. An aircraft whose re-look or sector fails or completes is never left without a next command. `MissionProgress.total` counts waypoints only, so the added item does not change verification.
- **M-6:** see W-9.
- **Evidence panel check** (synthetic, `nidar_gcs_itest` only): passed after a fix to the survivor detail API, which had returned each detection's track, status and camera as null. See `docs/STAGE_E_SUMMARY.md`, open item 5.
- **Intermittent failures.** Two causes, both from the Windows clock tick (about 1–16 ms in Python): progress telemetry stamped in the same tick as the acknowledgement was correctly refused as "not after", and timeline entries from one tick were ordered by their random id. Fix: `app/core/event_clock.event_time()` is a strictly increasing UTC clock used for event, audit, command-transition and delivery-event times, and the test flight waits for the next clock tick. Unit test: `tests/unit/test_event_clock.py`.

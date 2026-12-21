# Stage D — Phase D0 repository audit

Date: 2026-12-20. Scope: the backend services, models and GCS screens that the
autonomous mission orchestrator (Stage D) would build on. Read-only audit. Nothing
in this phase changed code, configuration, databases or aircraft state.

Evidence classes used below: **DESIGNED** (written down only), **IMPLEMENTED +
SOFTWARE TESTED** (code with passing unit tests), **DEMONSTRATED ON REAL
HARDWARE** (not claimed for anything in this document).

## 1. Baseline before any Stage D change

| Check | Result |
|---|---|
| Backend unit suite (`tests/unit`, links off, no `TEST_DATABASE_URL`) | 830 passed, 3 failed, 19 errors, 128 s |
| Frontend `tsc --noEmit` | clean |
| Frontend `node --test` | 115 / 115 pass |
| Working tree | 128 changed or untracked entries, nothing committed |

The 3 failures and 19 errors are the known set that existed before Stage D:
`test_hardware_setup` (1), `test_planning_contracts` collinear cases (2),
`test_planning_geometry` collection error (1), and fixture errors in
`test_ardupilot_fleet_sim` (8), `test_end_to_end_autonomy_sim` (1) and
`test_sector_reassignment` (9). Stage D must not add to this list. It must also
not "fix" any of these by weakening a test.

## 2. Component audit

| Component | Current behaviour | Reusable? | Missing functionality | Required change |
|---|---|---|---|---|
| `core/enums.py` `MissionState` + `MISSION_TRANSITIONS` | 16 states; the only mission state machine. SEARCHING → SURVIVOR_RESPONSE → DELIVERY → RTL → COMPLETED, plus PAUSED / ABORTING / FAILED / EMERGENCY | **Yes, unchanged** | Nothing the orchestrator needs. Task progress is task-level, not mission-level | None. The orchestrator reads mission state and asks `MissionManager.transition` for changes. No new mission states |
| `core/enums.py` `SectorState` | UNASSIGNED / ASSIGNED / IN_PROGRESS / COMPLETED / BLOCKED / ABORTED with transitions | Yes | No PENDING, ELIGIBILITY_CHECK, FAILED, CANCELLED or REASSIGNED; it only describes search sectors | Keep it as the sector *coverage* state. The new task state lives on the task row, and a single mapping function keeps the two consistent (see §5.2) |
| `services/mission_manager.py` | Authoritative `transition()` (validate, persist, `MISSION_STATE_CHANGED` event). `start()` is fail-closed behind `require_execution_authorization(START_MISSION)`. `pause`, `abort`, `rtl_all`. `restore_active()` rebuilds context after a restart | **Yes** | No hook for an orchestrator tick; nothing schedules tasks after SEARCHING begins | Orchestrator subscribes to `MISSION_STATE_CHANGED` and calls back into `transition()`. No change to `start()` or the gate |
| `services/execution_authorization.py` | Fail-closed gate over ARM, TAKEOFF, RESUME_MISSION, UPLOAD/START/CLEAR_MISSION, GOTO, UPLOAD/CLEAR_GEOFENCE, RELEASE_PAYLOAD | **Yes, must not change** | — | None. Every orchestrator action that would reach an aircraft goes through the existing service that calls this gate |
| `services/auto_planner.py` (Stage C1) | Partitions the area, routes each sector, assigns scouts, writes decisions (SECTORS_PARTITIONED, ROUTE_GENERATED, SECTOR_ASSIGNED, ALLOCATION_BLOCKED) | Yes | Assignment is a one-shot step at plan time; no eligibility record per aircraft; candidate set is "scouts in the mission" | Its assignment step calls the new eligibility + assignment engine instead of its own selection, so plan-time and run-time assignment use one rule |
| `services/search_manager.py` | Sector CRUD, `generate_waypoints` (with the 1 cm inset, `sweep_points`), `assign` (checks `role is SCOUT` only), `auto_assign` (least-load greedy over `fleet.scouts()` filtered by `is_commandable`), `release`, `sync_progress` (fresh telemetry only), `upload_and_start` (gated) | Mostly | **`assign` and `auto_assign` do not check mission membership**: they can pick any fleet scout. Selection is role-based, not capability-based. No stable tie-break or hysteresis documented | Route geometry kept as is (inset fix untouched). Assignment moves to the new engine; `assign` gains a mission-membership check. `auto_assign` becomes a thin call into the engine |
| `services/sector_reassignment.py` + `scout_availability.py` + `reassignment_store.py` | Debounced loss detection; `assess()` runs MISSION_PHASE, ROLE, AVAILABILITY, LINK, IDENTITY, MISSION_STATE, COMMAND_LINK, MISSION_TIME, BATTERY, GEOFENCE, OVERLAP; deterministic candidate order; proposals persisted in `sector_reassignments`. Approval needs an operator unless `mode=autonomous_sitl`, the replacement is SITL and every check PASSes | **Checks: yes. Approval flow: needs redesign** | ROLE check hard-codes SCOUT. Operator approval is the default path, which conflicts with one-click autonomy. Decisions go to its own table, not the decision log | Feasibility checks become eligibility rules (shared, not copied). Approval: see §5.4. Each proposal outcome also writes a decision (SECTOR_REASSIGNED / TASK_BLOCKED / MISSION_RECOVERY_REQUIRED) |
| `services/task_dispatcher.py` | Listens for `SURVIVOR_CONFIRMED` (auto- or manually confirmed); picks from `fleet.available_delivery_drones()` by distance then battery margin; `auto_dispatch` off by default; gated | Partly | Decisions only in memory (`self._decisions`), lost on restart. Candidate pool chosen by role | Stage F. For Stage D: define the `DELIVER_SURVIVOR_KIT` task interface and route its selection through the same engine. Do not enable dispatch |
| `services/delivery_manager.py` | Task lifecycle (create / assign / dispatch / release / confirm / fail / cancel), `evaluate_safety`, arrival monitor, `restore_monitors`; dispatch gated with GOTO | Yes, as Stage F backend | No link to a generic task row | Stage D only references it: a `DELIVER_SURVIVOR_KIT` task points at `delivery_task_id`. No behaviour change |
| `services/survivor_manager.py` | Ingest detections, de-duplicate, auto-confirm on evidence (single high-confidence, accurately located frame only if enabled, or N independent sightings); `confirm_manually`, `reject`, `mark_duplicate` | Yes, as Stage E backend | — | Stage D creates a `VERIFY_DETECTION` task interface only. The autonomous path must not route through `confirm_manually`; the UI must not add a confirm button to execution screens |
| `services/preflight.py` | Checks produce PASS / FAIL / UNKNOWN / WARN results with evidence; `ready` only when no FAIL or UNKNOWN blockers | **Yes, as the pattern** | Mission-level only | Eligibility reuses the same result shape and the same rule that UNKNOWN blocks |
| `services/fleet_manager.py` + `drone/state.py` | Registry sync from config (`role`, `payload_capacity_g`); runtime `DroneState` with timed telemetry values; `scouts()`, `delivery_drones()`, `drones_for_mission()`; `battery_percent()` may be None | Yes | No capability model. `scouts()` is fleet-wide, not mission-scoped | Eligibility reads `DroneState` + config. Candidates always come from `drones_for_mission()` / `mission_drones` |
| `core/config.py` `DroneConfig` | `extra="forbid"`; capability evidence is only `role` (SCOUT / DELIVERY / RELAY / UNKNOWN) and `payload_capacity_g` | Partly | No camera, payload-release or endurance field | Decision needed (§6.2). Fleet YAML files are not edited in Stage D |
| `services/decision_log.py` + `GET /missions/{id}/decisions` | `DecisionKind` (4 emitted, others in `FUTURE_KINDS`), `Outcome` APPLIED / BLOCKED / REJECTED / FAILED, `Provenance` LIVE / TEST; stored as `DECISION` rows in `mission_events` | **Yes** | The 14 Stage D kinds | Add the kinds listed in the brief. No new table: `mission_events` already has the `(mission_id, occurred_at)` index |
| `services/event_service.py` / `models/event.py` | Append-only timeline; joins the caller's transaction when given a session | Yes | — | None |
| `models` (`Mission`, `MissionDroneAssignment`, `SearchSector`, `SearchAssignment`, `Waypoint`, `Drone`, `DeliveryTask`) | Mission membership with `assigned_role` and `released_at`; sector ownership `assigned_drone_uuid`; assignment history rows | Yes | No generic task entity; no record of why an aircraft was rejected | New `mission_tasks` table (migration 0003) and decisions in the log. See §5.1 |
| Alembic (0001, 0002) | 0002 adds `sector_reassignments`; applied to `nidar_gcs_test`, **not** to the bench DB | Yes | — | 0003 for `mission_tasks`, applied to `nidar_gcs_test` only, after approval |
| `container.py` startup | `_restore_live_context`: missions, search assignments, delivery monitors | Yes | Orchestrator not wired | Register the orchestrator; restore it last; never resume an action blindly after a restart |
| GCS: Overview, Planning, Fleet, Live Ops, MissionSetup decision panel | Read-only plan review, sector table, decision log (outcome tones from `decisionTone`), map with per-sector paths | Yes | No task list, no per-aircraft eligibility view, no progress breakdown | Read-only panels backed by new GET endpoints. Nothing that assigns, confirms or triggers |
| `tests/integration/conftest.py` | `engine` fixture runs `drop_all` + `create_all` on `TEST_DATABASE_URL` | Yes, with care | — | **Pointed at `nidar_gcs_test` it would erase `uitest_admin`, the synthetic mission and the Alembic marker.** Decision needed (§6.1) |

## 3. Duplicate logic and coupling

1. **Three aircraft selectors.** `search_manager.auto_assign` (least-load greedy), `sector_reassignment` (feasibility then a deterministic order) and `task_dispatcher` (distance, then battery margin) each pick aircraft their own way. Each one hard-codes the candidate pool by role.
2. **Battery and freshness rules are written twice.** `sector_reassignment` and `delivery_manager.evaluate_safety` each check them. Both treat missing data as blocking, which is correct, but the thresholds live in two places.
3. **Two decision records.** The reassignment store keeps its own reasons, and the dispatcher keeps decisions in memory. Neither writes to the decision log the GCS shows.
4. **Approval is tied to execution.** In `sector_reassignment`, "approved" leads straight to a plan upload. An autonomous decision cannot be recorded without also trying to execute it.

## 4. Risks

| Risk | Impact | Mitigation in the design |
|---|---|---|
| Missing mission-membership check in `search_manager.assign` / `auto_assign` | An aircraft that is not in the mission could be given a sector | The engine only considers `mission_drones` rows with `released_at IS NULL`; a regression test covers this |
| Task state and sector state drift apart | The GCS shows conflicting status | One mapping function, both writes in one transaction, a consistency test |
| Integration fixture wipes `nidar_gcs_test` | UI test environment lost | Decision §6.1 before any integration run |
| Role names used as capability | Delivery chosen because of a label | Eligibility records *where* each capability came from; a role counts only as declared evidence and is labelled that way |
| UNKNOWN telemetry treated as acceptable | Unsafe selection | UNKNOWN is a blocker, never a pass; tests for None battery, stale position and missing identity |
| Orchestrator accidentally reaches an aircraft | Safety | No new command path. Every action goes through existing gated services; tests assert the gate refuses; `ENABLE_DRONE_CONNECTIONS=false` |
| Restart in the middle of a task | Duplicate or blind actions | Restore marks running work INTERRUPTED, then MISSION_RECOVERY_REQUIRED; nothing resumes automatically |

## 5. Proposed architecture (DESIGNED)

### 5.1 Task model (D1)
- New table `mission_tasks`. Columns: id, mission_id, task_type (SEARCH_SECTOR / VERIFY_DETECTION / DELIVER_SURVIVOR_KIT / RECOVER_AIRCRAFT / REASSIGN_TASK), state (the 9 states in the brief), priority, sector_id / survivor_id / delivery_task_id (nullable FKs), assigned_drone_uuid, attempt, blocked_reason, created_at / updated_at, and a JSONB `evidence` column.
- Indexes: `(mission_id, state)` and a partial unique index so a sector has at most one active task.
- The task state machine is a transition table in `enums.py`, alongside the others, with the same validate-then-persist rule.
- The mission state machine is untouched. The task model sits underneath it, it is not a second mission state machine.

### 5.2 Sector coordination
- A SEARCH_SECTOR task owns one `SearchSector`.
- `SearchSector.state` keeps meaning coverage. `mission_tasks.state` means assignment lifecycle.
- One function maps between the two, and it runs in the same transaction for both writes. For example, task IN_PROGRESS ↔ sector IN_PROGRESS; task REASSIGNED → sector ASSIGNED to the new aircraft.
- Route generation, including the 1 cm inset in `sweep_points`, is not touched.

### 5.3 Eligibility and assignment (D2)
- `evaluate_eligibility(task, drone_state, config, now) -> AircraftEligibility{eligible, reasons, blockers, evidence, evaluated_at}`.
- Each rule reuses the preflight result shape (PASS / FAIL / UNKNOWN / WARN). Rules: mission membership, link freshness, identity verified, airborne/ground state for the task type, battery (None → UNKNOWN → blocker), task capability, geofence, and existing load.
- The assignment engine is a pure function: (tasks, eligibilities, current assignments) → assignments.
  - Score: remaining work and distance.
  - Stable tie-break: priority, then score, then `drone_id`.
  - Hysteresis: keep the current owner unless the alternative is better by a configured margin.
- Dynamic roles come from the capabilities an aircraft has evidence for: SEARCH, DELIVERY or SEARCH_AND_DELIVERY. Nothing is keyed on `drone_id` or on a name.

### 5.4 Reassignment redesign (D4)
- Split *deciding* from *executing*.
- The orchestrator accepts a proposal on its own when every check is PASS. It records the decision (SECTOR_REASSIGNED, with evidence) and moves task ownership in the database.
- The execution step then goes through the existing gated command service.
  - With the gate closed, which is the case today everywhere outside SITL, the upload is refused. The task becomes BLOCKED with reason "execution not authorised", and MISSION_RECOVERY_REQUIRED is recorded.
- A WARN result blocks the reassignment. It does not ask an operator: no operator-confirmation tasks.
- The existing `propose` and `autonomous_sitl` modes stay as they are for non-orchestrated missions. Nothing is removed.

### 5.5 Orchestration and progress (D3, D5)
- An event-driven orchestrator with a periodic tick that only runs while the mission is in an active state.
- On each event it re-evaluates eligibility, creates or prioritises tasks, assigns them, and writes the decisions.
- The progress evaluator reports coverage as:
  - completed sector area ÷ total planned sector area;
  - routed-waypoint progress from fresh telemetry only.
- Survivor and delivery counts come only from stored records; the evaluator never fills them in.
- Each denominator is documented, and progress is shown as UNKNOWN when its data is stale.

### 5.6 API and GCS (D6)
- GET-only endpoints:
  - `/missions/{id}/tasks`
  - `/missions/{id}/eligibility`
  - `/missions/{id}/progress`
- Read-only panels in Overview, Planning, Fleet, Live Ops and Decisions.
- No new POST route that can assign, approve, confirm or trigger anything.

### 5.7 Tests (D7)
- Unit tests for the rules, the engine (determinism, tie-break, hysteresis, UNKNOWN handling), the task transitions and the state mapping.
- Scenarios A–H run on synthetic aircraft through an in-process fake fleet. No SITL and no sockets.
- Integration tests only after decision §6.1.

## 6. Decisions needed before D1 code

1. **Integration-test database.** The fixture drops and re-creates every table. Options:
   - (a) A separate throwaway database, e.g. `nidar_gcs_itest`, on the same local server. **Recommended:** fully isolated, and `nidar_gcs_test` is kept.
   - (b) A schema inside `nidar_gcs_test`. Riskier, because `drop_all` resolves tables through `search_path`.
   - (c) Accept wiping `nidar_gcs_test` and re-seeding it.
2. **Capability evidence.** Options:
   - (a) Use the configured `role` and `payload_capacity_g` as declared evidence, labelled `source=configured_role`. Combine with live evidence (telemetry, identity, a camera stream configured for that aircraft). No config changes. **Recommended.**
   - (b) Also add an optional `capabilities` field to `DroneConfig` (default empty, so existing YAML still loads unchanged).
3. **Migration 0003** (`mission_tasks`): approval to apply it to `nidar_gcs_test` only. The bench DB is not touched.
4. **Reassignment redesign** as described in §5.4.

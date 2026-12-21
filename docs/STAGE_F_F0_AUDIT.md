# Stage F — autonomous delivery: F0 audit (2026-12-21)

Goal (roadmap, one-click direction): once a survivor is confirmed by detection
evidence, a delivery aircraft takes the kit there, releases it, records what
happened, and comes home, with no operator input after Start other than Abort
and Recall. Everything in this stage is built and tested against the in-process
simulator and `nidar_gcs_itest` only. The execution gate stays deny-by-default.

## What exists today

| Area | Today | Where |
|---|---|---|
| Delivery work | The orchestrator creates a `DELIVER_SURVIVOR_KIT` task for each survivor confirmed by detection evidence, then stops with `DELIVERY_ALLOCATION_NOT_IMPLEMENTED` | `orchestrator._survivor_work` |
| Delivery lifecycle | A second, separate record (`DeliveryTask`) with its own states, driven by operator API calls: create, assign, dispatch, release, confirm, cancel | `delivery_manager.py`, `api/deliveries.py` |
| Safety check | Thorough and fails closed: link, telemetry age, position, distance limit, GPS, health, battery, energy model (an uncalibrated model blocks dispatch), geofence, payload capacity | `DeliveryManager.evaluate_safety` |
| Eligibility | Delivery capability and battery are checked. "Kit loaded on this aircraft" has no evidence source, so allocation is blocked | `eligibility.py` (`payload_loaded_by_drone`) |
| Flight | One guided go-to (`DO_REPOSITION`) at delivery altitude. Not journaled, no plan readback, no D2 ownership check, no return home afterwards: the aircraft hovers at the target | `DeliveryManager.dispatch` |
| Arrival | An in-memory monitor marks AT_TARGET within 15 m on fresh position. After its deadline it only logs; the task stays EN_ROUTE forever | `_monitor_arrival` |
| Release | The GCS never commands a release. `RELEASE_PAYLOAD` exists as a command type but no adapter implements it, and the simulator cannot release | `pymavlink_adapter.py`, `tests/mavlink_sim.py` |
| Delivered | Only a confirmation signal (operator, companion, mechanism or sensor) moves the task to DELIVERED. The default provider is the operator | `delivery_confirmation.py` |
| Failure | FAILED or CANCELLED puts the survivor back in the queue. No automatic retry, no other aircraft, no handling of aircraft loss during a delivery | `fail`, `_release_aircraft_and_survivor` |
| Tests | Safety evaluation only | `tests/unit/test_delivery_safety.py` |

## Gaps against the one-click goal

1. **Two records for one job.** The orchestrator's task and the `DeliveryTask` are never linked, so allocation, loss handling and the evidence chain cannot see the delivery.
2. **No autonomous allocation.** Every step needs an operator API call.
3. **Dispatch is weaker than search dispatch.** No durable journal, no readback, no progress verification, no ownership check, and nothing to do after arrival.
4. **No release.** Nothing can release a kit, in software or in the simulator.
5. **"Delivered" needs a person.** Operator confirmation during execution is manual intervention under the user's reading of the rules.
6. **No kit-loaded evidence.** Allocation is honestly blocked until there is some.
7. **Precision.** Arrival counts within 15 m. The user's reading of the rules scores delivery in 1, 2 and 3 m zones, and the survivor's own position is only known to about ±6–8 m in the synthetic tests. The GCS cannot claim an accuracy zone it did not measure.
8. **No failure path.** No arrival timeout, no retry, no reassignment, and aircraft loss during a delivery is not handled.
9. **One kit per sortie.** The configuration has one payload capacity and no notion of how many kits are aboard. Assumed: one kit per sortie, then home.

## Plan (proposed phases)

- **F1, one model and allocation.** The orchestrator allocates delivery tasks: a link to the `DeliveryTask`, eligibility (delivery capability, kit-loaded evidence, energy), D2 ownership, the queue and priority.
- **F2, delivery plan.** An uploaded plan: transit at cruise altitude, over the survivor, descend to drop height, then hold or release depending on the release decision, climb, return to launch. Durable journal, readback after start, and verification from progress telemetry, the same as search.
- **F3, release.** An adapter command for the chosen mechanism, behind the execution gate, also implemented in the simulator. Release conditions: fresh position within the release radius, altitude and ground speed in limits.
- **F4, delivery evidence.** DELIVERED from evidence without an operator: what was commanded, what the aircraft reported, and where it was at release, with the distance to the survivor's estimated position and that estimate's own uncertainty. No accuracy zone is claimed.
- **F5, failure and recovery.** Arrival timeout, abort conditions, release refused, aircraft lost during a delivery: the task goes back to the queue for another aircraft, the survivor is never left without a record, and the aircraft returns home.
- **F6, operator view and end-to-end test.** Read-only delivery progress in Live Ops, the delivery in the survivor's evidence chain, and one synthetic test from confirmation to delivered.

## Decisions (user, 2026-12-21)

1. **Release mechanism: ArduPilot gripper.** `MAV_CMD_DO_GRIPPER` (release), acknowledged by the autopilot. Built in the adapter and the simulator only; the execution gate is unchanged.
2. **Delivered = release + position.** The autopilot accepted the release *and* fresh telemetry put the aircraft within the release radius and drop height at that moment. Recorded with the distance to the survivor's estimated position and that estimate's uncertainty. No accuracy zone is claimed.
3. **The GCS decides the moment of release.** The plan flies to drop height and holds. The GCS checks fresh position, altitude and ground speed, then sends the release, then the aircraft climbs and returns. If the link is lost there is no release, and the aircraft returns by failsafe.
4. **Kit loaded comes from the pre-Start checklist.** For each delivery aircraft, the operator ticks "kit loaded" before Start. One kit per sortie: after a delivery the aircraft returns and gets no further delivery work in that mission run.

## F1 — kit evidence and delivery allocation (done 2026-12-21)

- **Kit checklist.** The plan review request takes `kits_loaded` (delivery aircraft) and `kit_mass_g`. `delivery_kits.validate_kits` refuses an aircraft outside the mission, one with no payload capacity, a kit heavier than its capacity, a duplicate, or a list without a mass. The checklist is recorded inside `MISSION_PLAN_APPROVED` and shown in the review status. Nothing after Start adds a kit.
- **Kit evidence for eligibility.** For a delivery task, `task_facts` supplies the kit mass and the aircraft that still carry a kit (`kit_evidence`). A kit is spent once its delivery completes or its release is commanded under the same approval (`kit_approval_id` on the task), so it is one kit per sortie.
- **Allocation.** `_allocate_deliveries` runs while the mission is SEARCHING. D2 must find a *free* aircraft: a delivery is never queued behind other work. Committed in one savepoint with the linked `DeliveryTask` (`DeliveryManager.open_orchestrated`, safety source `D2_ELIGIBILITY`), and the survivor becomes ASSIGNED. Decisions: `DELIVERY_REQUIRED`, `DELIVERY_ASSIGNED`, and `DELIVERY_WAITING_FOR_AIRCRAFT` with each aircraft's blockers, recorded once per wait. The old `DELIVERY_ALLOCATION_NOT_IMPLEMENTED` block is gone.
- **Record lifecycle.** `_sync_delivery_records` cancels an active delivery record when its task leaves the aircraft. A released task is unlinked, so the next owner gets a fresh record; a cancelled or failed task keeps the link as history. The survivor returns to PENDING_DELIVERY.
- **One owner.** `DeliveryManager.create_task`, `assign` and `dispatch` refuse with `ORCHESTRATION_OWNS_DELIVERY` while the orchestrator holds open delivery work for the survivor. This covers the operator API and the legacy auto-dispatcher, which is off by default.
- **Not yet:** nothing is flown. An allocated delivery holds its aircraft until F2 dispatches it. The kit checklist got its UI in F6.
- Tests: `tests/integration/test_f1_delivery_allocation.py` (6). No migration: `mission_tasks.delivery_task_id` already existed.

## F2 — the delivery flight (done 2026-12-21)

- **Plan** (`delivery_plan.py`, `DeliveryFlightConfig`): over the survivor's estimated position, (0) transit at the mission's delivery altitude, (1) descend to `drop_height_m` (default 10 m) at `approach_speed_mps` and hold for `hold_s` (default 60 s), the only release window, (2) climb back to transit altitude, then return to launch. The hold is bounded: if no release is sent (link lost, a check failed), the aircraft carries on and comes home. No altitude is invented: a missing delivery altitude, or one not above the drop height, refuses the dispatch.
- **Dispatch**: allocation marks the task's dispatch REQUIRED. The plan is sent only through `dispatch_pending` → `MissionManager.dispatch_task_plan`, so through the execution gate, the durable journal, readback after start, and return-to-launch at the end. A delivery is always flown on its own, never combined with other work. Re-checked at the moment of dispatch: the survivor is still ASSIGNED to this delivery, the point is inside the mission fence, and the live delivery safety check passes (link, telemetry age, GPS, health, battery and return energy, distance, geofence). The aircraft's own assignment is not counted as "busy" (`own_task_id`). Any refusal blocks the task before anything is sent (retried, bounded).
- **Following the flight** (telemetry only, received after the acknowledgement, same plan length, PLAN mode):
  - seen flying the plan: task IN_PROGRESS, record ROUTE_PLANNED → EN_ROUTE, survivor DELIVERY_IN_PROGRESS;
  - at the drop item, holding within `arrival_radius_m` (5 m) and ±`arrival_height_tolerance_m` (2 m) of the drop height on a fresh position: record AT_TARGET, with the measured distance and height recorded;
  - past the drop item with no release commanded: task and record FAILED (`DELIVERY_HOLD_ENDED_NO_RELEASE`). The kit is still aboard (not spent), the aircraft is returning, and the survivor goes back to PENDING_DELIVERY.
- **Not yet:** the release itself (F3), so every flight in this build ends at "hold ended without release". A failed delivery task is not yet retried with a new task (F5).
- Tests: `tests/integration/test_f2_delivery_flight.py` (4): plan shape, journal and readback; telemetry-driven EN_ROUTE and AT_TARGET, including 20 m off not counting; hold ended → FAILED with the kit kept; outside the fence → nothing sent; the production gate refuses.
- **Fixed in F1 allocation:** two delivery tasks created in the same pass share a creation time, so the random task id decided which survivor got the only kit. At equal priority, the survivor confirmed first is now served first.

## F3 — the kit release (done 2026-12-21, simulator only)

- **Command**: `RELEASE_PAYLOAD` sends `MAV_CMD_DO_GRIPPER` (release). Only a verified simulator link can carry it. Real aircraft stay telemetry-only, the command stays on the "not validated on ArduPilot" list, and the production execution gate still refuses it.
- **Conditions** (`delivery_release.py`), all shown on fresh telemetry: link up, airborne, still in its plan and at the drop item, within `release_radius_m` (3 m) of the drop point, within 2 m of the drop height, ground and vertical speed at most 0.5 m/s, and at least `release_margin_s` (15 s) of the hold left. Also: the record is AT_TARGET, the survivor is still waiting, and an unused kit from the pre-Start checklist is aboard. Missing or stale data refuses.
- **Checked three times** with the same function: when deciding, under the mission lock when the intent is written, and in the command service immediately before sending. A release without a complete window is refused.
- **Once only**: `release_commanded_at` is committed with the journal's intent before the command, so the kit counts as used from then on. Outcomes:

| Outcome | Kit | What follows |
|---|---|---|
| ACKNOWLEDGED | used | record DELIVERY_INITIATED; the task stays open until F4 decides on evidence |
| REFUSED / NOT_SENT | aboard | tried again while conditions hold, at most `release_max_attempts` (3) |
| UNCERTAIN (no answer, or a restart mid-release) | counted as used | never sent again; after the hold the task FAILED (`DELIVERY_RELEASE_OUTCOME_UNKNOWN`) |

- **Effects contained**: an unknown release outcome blocks further commands to that aircraft only, not the mission. If the aircraft is lost after a release was commanded, the work is not handed to another aircraft (no second kit sent by mistake).
- **One owner**: the operator release and confirmation endpoints refuse a delivery the orchestrator flies.
- **Limits**: an accepted release means the gripper was told to open, not that the kit left the aircraft or landed anywhere in particular. Until F4, an acknowledged delivery stays open. A dispatch to another aircraft that is already under way can use up part of a hold; the delivery then ends as "hold ended without release". A gripper that is not configured (`GRIP_ENABLE`) was only discovered at the drop point; the kit checklist checks it since F5.
- Tests: `tests/unit/test_f3_release.py`, `tests/integration/test_f3_release.py`. The simulator is `tests/mavlink_sim.py`, not ArduPilot SITL.

## F4 — delivery evidence and DELIVERED (done 2026-12-21, simulator only)

- **Rule** (user decision 2, `delivery_evidence`): DELIVERED = the autopilot accepted the release, and a position fresh at that moment puts the aircraft within the release radius (3 m) and height band (±2 m) of the drop point. The first position received after the acceptance is used (waited for up to `release_evidence_wait_s`, 3 s); if none comes, the position the release was decided on. Either must be within 2 s of the acceptance. A later position elsewhere is never overruled by the earlier one.
- **Recorded**: acceptance time; the aircraft's position, height and distance, and which position was used; the distance to the survivor's estimated position and that estimate's own uncertainty. `landing_position` is always `NOT_MEASURED`: where the kit landed is unknown and no 1/2/3 m zone is claimed.
- **Together or not at all**: task COMPLETED, record DELIVERED (`confirmation_source` = `RELEASE_TELEMETRY`, no operator named) and survivor DELIVERED change in one savepoint.
- **Not shown** → task and record FAILED (`DELIVERY_RELEASE_NOT_EVIDENCED`), the kit counted as used, the survivor back to PENDING_DELIVERY.
- **Restart** after the acceptance: decided on the next pass from the stored evidence, even if the aircraft is gone. If the acceptance time is not known, the delivery is not claimed.
- `RELEASE_TELEMETRY` cannot be submitted through the onboard confirmation endpoint.
- **Fixed in F3**: a FAILED task no longer names its aircraft, so a kit used by an unanswered release was counted as aboard again once the task closed. The release now records its aircraft and the kit stays used.
- **Limit**: nothing senses the kit itself. A gripper that accepts the command but jams would still be recorded as delivered; detecting that needs a payload sensor.
- Tests: `tests/unit/test_f4_delivery_evidence.py`, `tests/integration/test_f4_delivered.py`.

## F5 — failure and recovery (done 2026-12-21, simulator only)

A failed delivery is flown again without being asked, on the same task, one pass after its failure was recorded.

| How the flight ended | Kit | What follows |
|---|---|---|
| Release commanded, delivery not shown (`RELEASE_OUTCOME_UNKNOWN`, `RELEASE_NOT_EVIDENCED`) | used | **a second kit** from another loaded aircraft (user decision 5) |
| Hold ended without a release | aboard | the same aircraft tries again while it is still flying its plan home; otherwise another loaded aircraft |
| Aircraft left its plan or came down (`FLIGHT_ABANDONED`, new) | aboard | another loaded aircraft |
| Aircraft lost before a release (`AIRCRAFT_LOST`) | aboard | another loaded aircraft |

- **Bounds** (`DeliveryFlightConfig`): at most `max_flights_per_survivor` (3) flights and `max_kits_per_survivor` (2) kits, and the task's own retry limit. At a limit the task stays FAILED and `DELIVERY_ATTEMPTS_EXHAUSTED` is raised once; with no unused kit on another aircraft, `DELIVERY_NO_KIT_LEFT`.
- **Who may fly**: an aircraft that already tried does not try again. The one exception is an aircraft still airborne in its plan with its kit aboard. Once it is down it is never relaunched by itself, which is checked again at dispatch, because people may be at it. An aircraft whose autopilot refused the release does not try again either.
- **Separation**: another aircraft is sent only when the previous one is shown clear (D4 airspace rule), because both use the same delivery altitude. While the previous one is in contact and on its way home this is an ordinary wait, not an alarm. A lost aircraft seen again on its old plan while its delivery is flown by another raises `LOST_AIRCRAFT_ON_OLD_PLAN`.
- **History**: every ended attempt stays in `evidence.delivery.history` (aircraft, record, outcome, release evidence). Used kits are counted over the history too.
- **Overdue**: a flight still open `overdue_after_s` (900 s) after it was seen flying raises `DELIVERY_OVERDUE`. It is not given away, because the aircraft may still be flying it.
- **Gripper check**: `GRIP_ENABLE` is read with the other parameters (read only). The kit checklist refuses an aircraft whose gripper is disabled or was not read, so the plan cannot be approved with that kit.
- **Fixed, a gap since F1**: the availability service followed scouts only. In the running application the loss of a delivery aircraft would never have been noticed, and its airspace would never have been shown clear, so a second kit would have waited forever. The integration suite stubs that source and could not see it. Delivery aircraft are now followed too; sector reassignment still concerns scouts only.
- **Limits**: a second kit can reach a survivor who already has the first. Two deliveries to *different* survivors could be in the air at the same time at the same delivery altitude (fixed, see F7). Neither has flown in ArduPilot SITL or on an aircraft.
- Tests: `tests/unit/test_f5_delivery_recovery.py`, `tests/integration/test_f5_recovery.py`.

## F6 — operator view and end-to-end test (done 2026-12-21, simulator only)

- **Kit checklist** (Planning, "Preflight and approval"): the mission's delivery aircraft with what stops each from carrying a kit (`kit_aircraft` in the review response: no capacity, gripper disabled or not read), a tick per loaded aircraft and the kit mass. It is recorded with the approval, which asks for a separate acknowledgement of the kits. No kit ticked is allowed and says that nothing will be delivered.
- **Delivery progress** (Live Ops, "Deliveries"), read only: `GET /missions/{id}/delivery-progress`. For each survivor: the stage, the aircraft, every flight and how it ended, kits used, and the last recorded decision (why it waits). Also the kits aboard and used. The manual release, confirm and cancel buttons are not offered on a delivery the orchestrator owns, and no manual delivery is offered beside one.
- **Survivor evidence chain**: the same view under "Kit deliveries" (chain version `F6-evidence-chain-2`).
- **Wording**: only a task COMPLETED on its release evidence is shown as delivered. The distances shown are the aircraft's at the release; the text always adds that the landing position is not measured.
- **End to end** (`tests/integration/test_f6_end_to_end.py`): real PostgreSQL, survivor, orchestrator, delivery and availability services, journal, command service, pymavlink adapter and plan readback, against `tests/mavlink_sim.py`. (1) Two synthetic sightings confirm a survivor; the kit aircraft launches, holds, releases within 3 m by the simulator's own record, and comes home and disarms. (2) The first aircraft never answers its release; the second leaves only once the first is home, and delivers.
- **Seen in the end-to-end test**: an unanswered release is one command that the link layer re-sends up to three times within 4.5 s (MAVLink retransmission). That is inside the `release_margin_s` of hold still required, and an open gripper stays open. Nothing is sent after that.
- **Limits**: `tests/mavlink_sim.py` is a protocol simulator. Nothing here has flown in ArduPilot SITL or on an aircraft, and the execution gate still refuses every command in production.
- Tests also: `tests/unit/test_f6_delivery_view.py`, `frontend/tests/delivery.test.ts`. The screens were checked in a browser with synthetic answers.

## F7 — keeping deliveries apart from other aircraft (done 2026-12-21, simulator only)

- **Rule** (`app/services/separation.py`): a delivery is sent only if its whole flight stays at least `horizontal_separation_m` (10 m) or `vertical_separation_m` (5 m) from every other aircraft of the mission. The whole flight means takeoff, legs, the descent at the survivor, the return and the landing. Altitude alone is not enough, because an aircraft that descends or lands passes through the altitudes below it. No timing is assumed: a path counts until its flight is over.
- **Altitude**: the mission's reviewed delivery altitude first, then higher in 5 m steps (up to `max_altitude_steps`, 4), inside the fence and off the search altitude. Never lower than reviewed. The altitude used is stored next to the planned one in the plan segment. An airborne aircraft changes altitude straight up or down first when that is what keeps it clear.
- **Waiting**: with no clear altitude, the aircraft keeps the delivery and is sent when the conflict has gone (`WAITING_FOR_SEPARATION`, recorded once; not a failure and not a used attempt). If the aircraft in the way is out of contact, the operator is told (`SEPARATION_FROM_LOST_AIRCRAFT`).
- **Unknown is not clear**: `RTL_ALT` is read from the autopilot, because a return may climb to it. If it was not read, the way home counts as occupying every altitude above the plan. An unknown position, height or home conflicts with everything.
- **Fixed on the way**: a delivery launched from the ground took off to the *search* altitude, where the scouts fly, before going to its own. Deliveries and re-looks now take off to their own altitude.
- **Re-looks** wait for a delivery in their way; their altitude is chosen for the camera and is not changed.
- **Preflight** warns (`DELIVERY_ALTITUDE_SEPARATION`) when the planned delivery and search altitudes are less than 5 m apart.
- **Pads**: aircraft whose pads are less than 10 m apart cannot deliver at the same time; their takeoffs and landings would pass too close. They go one after the other.
- **Tests**: `tests/unit/test_separation.py`, `tests/integration/test_f7_separation.py`. In the last one two simulated aircraft fly crossing deliveries at the same time, and their true positions are checked throughout.
- **Limits**: this is decided when a delivery or re-look is sent. A scout that starts new search work, or returns home, after that is not checked against a delivery in the air. Scouts are not separated from each other by altitude (unchanged). Heights are each aircraft's own barometric height above its own home, so uneven pads or barometer drift reduce the real gap. Only aircraft of the mission are considered. 5 m and 10 m are chosen defaults, not flight-tested values.

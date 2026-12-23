# Stage 1A (shared launch area) and Stage 2 (mission time and battery budget)

Status as of 2026-12-22. Nothing here is committed. No real aircraft was
contacted. Software tests are not flight validation.

**UNKNOWN IS NOT SAFE. UNVERIFIED IS NOT APPROVED. SIMULATION SUCCESS IS NOT
REAL-FLIGHT VALIDATION.**

## 1. Why

In NIDAR 2026-27, every aircraft takes off from and lands in one 12 ft (3.7 m)
square. The pads are 1–2 m apart. Until now, Start armed all aircraft, then
sent takeoff to all of them, then started all their missions. So three
aircraft could climb out of the same small square at the same time.

## 2. Stage 1A: what was built

### One owner of the launch area

[app/services/launch_area.py](../app/services/launch_area.py) holds one
reservation for the whole fleet. Only one aircraft at a time may be arming or
climbing out.

| State | Meaning |
|---|---|
| AVAILABLE | No aircraft is in the way |
| RESERVED | Granted to one aircraft that has not been told to take off yet |
| OCCUPIED | Someone is armed on a pad, or climbing near the pads |
| CLEARANCE_PENDING | A takeoff or landing was not confirmed; held until shown clear |
| BLOCKED | An aircraft is out of contact |
| UNKNOWN | Telemetry is not current |

**Clearance rule (approved 2026-12-22):** the holder releases the area only
when telemetry shows it at its commanded takeoff height. The test is the
existing TAKEOFF verification: within max(1 m, 10 %) of that height.

- The area is never freed on a timer.
- It is never freed because a message stopped arriving.
- A holder whose takeoff was not confirmed keeps the area until it is seen at
  that height, or seen disarmed on the ground.

**Landings (approved: "protect launches only"):** an aircraft that is returning
or landing blocks new launches until it is seen disarmed on the ground. Two
landing at once are *reported* as LANDING_CONFLICT. They are not sequenced:
that needs approved holding points and heights (a flight-team decision).

### The queue

- **Priority order:** Start, then delivery, then re-look, then search. Within
  the same priority, whoever asked first. Never by aircraft name.
- A waiting aircraft held up by its own state (for example not yet
  disarmed) does not block the aircraft behind it.
- A request that stops being repeated drops out after 5 s.
- **Start order:** the longest flight first (pad to the end of its plan), with
  aircraft id as the tie-break.
- Each aircraft is armed immediately before its own takeoff (ArduPilot
  auto-disarms an idle armed aircraft after DISARM_DELAY). It starts its
  search as soon as it is confirmed at height. Only then does the next one
  ask for the area.
- **Scouts:** a scout with no plan stays on the ground.

### Failure handling

| Case | What happens |
|---|---|
| The first aircraft fails to arm | Mission FAILED; nothing else is armed |
| A later aircraft fails to arm | It is listed as "NOT launched"; the others keep searching |
| Takeoff not confirmed | Mission held in TAKEOFF for the operator; area CLEARANCE_PENDING |
| Link lost during the climb | Area held (BLOCKED / CLEARANCE_PENDING); no timeout frees it |
| Abort or Recall during the launch | Answered at once; aircraft on the ground are ALREADY_SAFE; the climber gets RTL; the area is held until it is seen disarmed |
| Area not clear after 120 s at Start | That aircraft does not launch; nothing is freed |
| GCS restart | The new GCS judges the area again from telemetry |

### Conflict prevention outside the launch area

- A delivery or re-look dispatch asks for the area before anything is
  recorded or sent. When refused, the orchestrator records
  WAITING_FOR_LAUNCH_AREA once and retries.
- A scout's new search plan (for example a follow-on sector) is checked
  against every other aircraft's possible flight. If they might meet, it
  waits: WAITING_FOR_SEPARATION (LQ-14).
- A re-look is now checked against every other aircraft, scouts' remaining
  search legs included (LQ-15). Before, only deliveries were checked.
- The distances used are 10 m across and 5 m of height. They are the existing
  delivery separation settings, and they are **UNVALIDATED**. The screen and
  every reason text say so.

### Defects found while testing, and fixed

1. **Deadlock.** The launch area awaited its timeline write in a second
   database session. Meanwhile, dispatch held the mission row locked, and the
   new row needed that lock. The run hung forever. Now the write runs in the
   background and the launch path never waits for the database. This is
   covered by a unit test with a timeline that never finishes.
2. **Race.** Three requests at the same moment were all granted. Now a lock
   makes reading the holder and setting it one step. This is covered by a unit
   test that sends truly concurrent requests.
3. **Stage gate.** An LQ run would also have let G4 tests run (a string
   comparison "G4" < "LQ"). Now an LQ run runs only LQ tests.

## 3. Stage 2: what was built

- `GET /missions/{id}/budget`
  ([app/services/mission_budget.py](../app/services/mission_budget.py)).
  Read-only.
- `GET /missions/{id}/launch-area`. Read-only.

Every figure has a basis:

- **MEASURED:** elapsed time and launch-area waits.
- **CALCULATED:** planned routes at planned speeds, level flight, so a lower
  bound. The return home only when RTL_SPEED or WPNAV_SPEED was read from the
  autopilot.
- **CONFIGURED:** the rulebook's 5-minute setup, the delivery hold, the
  configured cruise speed.
- **UNKNOWN:** confirmation time, delivery staging, re-look pattern, landing
  queue, safety reserve.

**Deadline rule:**
- ON_TRACK only when no required part is UNKNOWN and the estimate fits.
- AT_RISK when even the known part does not fit.
- DEADLINE_EXCEEDED when the time is up.
- Otherwise UNKNOWN.
- The bonus target (half the time) is judged the same way and is never
  claimed on missing evidence.

**Battery:**
- The only energy model is one UNCALIBRATED delivery-airframe file, so every
  aircraft shows **ENDURANCE UNKNOWN**. Minutes are never derived from a
  battery percentage.
- Model states: CALIBRATED, UNCALIBRATED, INSUFFICIENT_DATA, STALE_TELEMETRY,
  UNSUPPORTED_CONFIGURATION. Scouts have no model. A model calibrated on
  another airframe is not assumed to fit.

**Kits:**
- One per aircraft per sortie (from the pre-Start checklist).
- Multiple drops: NOT SUPPORTED. Reload after Start: NOT ALLOWED (rulebook).
- Payload: CAPACITY UNVERIFIED / OVER CAPACITY / CONFIGURED (not
  flight-validated). Several kits per aircraft: BLOCKED BY FLIGHT-TEAM
  DECISION.

**Fly screen**
([frontend/src/workspaces/Fly.tsx](../frontend/src/workspaces/Fly.tsx)):
- A Mission budget card replaces the Mission card.
- The selected aircraft shows its battery model, endurance, work, return and
  payload.
- A Launch area card sits under the aircraft list.
- The bottom strip has a second column: launch-area safety events.
- A SITL tag appears when the aircraft are simulated.
- There are no new controls. Only Abort and Recall remain.

## 4. Test results (2026-12-22)

| Suite | Result |
|---|---|
| Unit, whole suite (`.venv312`) | 1,285 passed, 20 skipped, 3 failed — the 3 known, pre-existing ones (PIL not installed; two collinear-polygon tests) |
| Unit, launch area | 25 passed (incl. concurrent requests, timeline never awaited) |
| Unit, budget | 22 passed |
| Unit, SITL launcher on Linux (container) | 29 passed, incl. LQ / pads-1.5 |
| Frontend `npx tsc --noEmit` / `npm test` | clean / 145 passed |
| Integration, D/E/F/orchestrator group (container, `nidar_gcs_itest`) | 133 passed (incl. LQ-14, LQ-15 ×2) |
| Integration, all E and F tests | 85 passed |
| Integration, G tests on the protocol simulator | G3.4 and G3.5 rewritten for "link return only" (§6): both pass (2026-12-22) |
| **LQ on the protocol simulator, pads 1.5 m apart** | **5 of 5 passed, three runs** |
| **LQ on ArduPilot SITL (Copter 4.6.3), pads 1.5 m apart** | **5 of 5 passed, one run each (2026-12-22), after two test fixes; see §5a** |
| Fly screen seen in a browser | NOT TESTED (the test login secret is no longer available) |

### LQ, protocol simulator: what was recorded

| Test | Recorded |
|---|---|
| LQ-01 three requests at once | one owner (D1); D2 and D3 refused "D1 holds the launch area" |
| LQ-12 duplicate request | refused as a duplicate; still one owner |
| Start order | D2 then D1 (longest flight first, not by name); D3 (delivery) stayed down |
| LQ-10 release | at ≥ 27 m of 30 m, from telemetry; D1 waited 0.4–0.6 s |
| LQ-13 restarted GCS during the climb | refused: "D2 airborne 1.5 m from the pad at 2.1 m, inside the climb" |
| Closeness | both scouts up 4.8 s; 0 samples within 10 m across and 5 m of height |
| LQ-11 Recall, both scouts landing | LANDING_CONFLICT reported; each LANDING_VERIFIED; then AVAILABLE |
| LQ-04/06 link cut at TAKEOFF | "Takeoff not confirmed for D2"; area CLEARANCE_PENDING for the whole wait; the other scout never armed; a delivery request refused |
| LQ-08 Abort during the climb | answered in 0.18–0.19 s; others ALREADY_SAFE; area held until D2 seen disarmed |
| LQ-09 Recall during the climb | answered in 0.08–0.25 s; same |
| LQ-02/07 landing aircraft, delivery wanted | D1 disarmed, then the delivery left 0.5–0.6 s later |
| LQ-05 aircraft will not disarm | unit test only: never freed |

## 5. Decisions only the flight team can make

None of these has a value in the code. Each is shown as unknown or
unvalidated until decided.

1. Horizontal separation between aircraft (10 m is used, unvalidated).
2. Vertical separation (5 m is used, unvalidated).
3. Per-aircraft return altitudes (RTL_ALT). All returns converge on the 3.7 m
   area, so only different heights or a landing order can keep them apart.
4. Maximum landing wind (G3: the 8 m/s landing failed twice on SITL).
5. The launch and landing procedure: holding points, landing order.
6. Battery calibration data per airframe.
7. Battery and time reserve.
8. Payload mass and kit capacity per airframe.
9. Multi-kit release validation.

## 5a. LQ on ArduPilot SITL (2026-12-22)

Image rebuilt with the user's approval (only the entry script changed; it now
accepts stage LQ). Each test ran on simulators started just for it, scenario
`pads-1.5`. Evidence: `run/sitl/LQ-20261222T2130…` to `…T214415289`; the
flight-log check and the run records are in `run/sitl/LQ-analysis-20261222/`.

| Test | Result | Evidence |
|---|---|---|
| LQ-01, 10–13 (one climbs at a time; landings reported) | PASS | `LQ-20261222T213022936` |
| LQ-04, 06 (takeoff not confirmed holds the area) | PASS | `LQ-20261222T213353363` |
| LQ-08 Abort during the launch | PASS | `LQ-20261222T213524503` |
| LQ-09 Recall during the launch | PASS | `LQ-20261222T213706525` |
| LQ-02, 07 (a landing aircraft keeps a delivery on its pad) | PASS on the rerun; the delivery left the ground 8.0 s after D1 touched down (flight logs) | `LQ-20261222T214415289` |

Two test faults found and fixed (the product was not changed):

1. **Start pressed too early.** The tests pressed Start about 10 s after the
   simulators came up; the GCS refused to arm because ArduPilot did not yet
   report itself armable (HEALTH). That refusal is correct. The shared test
   setup (`test_g4_mission.py`, real SITL only) now waits, up to 180 s, until
   every aircraft's own health says armable, position OK and home set.
2. **A lagging witness.** LQ-02/07 first failed: the test's heartbeat watch
   over the simulators' second port said D1 disarmed ~10 s after the delivery
   took off. The flight logs show the opposite (D1 disarmed 16:10:21.7, D2
   armed 16:10:23.0, GPS time). The watch lagged ~11 s under load. On real
   SITL the test now orders the two from the flight logs.

Independent check of every run against the flight logs (true positions on the
shared GPS clock, every pair of aircraft, 10 m across / 5 m in height):
launches were always one at a time. **One finding:** in LQ-01/10–13 the test
recalls both scouts at once. D2 held at 29.9 m while D1 descended toward its
pad 1.5 m away and passed **1.4 m across and 4.9 m below** D2 (closest across:
1.2 m at 6.0 m vertical). The GCS reported it (LANDING_CONFLICT) as designed;
it cannot sequence landings until the flight team approves per-aircraft
holding points and heights. Simulation is not flight validation, but this is
the size of the risk that decision has to cover.

## 6. Known limits

- **A lost aircraft closes the launch area for the rest of the mission**
  unless its link returns. In G3.4 and G3.5, D3 loses its link and its own
  failsafe flies it home. Before Stage 1A, the second kit was launched once
  the airspace check *expected* D3 to be clear (time-based). Now no launch
  happens until D3 is seen disarmed on the ground, as the brief requires. So
  the second kit is not delivered while the link stays down.
  **Decision 2026-12-22 (user): link return only.** The area reopens when the
  lost aircraft's link returns and it reports itself disarmed on the ground;
  there is no operator override and no timer. G3.4 and G3.5 were rewritten to
  check both halves: BLOCKED (and nothing sent to the waiting aircraft) while
  the link is down, then the second kit delivered once it returns. A link that
  never returns means no further launch for that mission.

- Separation has no timing. An aircraft's path home may be counted as
  conflicting with an aircraft that will be gone by then. That is
  conservative: deliveries, re-looks and follow-on searches may wait longer
  than needed.
- Landings are reported, not sequenced.
- The launch area exists only in this GCS process. After a restart it is
  rebuilt from telemetry, not from a record.
- The timeline write is best effort. If the database is down, the log
  still has the event.

# Stage G — ArduPilot SITL test plan

Date: 2026-12-21 · Status: **G1 and G2 passed. G3: 20 of 21 passed, 1 failed (landing in 8 m/s wind). G4 written; all 5 pass on our own simulator after a fix (see G4). Not run on SITL.** Each stage needs its own approval; this document gives none.

## 1. Purpose

Everything built in Stages D–F has flown only against `tests/mavlink_sim.py`, a stand-in we wrote ourselves. It behaves as we believe ArduCopter behaves. SITL runs ArduPilot's own code, so it is the first place those beliefs can be proved wrong.

The questions it must answer:

1. Does ArduCopter accept and fly our delivery plan: transit, descend, hold, climb, return?
2. Does the kit release only inside its window, once, and is the evidence for DELIVERED right?
3. What does the aircraft report on the way home? Our simulator switches to RTL mode; we expect ArduCopter to stay in AUTO.
4. Do two deliveries stay at least 10 m or 5 m of height apart when real flight dynamics are involved?
5. Do link loss, refusals and Abort/Recall behave as the recovery logic assumes?

## 2. What stops us today

| # | Blocker | Evidence | Resolution |
|---|---|---|---|
| B1 | The downloaded simulator cannot be expected to run on this PC. Windows Smart App Control is on and an earlier launch was blocked. We do not change Windows security settings. | Policy state read 2026-12-21; `ARDUPILOT_SITL_VALIDATION.md` | Decision 1 |
| B2 | It is the wrong version: **4.7.3**, while D1 runs **4.6.3**. Results would not describe our aircraft. | Version text inside the file; `ARDUPILOT_FLEET_READINESS.md` | Build 4.6.3 |
| B3 | The file has no proven origin, so there is no approved SHA-256. The launcher refuses to run without one. | Same document, "Required artifact approval workflow" | Build from the official 4.6.3 source tag and record the build |
| B4 | The production execution gate refuses every flight command. | `execution_authorization.py` | Test-only opening (section 4) |
| B5 | `scripts/sitl_validate.py` is out of date. It was written before the durable start and the execution gate, and has no way past the gate. It also has no delivery scenarios. | Read 2026-12-21 | Preparation P3 |
| B6 | The approved SITL fleet has one delivery aircraft (D3). Second kits and separation need two. | `SITL_FLEET_ENDPOINTS` | Preparation P4 |

## 3. Decisions needed from you

**Decision 1: where SITL runs.**

| Option | For | Against |
|---|---|---|
| **A. Linux container on this PC (recommended)** | No change to Windows security settings; the build is pinned and repeatable; nothing in it can reach COM ports | Docker Desktop must be started; C: has about 4 GB free, so its storage must be on D: (33 GB free); our process check is Windows-only and needs a Linux version |
| B. Separate Linux computer | Fully apart from the bench PC and its aircraft links | Needs a second machine; same Linux work |
| C. This PC, natively in Windows | Uses the existing launcher | Smart App Control has no per-program exception, so it would have to be turned off. Not recommended |

In A and B, the simulators, the test program and a throwaway database all run together inside the Linux environment. The bench database is not reachable from it.

**Decision 2: separation distances.** The 10 m and 5 m used in F7 are defaults chosen by the software side. SITL can show they are *kept*, not that they are *enough*. The flight team should confirm them, and the return altitude per aircraft.

**Decision 3: approval to run**, asked for separately at each gate in section 6.

## 4. Safety boundary

- Loopback only. No serial port, radio or network aircraft endpoint is configured. `ENABLE_DRONE_CONNECTIONS` stays `false` and `.env` is not changed.
- The aircraft guard stays: exact fleet, verified process, and a positive `SIM_SPEEDUP` answer (a parameter only SITL has) before any command.
- **The execution gate in the application is not changed.** The test program opens it for itself only, as the F6 test does, and only while every connected aircraft reports the confirmed SITL scope. It closes when any one does not.
- The GCS never writes a parameter. Simulator settings, including wind, come from files read when SITL starts. One exception, for G3.8: GPS has to fail in flight, so the test program itself sets `SIM_GPS_DISABLE` on the simulator's second port, after checking that the port belongs to the simulator that was started. That setting exists only in the simulator.
- Database: a throwaway one, identity checked before each run. Never the bench database or `nidar_gcs_test`. All rows are labelled `SYNTHETIC — INTEGRATION ONLY`.
- The bench aircraft stay unpowered and disconnected during runs.

**Stop the run at once if** any aircraft is not confirmed as SITL, a command goes to an unexpected system ID, a simulated aircraft leaves the fence, or two come within the separation limits. Keep the evidence and do not retry before the cause is known.

## 5. Preparation (no simulator started)

| # | Work | Done when |
|---|---|---|
| P1 | Build ArduCopter 4.6.3 for SITL from the official tag; record commit, submodules, compiler and SHA-256 | **Done 2026-12-21.** Commit `92b0cd78`; two builds from scratch gave the same SHA-256 `294c3952…a022e1` |
| P2 | Linux version of the launcher and process check | **Done 2026-12-21**, tested in the container with real processes that stand in for ArduPilot |
| P3 | New SITL test program using the real services, journal, adapter and a real database, based on `test_f6_end_to_end.py` | **Done for G1 and G2**: `test_g_sitl_stages.py` passes against our own simulator. So do the G3 tests, `test_g3_faults.py`, also run on ArduPilot SITL. G4 tests written (`test_g4_mission.py`); not yet run on ArduPilot SITL |
| P4 | Second approved fleet profile: D1 scout, D2 and D3 delivery. Same three endpoints; the existing profile stays | **Done 2026-12-21**: any other mix of roles is refused |
| P5 | Delivery settings for the simulator: gripper enabled and assigned, return altitude set and noted, GCS id 245 | File written (`rescueswarm-sitl-delivery.parm`). Reading it back from ArduPilot itself is test G1.2 |
| P6 | Support 4.7 parameter names (below) | **Done 2026-12-21**, unit-tested with both name sets |
| P7 | A battery model marked synthetic, for the test only. Delivery is refused without a calibrated one | **Done 2026-12-21**: exists only in the test program |

**Found while preparing.** ArduPilot SITL listens on every network address, not only on this computer's own, and has no setting for it. The original Windows check would therefore have refused every genuine simulator. On Linux the check accepts it only where no network interface except loopback is up, as in our container. The Windows check is unchanged, so SITL still cannot be used natively on Windows.

**To run a stage, once approved:** `deploy/sitl/container/run.ps1 sitl -ApprovedStage G1 tests/integration/test_g_sitl_stages.py`. Tests of later stages are skipped. The simulator is stored without permission to execute, and only this command gives it that. Keep the PC awake: standby cuts the simulated links.

**P6 in detail, found while writing this plan and fixed the same day.** ArduPilot 4.7 renamed parameters that we read under their 4.6 names. D1 (4.6.3) was not affected. On a 4.7 aircraft, before the fix:

- `RTL_ALT` (cm) is `RTL_ALT_M` (metres). We read "unknown", so deliveries whose paths came near other aircraft waited for them. Both names are now read.
- The GCS id is `MAV_GCS_SYSID`. The link-loss check looked only at the old name, so it did not notice an aircraft that watches a different GCS. A lost aircraft could then be presumed to be returning home, and its work given away. Both names are now checked, and so is the id range 4.7 allows. If the id was not read, the failsafe is not relied on, in any version.
- Also, for every version, `RTL_CLIMB_MIN` makes a return start with a climb. The separation rule now counts it. D1 has it at 0.
- Still open: `SYSID_ENFORCE` has no confirmed 4.7 equivalent here, so it shows as not read and blocks launch on a 4.7 aircraft.

## 6. Test stages

Each stage needs the one before it to pass, and its own approval. Simulation runs at normal speed (×1).

### G1 — One aircraft connects (nothing armed)

| Test | Pass |
|---|---|
| G1.1 Connect; identity and firmware | 4.6.3; right system ID; SITL confirmed before anything else is sent |
| G1.2 Parameters read | Gripper, return altitude and GCS id are read, not "unknown" |
| G1.3 Wrong system ID, or guard file missing | Refused; no command sent |
| G1.4 Gate closed (as in production) | Every flight command refused; SITL receives none |

**Result, 2026-12-21: PASS**, all three simulated aircraft. Evidence: `run/sitl/G1-20261221T172512`.

| Test | Result |
|---|---|
| G1.1 | PASS. Before SITL was confirmed, the only thing sent was the parameter question that confirms it |
| G1.2 | PASS. Every value in our two settings files was read back unchanged |
| G1.3 | PASS. Both refused before a connection was opened; nothing sent |
| G1.4 | PASS. Every flight command refused, none sent; no aircraft armed |

A first run the same day (`G1-20261221T171529`) did not pass: SITL exits when the program that started it ends, and our launcher ended after starting the fleet. The safety gate refused every connection from then on, and no message was sent. The launcher now stays with the fleet, and the stand-in used in its tests exits the same way.

### G2 — One delivery, calm air

| Test | Pass |
|---|---|
| G2.1 Plan upload and readback | Items on the aircraft match those sent |
| G2.2 Take off | Ends at the delivery altitude, not the search altitude (±1.5 m) |
| G2.3 Hold at the survivor | 10 m ±2 m high, within 3 m, at or below 0.5 m/s; 60 s hold. **Record** how the plan position is reported during the hold: the release depends on it |
| G2.4 Release | One gripper command, answered; the simulator's log shows the gripper opening once |
| G2.5 DELIVERED | Recorded distance agrees with the simulator's own position within 1 m |
| G2.6 Return | Lands within 3 m of home and disarms by itself. **Record** the mode reported and whether the aircraft shows as unavailable |
| G2.7 Repeat | 5 of 5 pass |

**Result, 2026-12-21: PASS, 6 of 6 flights.** Judged from ArduPilot's own flight logs with `deploy/sitl/flight_report.py`. Evidence: `run/sitl/G2-20261221T181851`, `T182336`, `T182341`, `T182807`, `T182812` (the five repeats) and `T183348` (one more, to record what the GCS is shown).

| Test | Result over the six flights |
|---|---|
| G2.1 | Plan on the aircraft matched the one sent |
| G2.2 | Highest point 24.98 m; the delivery altitude is 25 m |
| G2.3 | Hold within 0.1 m of the drop point, 9.98 to 10.11 m high, at most 0.05 m/s |
| G2.4 | One gripper command, one opening in the log |
| G2.5 | Released within 0.1 m of the drop point, 10.06 to 10.16 m high; the GCS's figure agreed within 1 m |
| G2.6 | Landed within 0.1 m of home and disarmed by itself, 85 s after the hold |
| G2.7 | 5 of 5, and the extra flight |

Real GPS is not this good: the figures show that the logic works, not how accurate a delivery will be.

**Recorded, as the plan asks:**

- During the descent and the whole hold the plan position stays on the drop item. ArduPilot reports that item as reached only when the hold is over.
- The kit is released up to 1 s before ArduPilot starts counting the hold: the GCS sees every release condition met as the aircraft settles. The full 60 s are then left.
- Coming home on the plan's return item, ArduPilot stays in AUTO; it does not show RTL. The aircraft stays AVAILABLE, also after landing. Our own simulator changed to RTL and showed it as unavailable. It now does what ArduPilot does, and the tests that use it still pass.
- For G4: because the mode does not say "returning", the separation rule keeps counting the whole delivery path until the aircraft has landed. That is safe, but other deliveries may wait longer than they need to.

### G3 — One delivery, things go wrong

**Result, 2026-12-21, ArduPilot SITL 4.6.3: 20 of 21 passed, 1 FAILED (G3.1 at 8 m/s: the aircraft stayed armed after landing).** Each test had a freshly started fleet; the wind tests need `-Scenario wind-5` or `wind-8`. ArduPilot's own logs were judged with `flight_report.py --faults` and agree with the tests, including on the failure.

| Test | How | Pass |
|---|---|---|
| G3.1 Wind | 5, then 8 m/s with gusts | Releases inside the limits or not at all; never outside them |
| G3.2 Release unanswered | Test program drops the answer | Not repeated after the retransmissions; reported as unknown, never DELIVERED |
| G3.3 No release possible | Limits never met; one flight allowed, then three | Leaves at the end of the hold, kit aboard, comes home |
| G3.4 Link lost before release | Drop the GCS link; later restore it | No release; ArduPilot's own failsafe brings it home; while the link is down the launch area stays BLOCKED and the second kit waits on the ground (nothing sent to it); once the link returns and the aircraft reports itself disarmed, the second kit flies |
| G3.5 Link lost after release | Same | No false DELIVERED; no kit sent on top of one still in the air; the second kit waits for the link to return, as in G3.4 |
| G3.6 Abort and Recall in each phase | Operator command | Obeyed in takeoff, transit, descent, hold and return |
| G3.7 GCS restarted during the hold | Restart the test program's services | No second release; state recovered from the database |
| G3.8 GPS lost on the way down to the hold | Simulator setting | No release |

G3.8 was "in the hold". The kit goes within a second of reaching it, and a GPS loss takes longer than that to be reported, so a loss at that moment cannot be seen by the GCS.

| Test | Result on ArduPilot SITL | Evidence, `run/sitl/G3-20261221T…` |
|---|---|---|
| G3.1, 5 m/s | PASS. Released 0.08 m from the drop point | `225217791` |
| G3.1, 8 m/s | **FAIL.** Released correctly (0.12 m, 0.22 m/s) and landed at home, but never disarmed. The repeat failed in the same way (0.13 m) | `225237332`, `230557082` |
| G3.2 | PASS. Unknown, not repeated, not DELIVERED | `223501973` |
| G3.3, one and three flights | PASS. No release; home with the kit | `223716252`, `223951523` |
| G3.4 | PASS. RTL by its own failsafe; the second aircraft delivered after the first was down | `223502004` |
| G3.5, before and after the answer | PASS. Before: both kits were dropped, one from each aircraft, and only the second is claimed | `224204308`, `224329952` |
| G3.6, 5 phases, Abort and Recall | PASS, 10 of 10. Return confirmed in 0.1 to 0.2 s; **during takeoff 10.6 s (Abort) and 10.8 s (Recall)** | `223502048`, `225301112`, `225514368`, `225653662`, `225729241`, `225840120`, `225909998`, `230059087`, `230211009`, `230249108` |
| G3.6 repeated after the fix (2026-12-22, commit `ddbc94f`) | PASS, 10 of 10. Return confirmed in 0.1 to 0.2 s **in every phase, takeoff included (0.2 s Abort, 0.2 s Recall)**; in takeoff the aircraft was 0.4 m up when sent home and landed at its pad. Flight logs: all within limits | `G3-20261222T113106766`, `113106818`, `113106876`, `113254046`, `113254071`, `113338030`, `113510853`, `113624109`, `113708449`, `113844402` |
| G3.7, before and during the release | PASS. No release, then exactly one | `224726155`, `224747213` |
| G3.8 | PASS. No release. LAND where it was, 284 m from home | `225013461` |

**G3.4 and G3.5 changed on 2026-12-22.** Stage 1A (one shared launch area) and the
user's decision "link return only" mean a lost aircraft keeps the launch area
closed until its link returns and it reports itself disarmed on the ground. Its
own failsafe landing, unseen by the GCS, is not evidence; no timer stands in for
it. The 2026-12-21 SITL passes above were under the earlier, time-based rule
(the second kit left once the first was *expected* clear) and no longer describe
the code. The rewritten tests restore the link after the wait
(`sitl_side.restore_link`). They pass on the protocol simulator and, on
2026-12-22, on ArduPilot SITL: G3.4 `G3-20261222T223333750`, G3.5 between the
release and its answer `G3-20261222T224246270`, G3.5 after the delivery
`G3-20261222T215751458`. In each, the area stayed BLOCKED ("link lost") with
nothing sent to the waiting aircraft until the lost one reported itself
disarmed; then the second kit flew (releases 0.02-0.06 m from the drop point).

Two test fixes were needed on SITL (product unchanged): the tests now wait for
the delivery to be handed over (later on SITL: the hand-over waits until the lost
aircraft is *expected* clear) before checking the hold, and they let the
returned link be re-confirmed as a simulator before running the GCS's decisions
again (`_relinked`).

**Finding, not fixed (needs a decision):** while the test-only gate was shut for
that second (`G3-20261222T221441027`), each refused dispatch cancelled the
delivery and created a new one, so the three retries were spent in about one
second and the delivery FAILED. Execution is always refused in this build, so
this cannot happen outside tests today; before execution is enabled, a refusal
that may be brief should not consume every retry (a delay, or wait instead of
fail).

Every release was within 0.13 m of the drop point and 10.05 to 10.13 m up. Real GPS is not this good.

**The failure: armed on the ground after landing in 8 m/s wind.** ArduPilot 4.6.3 accepts a landing only while the lean it asks for is at most 15° (`LAND_CHECK_LARGE_ANGLE_CD`, compiled in, not a parameter). Against this wind it asked for about 22° in the air and went on asking for 20° on the ground, so it never saw the landing. Throttle was zero but the motors stayed armed until the test ended, about 50 s later. At 5 m/s it asked for 12° and disarmed 2 s after touching down.

- It is ArduPilot's behaviour, not the GCS's. The test is kept as it is, and fails.
- The simulator exaggerates it: the scenario keeps the full wind at the ground, and the airframe is ArduPilot's generic one. The lean D1 needs in wind is not known.
- **For the flight team:** find the wind at which D1 leans 15° in a hover, set a wind limit below it, and let nobody approach a landed aircraft until it is shown disarmed.

**For the flight team, from G3.8:** without GPS the aircraft comes down where it is. The ground under the whole route must allow that.

**The first three starts of G3 stopped before any flight** (`223421099`, `223421131`, `223421167`): the test tool looked for ArduPilot's second port before ArduPilot opens it. Fixed in `sitl_side.py`; nothing in the application changed.

**Found while writing these tests, and fixed:**

- **Abort or Recall could wait for ever.** Pressed in the instant a release or a new flight was being decided, the operator's order and the automatic one each held what the other needed; nobody was sent home. The automatic one now lets go first, and checks afterwards that the mission is still searching. Reproduced by a test before the fix (`test_f3_release.py`).
- **A kit could be released without a GPS fix.** ArduPilot goes on reporting an estimated position for a while after GPS is lost, and the release rule looked only at that. It now also needs a fresh 3D fix.
- **A refused second try gave no reason.** It is now recorded.

**Fixed after this run, confirmed on SITL 2026-12-22 (row above):** an Abort or Recall given while the GCS was launching a delivery waited until that launch was finished (about 11 s here; over a minute if a takeoff went wrong), and the other aircraft flew on meanwhile. Now the others are sent home at once, and the launch stops: the aircraft is sent home as soon as it is seen in the air, or disarmed if it never left the ground. G3.6 now fails if an order takes more than 5 s; repeated on SITL, every order took 0.1 to 0.2 s.

**Launch order no longer decides whether two deliveries can fly together (2026-12-22, our own simulator only, not SITL).** Before: two deliveries ready together were sent in the order of the aircraft's internal ids, which are random. In the F7 crossing case, D2's way to its survivor passes 9.6 m from where D3 comes down to drop. D3 sent first: D2 was raised to 35 m and both flew. D2 sent first at 25 m: D3 would come down through D2's path from any altitude, so it waited until D2 was clear. Safe, but a coin toss (8 passes and 8 failures of the old F7 test). Now the first aircraft takes the lowest clear altitude that still leaves every other ready delivery an altitude of its own, judged by the same rules it will be held to: the same altitude steps, fence, search-altitude rule and 10 m / 5 m separation over takeoff, legs, drop, return and landing. No check was changed; the altitude chosen must still be clear of everything flying. If no such altitude exists, the first keeps the lowest clear one and the other waits, as before. Result: F7 run 10 times with fresh aircraft ids, 5 with each aircraft sent first: every time D2 flew at 35 m, D3 at 25 m, both in the air together for about 18 s, no waits; while both were up they never came within 10 m with less than 5 m of height between them (at least 10 m of height when within 10 m across). A delivery found only after the other aircraft left (D2's survivor 4 m from D3's way) is correctly refused: D2 waited about 21 s until D3 was clear, said once, never in the air together, both delivered. So the launch-order dependency is removed for deliveries that are ready at the same time; it remains, by design, for one that becomes ready after the other has already been sent, because the altitude of an aircraft already flying is not changed. G4.3 on SITL is still to be run.

### G4 — Whole mission, several aircraft

| Test | Fleet | Pass |
|---|---|---|
| G4.1 Search, two sightings, confirm, deliver | D1, D2 scouts; D3 delivery | One Start, no other operator input |
| G4.2 Second kit | D1 scout; D2, D3 delivery | First release unanswered → second aircraft delivers after the first is clear |
| G4.3 Crossing deliveries | same | Both delivered; **never** under 10 m and 5 m of height at the same time, from the simulators' logs |
| G4.4 No clear altitude | same, pads 5 m apart | One waits, then goes; the reason is recorded once |
| G4.5 Scout lost while a delivery flies | 2 scouts, 1 delivery | Search work reassigned; delivery unaffected. **Record** the smallest distance between them |
| G4.6 Repeat G4.1 and G4.3 | — | 3 of 3 each |

G4.5 looks at a known gap: a scout that is sent somewhere new, or goes home, is not checked against a delivery already in the air. If the distance is small, that check becomes the next piece of work.

**G4 tests written (2026-12-22): `tests/integration/test_g4_mission.py`. Run on our own simulator only, not on ArduPilot SITL.**

How they are set up:
- The aircraft stand where the SITL launcher puts them: D1 at its home, D2 and D3 north of it, 20 m apart. With the new launcher scenario `pads-5` (G4 only) they are 5 m apart. It moves the pads and loads no settings file.
- Each test names its fleet: "search" (G4.1, G4.5) or "delivery" (G4.2–G4.4). On SITL it runs only on simulators started with that fleet (`run.ps1 sitl -ApprovedStage G4 -Fleet search|delivery [-Scenario pads-5]`). One test per fleet, as in G3.
- G4.1 and G4.5 use the real Start (fence upload, plans, arm, takeoff, start, read-back). The camera is not real: a scout "sees" the survivor when the GCS shows it within 15 m, and the sighting goes in as the companion sends it. Preflight is not run. The scouts' cameras are synthetic entries.
- On SITL, G4.3 judges separation from both simulators' own logs (their true positions, lined up by simulated GPS time). On our simulator it uses their true positions every 20 ms.
- G4.6 is not a separate test: on SITL, run G4.1 and G4.3 three times each, each on a fresh fleet.

Results on our own simulator:

| Test | Result |
|---|---|
| G4.2 Second kit | **Passed.** First release unanswered → RELEASE_OUTCOME_UNKNOWN; the second aircraft left only after the first was down and delivered; one release each, at the drop point |
| G4.3 Crossing deliveries | **Passed, 3 of 3.** Both launch orders happened. One aircraft flew at 35 m, the other at 25 m, together for 31–38 s, never within 10 m across, no waits, both delivered |
| G4.4 Pads 5 m apart | **Passed.** One waited (WAITING_FOR_SEPARATION, recorded once), never in the air together, both delivered |
| G4.1 Whole mission | **Passed after the fixes below.** One Start (D3 stays on its pad); both scouts searched and saw the survivor; it was confirmed; D3 delivered (0.0 m from the drop point, 10 m up); both sectors completed; everyone landed at home |
| G4.5 Scout lost | **Passed after the fix below.** D1's link was cut while D3 flew its delivery. D1's sector was released, held until D1 was clear, then given to D2, which flew it after its own; the delivery was unaffected. **Recorded:** before the Start change a scout came within **4.2 m across at the same height** of D3 hovering over its pad; after it, never closer than 180 m (see finding 1) |

Found by G4.1:
1. **Start launched the delivery aircraft too, with no separation from the scouts. Changed 2026-12-22.** Start used to arm and take off every aircraft in the mission, including D3, which then hovered over its pad at the search altitude (30 m) with no work. D2's way out passed 4.2 m from it at the same height, D1's 8.4 m. The NIDAR 2026-27 rulebook (Ver 2.2) does not say when a delivery drone may take off. It does say: all drones take off and land in one 12 ft × 12 ft area; 30 minutes of flying at most; no battery or payload may be swapped once the mission has started; −50 per crash or collision. So, decided by the team: **Start now arms and launches only aircraft with search work (and any that are not delivery aircraft). Every aircraft still gets the fence. A delivery aircraft waits on its pad, disarmed, until it is given a delivery, then takes off through the same separation checks as G2, G3 and G4.2–G4.4.** It costs about 10–15 s (arming and the climb) per delivery and saves the battery spent hovering. Recall now treats an aircraft known to be disarmed on the ground as already safe and sends it nothing, as Abort already did; one whose state is unknown is still sent home. After the change: G4.1 and G4.5 pass, D3 stays on its pad until the survivor is confirmed, and the closest any scout came to it was 180 m.
2. **A delivery sent to an aircraft already in the air could never release. Fixed 2026-12-22.** The GCS confirms a plan as soon as the aircraft reports any step of it. If that is step 0, before the delivery part (an aircraft at the search altitude first gets a step to the delivery altitude), the plan was marked confirmed but the task not started, and nothing looked at it again. The release window never opened: D3 flew to the drop point, held and came home with the kit. Now every pass of the orchestrator also starts such a delivery once telemetry shows the aircraft inside the delivery part of the plan, with the same checks of plan progress as before (`MissionOrchestrator._follow_deliveries`). No safety check was changed. New test `test_f2_delivery_flight.py::test_a_plan_confirmed_before_its_delivery_part_starts_once_it_gets_there` fails on the code before the fix and passes after it.

3. **Open: the real launch area is much smaller than the simulated one.** NIDAR's 12 ft × 12 ft (3.7 m) launch area puts every pad within 3.7 m of the others; the SITL launcher puts them 20 m apart. Within 3.7 m the 10 m / 5 m separation can never hold between pads, so takeoffs and landings there must take turns (or be kept apart by height). The G4 tests should also be run with pads 1–2 m apart before the field.

### LQ — Stage 1A, the shared launch area (pads 1.5 m apart)

Approved 2026-12-22 as its own stage (scenario `pads-1.5`, one test per fleet
run). An LQ run runs only the LQ tests. Before this change, the stage gate
would have let G4 tests run too.

- Protocol simulator: 5 of 5 passed (twice).
- **ArduPilot SITL: not run yet.** The SITL image carries its own list of
  allowed stages (`entry.sh`, copied in at build time), so it has to be
  rebuilt before it accepts LQ. That rebuild waits for approval.
- Results and findings:
  [STAGE_1A_2_LAUNCH_AREA_AND_BUDGET.md](STAGE_1A_2_LAUNCH_AREA_AND_BUDGET.md).

## 7. Evidence kept for every run

- Build record and SHA-256, parameter files, git commit of the GCS, fleet profile
- ArduPilot's own flight logs. These, not our telemetry, decide position, height and separation
- Every message sent, the execution journal, and the mission decision log
- A result per test: PASS, FAIL or NOT RUN. A test that did not run is never shown as passed

Kept under `run/sitl/<time>/`, which Git ignores. A summary table goes into this document.

**A failure** is recorded with its evidence, reproduced against our own simulator where possible (our simulator is then corrected to match ArduPilot), fixed, and the whole stage is run again. Limits are not loosened to make a test pass.

## 8. What this will not prove

- That the kit leaves the real gripper or lands safely: SITL has no kit
- Real GPS accuracy, barometer drift, radio range, battery life or wind near the ground
- That D1–D3 are set up correctly. D1's bench report still lists 10 launch-blocking parameters
- That 10 m and 5 m are enough between real aircraft

Passing Stage G allows a bench test **proposal** (propellers off). It does not permit flight, and it does not open the execution gate.

## 9. Sources

ArduPilot: [RTL mode](https://ardupilot.org/copter/docs/rtl-mode.html), [mission commands](https://ardupilot.org/copter/docs/common-mavlink-mission-command-messages-mav_cmd.html), [servo gripper](https://ardupilot.org/copter/docs/common-gripper-servo.html), [SITL testing](https://ardupilot.org/dev/docs/using-sitl-for-ardupilot-testing.html). These describe the current version; behaviour in 4.6.3 is confirmed by the tests, not assumed from them.

In this repository: `STAGE_F_F0_AUDIT.md`, `ARDUPILOT_SITL_VALIDATION.md`, `ARDUPILOT_FLEET_READINESS.md`, `GCS_SYSTEM_ID_DECISION.md`.

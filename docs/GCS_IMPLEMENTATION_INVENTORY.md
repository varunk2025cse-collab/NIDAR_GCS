# GCS implementation inventory

State of the RescueSwarm ground control station as of 20 November 2026, after
Phase 1 (mission planning) and the Phase 2 software work (PX4 integration; hardware validation BLOCKED). Every feature carries exactly one status:

| Status | Meaning |
|---|---|
| **IMPLEMENTED AND VERIFIED** | Built, and exercised end to end against a running backend. The evidence column says how. |
| **IMPLEMENTED BUT NOT VERIFIED** | Built against the verified API contract, but the path has not been seen working end to end. |
| **BACKEND EXISTS — UI MISSING** | The API supports it; the console does not offer it. |
| **BACKEND MISSING** | Needs a backend capability that does not exist. |
| **HARDWARE DEPENDENCY** | Cannot be verified, or cannot work, without aircraft, companion computers or payload hardware. |
| **NOT IMPLEMENTED** | Neither side has it. |

Evidence types:

- **E2E** — `frontend/tests/e2e/planning.e2e.mjs`, a repeatable browser test (see [MISSION_PLANNING.md](MISSION_PLANNING.md)).
- **API** — `tests/integration/test_planning_api.py`, HTTP-level tests against PostGIS.
- **Unit** — `tests/unit/` or `frontend/tests/`.
- **Session** — exercised once by a scripted browser session on 19 Nov 2026 with screenshots inspected; there is no repeatable test in the repository for it yet.

No aircraft were connected for any verification. Every path that needs a
flying aircraft was only verified as far as its refusal.

## Phase 1 — mission planning

| Feature | Status | Evidence / note |
|---|---|---|
| Create mission (name, description, altitudes, duration, launch point) with field validation | IMPLEMENTED AND VERIFIED | E2E, API |
| List and select missions; planning-state vs closed missions separated | IMPLEMENTED AND VERIFIED | E2E |
| Edit mission details | IMPLEMENTED AND VERIFIED | API (PATCH); UI form uses the same call |
| Pick launch point on the map | IMPLEMENTED BUT NOT VERIFIED | UI built; not exercised by the E2E test |
| Draw search area on the map (click to add, drag to move, right-click to delete, coordinate table) | IMPLEMENTED AND VERIFIED | E2E (click drawing) |
| Boundary validation while drawing (crossing edges, collinear, too few points) | IMPLEMENTED AND VERIFIED | E2E; Unit — shared fixture `tests/fixtures/polygons.json` run by both validators |
| Backend boundary validation (422 for self-intersecting rings) | IMPLEMENTED AND VERIFIED | API, Unit |
| Save and reload search-area geometry (GeoJSON `[lon, lat]`, EPSG:4326) | IMPLEMENTED AND VERIFIED | API (exact round trip), E2E (survives page reload) |
| Edit search area before launch; refused while sectors exist | IMPLEMENTED AND VERIFIED | API |
| Unsaved-drawing guard (navigation and tab close) | IMPLEMENTED AND VERIFIED | E2E (navigation prompt); tab-close path not exercised |
| Steps locked until their input exists | IMPLEMENTED AND VERIFIED | E2E |
| Assign aircraft to mission | IMPLEMENTED AND VERIFIED | E2E, API |
| Aircraft identity and readiness shown at assignment | IMPLEMENTED AND VERIFIED | E2E (values are NO DATA / NOT VERIFIED with no aircraft) |
| Un-assign aircraft | BACKEND MISSING | No endpoint; the UI says assignment only adds |
| Sector auto-partition; re-partition refused with 409 | IMPLEMENTED AND VERIFIED | E2E, API |
| Clear an unflown sector plan | IMPLEMENTED AND VERIFIED | API (incl. refusal once a sector is started) |
| Sectors drawn on the map | IMPLEMENTED AND VERIFIED | E2E |
| Assign a sector to an aircraft | IMPLEMENTED AND VERIFIED | E2E, API |
| Auto-assign sectors to connected scouts | BACKEND EXISTS — UI MISSING | Needs connected scouts; not offered in Planning |
| Waypoint generation from camera footprint or explicit spacing | IMPLEMENTED AND VERIFIED | E2E, API |
| Waypoints read back and drawn as a path for review | IMPLEMENTED AND VERIFIED | E2E, API |
| Geofence: draw or copy from search area, create, attach | IMPLEMENTED AND VERIFIED | E2E, API (incl. 100 m² minimum) |
| Geofence upload to aircraft | HARDWARE DEPENDENCY | E2E verifies the per-aircraft refusal with none connected |
| Upload sector plan without starting it | BACKEND MISSING | Backend uploads and starts in one call (Live Ops) |
| Preflight checklist (mission and per aircraft; PASS / WARN / FAIL / UNKNOWN) | IMPLEMENTED AND VERIFIED | E2E, API |
| Launch gated on a passing preflight less than 2 minutes old | IMPLEMENTED AND VERIFIED | E2E (blocked); backend refusal verified by API |
| Successful launch | HARDWARE DEPENDENCY | Needs aircraft passing preflight |
| VIEWER cannot change a plan | IMPLEMENTED AND VERIFIED | E2E, API |

## Phases 2–9 — built in the console redesign, not yet the subject of a phase

| Area | Feature | Status | Evidence / note |
|---|---|---|---|
| Tactical | Live / stale / last-known aircraft markers, headings | IMPLEMENTED BUT NOT VERIFIED | No aircraft to show; empty and last-known paths reviewed in code only |
| Tactical | Search area, sectors, geofence, survivors, accuracy rings, delivery targets, layer toggles, fit | IMPLEMENTED AND VERIFIED | Session |
| Tactical | Planned waypoints overlay | IMPLEMENTED AND VERIFIED | E2E (Planning map) |
| Tactical | Actual flown tracks | HARDWARE DEPENDENCY | Drawn from received positions only |
| Tactical | Map refits automatically after a window resize | NOT IMPLEMENTED | Operator presses **Fit** |
| Live Ops | Pause / resume / RTL-all / abort / complete, gated by mission state | IMPLEMENTED BUT NOT VERIFIED | State gating verified in Session; success paths need aircraft |
| Live Ops | Per-aircraft hold / RTL / land with command lifecycle shown | HARDWARE DEPENDENCY | Refusals verified in Session |
| Live Ops | Sector start (upload + start), release, progress sync | HARDWARE DEPENDENCY | Refusal verified by API probe |
| Live Ops | Safe re-tasking (release a sector, then reassign) | BACKEND EXISTS — UI MISSING | Release is in Live Ops; reassignment is only in Planning |
| Delivery | Create task, feasibility check, cancel with reason | IMPLEMENTED AND VERIFIED | Session |
| Delivery | Dispatch | HARDWARE DEPENDENCY | Also blocked until the energy model is calibrated |
| Delivery | Release window + operator confirmation | IMPLEMENTED BUT NOT VERIFIED | Needs a task AT_TARGET; confirm guard verified by API probe |
| Delivery | Physical payload release command | BACKEND MISSING | No actuator command exists; the UI says so |
| Cameras | Camera wall, RGB/thermal identity, layouts | IMPLEMENTED AND VERIFIED | Session |
| Cameras | MJPEG playback with frame-level state, stall detection, reconnect | IMPLEMENTED AND VERIFIED | Session, against a labelled test-pattern stream |
| Cameras | WebRTC (WHEP) playback | HARDWARE DEPENDENCY | Timeout and retry verified; needs a MediaMTX gateway on a companion computer |
| Cameras | Detection overlays | HARDWARE DEPENDENCY | Drawn onboard into the stream; the GCS does not overlay |
| Cameras | Frame capture to evidence | NOT IMPLEMENTED | |
| Cameras | Gimbal pan / tilt / zoom | BACKEND MISSING | Shown as NOT IMPLEMENTED |
| Survivors | Evidence review, confidence vs accuracy, sightings, duplicates, confirm / reject / merge, missing-evidence acknowledgements | IMPLEMENTED AND VERIFIED | Session, with labelled fixture records |
| Survivors | Evidence images from the companion computer | HARDWARE DEPENDENCY | Shown only when `image_reference` is an HTTP URL |
| Fleet | Identity (VERIFIED / NOT_PROBED / UNVERIFIED / REJECTED), link, freshness, rejected-telemetry counts, power, GPS, PX4 health, armed / in-air / landed state, command history | IMPLEMENTED BUT NOT VERIFIED | Phase 2. Unit-tested with test doubles; seen against a bench backend with no aircraft (all NO DATA, ID ?). Hardware validation BLOCKED |
| Fleet | Telemetry plausibility checks (rejected samples go to NO DATA, never the old value) | IMPLEMENTED BUT NOT VERIFIED | Phase 2. Unit (17 tests); needs real PX4 telemetry |
| Fleet | Command verification on post-send evidence; UNKNOWN on link loss | IMPLEMENTED BUT NOT VERIFIED | Phase 2. Unit (test doubles); see COMMAND_VERIFICATION.md |
| Fleet | Arm / disarm / takeoff / land / RTL / hold / goto with confirmation, each disabled with its reason | HARDWARE DEPENDENCY | Refusals verified by API probe and in the console; bench environment never offers take-off or goto |
| Fleet | Alert on arming without a GCS command | NOT IMPLEMENTED | Planned |
| Fleet | Airspeed and rangefinder telemetry | BACKEND MISSING | Shown as NOT IMPLEMENTED |
| Events | Active alerts, alert history, timeline, command history, audit (admin) | IMPLEMENTED AND VERIFIED | Session |
| Events | Alert acknowledgement | HARDWARE DEPENDENCY | Needs a live alert from the safety engine |
| Events | Mission replay | NOT IMPLEMENTED | |
| Events | After-action PDF / KML export | NOT IMPLEMENTED | |
| System | Health, calibration state, video inventory, password change | IMPLEMENTED AND VERIFIED | Session |
| System | Operator management (admin) | IMPLEMENTED BUT NOT VERIFIED | List verified; create / edit not exercised |
| System | Companion-computer health | BACKEND MISSING | |
| System | ROS 2 bridge, ground power / UPS | NOT IMPLEMENTED | Shown as NOT IMPLEMENTED, never OK |

## Defects found and fixed during Phase 1

| Defect | Effect | Fix | Test |
|---|---|---|---|
| The request's transaction committed **after** the response was sent (FastAPI's default dependency scope) | A client could be told "201 Created" and get "404 does not exist" on the next call; found as a geofence created and immediately attached | `DbSession` uses `Depends(get_session, scope="function")`; FastAPI floor raised to the verified 0.141 | `tests/unit/test_commit_before_response.py` |
| Console treated an explicitly closed ring as self-intersecting | A valid boundary pasted with its closing point repeated was refused | Closing point dropped before checking, as the backend does | `frontend/tests/polygon.test.ts` (shared fixture) |
| Waypoint cache cleared on sector assignment and never reloaded | Paths generated before an assignment showed as "not loaded"; progress under-reported | Only sectors that no longer exist are dropped | E2E |
| A sector with no path showed "0 · 0 m" | Read like a measured zero-length path | Shows "no path generated" | Visual QA |

## Defects found and fixed during Phase 2

| Defect | Effect | Fix | Test |
|---|---|---|---|
| `DRONE_IDENTITY_MISMATCH` emitted when nothing answered on an endpoint | The console told the operator a wrong aircraft was on the link when there was no aircraft at all | Emitted only when a different airframe is observed | `test_silence_is_unverified_not_rejected` |
| Link-lost alert cleared on every reconnect attempt | The alert cleared and re-raised every few seconds while an aircraft was unreachable | Retries count as still lost until CONNECTED | `test_reconnect_attempt_keeps_link_lost_alert` |
| Toasts replayed persisted events after every REST re-sync | Duplicate "A safety condition was raised." toasts | Only live websocket frames raise toasts | Visual QA |
| Overview readiness rows overflowed below 1600 px | Readiness chip clipped, horizontal scrollbar | Two-line row layout | Visual QA at four resolutions |
| NOT IMPLEMENTED chip overlapped its label in health lists | Unreadable text | Column sized to content | Visual QA |

## Environment note

The C: drive of the development machine was at 100% (≈150 MB free) during
this work, which also holds the PostgreSQL data directory. Early E2E runs
failed with `ENOSPC`. Test browser profiles were moved off C: and are now
deleted after each run. The cause of the full drive was not this project.

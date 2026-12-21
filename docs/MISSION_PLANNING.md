# Mission planning

How an operator plans a mission in the console, what each step calls on the
backend, and how the workflow is tested.

## Operator workflow

Open **Planning** (key `3`). Choose a mission from the selector or press
**New**. A mission is planned in seven steps; each step header shows what the
backend holds for it, and a step whose input does not exist yet is locked.

| # | Step | What you do | Done when |
|---|---|---|---|
| 1 | Mission details | Name, description, search and delivery altitude (0–500 m AGL), maximum duration, launch point (type it or **Pick launch point on map**) | Search altitude is set |
| 2 | Search area | **Centre map at** the operating area, **Draw on map**: click to add points, drag to move, right-click to delete, or edit the coordinate table. The boundary is checked as you draw; a crossing boundary cannot be saved | Area saved (shows hectares) |
| 3 | Aircraft | Tick aircraft and **Assign**. Each shows link state, identity verification, battery and GPS as reported now | At least one assigned |
| 4 | Search sectors | Choose a count and **Generate sectors** (projected metric bands); review each resulting polygon and assign it to a scout | Every sector assigned |
| 5 | Search paths | Derive line spacing from the camera's horizontal field of view and side overlap at the search altitude, or give spacing directly; **Generate** per sector; **Review** draws the path | Every sector has a path |
| 6 | Geofence | **Draw geofence** or **Start from search area** and move the points outward; **Create and attach**; **Upload to aircraft** | One attached |
| 7 | Preflight and review | **Run preflight**, review every PASS/FAIL/UNKNOWN/WARN, acknowledge each current warning, then record operator approval of the saved plan | Approval matches the current plan and preflight evidence |

Rules worth knowing:

- **The backend is the authority.** The console's boundary check mirrors the
  backend's so mistakes show while drawing, but the backend re-validates.
  The existing mission-start endpoint re-runs preflight; there is no override.
- **To change the search area after sectors exist**, use **Clear sector plan**
  first. It is refused once any sector has been started.
- Area and sector partitioning use a locally selected projected metric CRS
  (UTM for suitable local extents, otherwise a mission-centred azimuthal
  equidistant projection). The requested count is a number of equal-area bands;
  an irregular band may yield multiple connected sector polygons, each of
  which is retained and named. The API checks coverage and overlap within a
  numerical tolerance. These projected areas are planning measurements, not
  survey-grade geodesic measurements. Frontend draft area is marked
  approximate until the backend returns the persisted area.
- For manual sectors, the backend checks validity, containment in the search
  area, overlap with existing sectors, and inclusion/exclusion fence geometry.
- Generated waypoint routes are checked segment by segment against their
  sector before replacing a saved route. Preflight rechecks assigned routes
  against the saved sector, search area, and attached fences. An irregular
  sector whose current sweep path would leave the sector must be split into
  simpler sectors first.
- Preflight keeps UNKNOWN distinct from FAIL and WARN. FAIL and UNKNOWN both
  block readiness; WARN remains visible and does not by itself block readiness.
  The operator approval endpoint requires the exact current warning IDs and a
  ready preflight. It appends an approval event to the mission timeline, bound
  to fingerprints of the persisted plan, warning set and preflight evidence.
  A changed plan or changed evidence makes the latest approval stale. Approval
  does not authorize execution (`execution_authorized` remains false).
- The existing `POST /missions/{id}/start` endpoint remains a separate,
  pre-existing execution path. It now checks the current review chain before
  dispatch, while the absence of an execution-authorization issuer makes it
  fail closed before calling the mission manager. The command service also
  refuses protected execution commands by default. Plan approval is not flight
  authorization; actual execution requires a separately reviewed issuance
  workflow and operational scope.
- Sector auto-assignment balances estimated route duration when every sector
  has an estimate, route length when all have a length, otherwise polygon area.
  The response identifies the chosen basis. This is workload distribution,
  not aircraft endurance or flight-time feasibility.
- **Leaving with an unsaved drawing asks first**, including closing the tab.
- **Sector paths are uploaded when a sector is started** in Live Ops; the
  backend has no upload-only call.
- A **VIEWER** sees every step but every action is disabled with the reason.

## Backend calls

| Step | Calls |
|---|---|
| Select | `GET /missions`, `GET /missions/{id}/map`, `GET /missions/{id}/state`, `GET /missions/{id}/sectors` |
| 1 | `POST /missions`, `PATCH /missions/{id}` |
| 2 | `PATCH /missions/{id}` with `search_area: {points: [{latitude, longitude}, …]}`; served back as GeoJSON `[lon, lat]` |
| 3 | `POST /missions/{id}/drones`; readiness from `GET /drones` and `WS /ws/fleet` |
| 4 | `POST …/sectors/auto-partition`, `POST …/sectors/{sid}/assign`, `DELETE …/sectors`, `GET /drones/registry` |
| 5 | `POST …/sectors/{sid}/waypoints`, `GET …/sectors/{sid}/waypoints` |
| 6 | `POST /geofences`, `POST /geofences/{gid}/attach/{mid}`, `POST /geofences/missions/{mid}/upload` |
| 7 | `POST /missions/{id}/preflight`, `GET /missions/{id}/review`, `POST /missions/{id}/review` |

## Tests

| Test | What it covers | Run |
|---|---|---|
| `tests/integration/test_planning_api.py` | Every planning call over HTTP against PostGIS: roles, geometry round trip, conflicts, preflight refusal | `TEST_DATABASE_URL=postgresql+asyncpg://…/<throwaway db with PostGIS> pytest tests/integration` |
| `tests/unit/test_planning_contracts.py` | Backend boundary validation on the shared cases | `pytest tests/unit` |
| `tests/unit/test_planning_geometry.py` | Metric projection, area, transformations, containment and area-preserving bands | `pytest tests/unit/test_planning_geometry.py` |
| `tests/unit/test_preflight_readiness.py` | FAIL/UNKNOWN blocking and readiness counts | `pytest tests/unit/test_preflight_readiness.py` |
| `tests/unit/test_mission_review.py` | Warning identity and preflight evidence fingerprints | `pytest tests/unit/test_mission_review.py` |
| `frontend/tests/polygon.test.ts` | Console boundary validation on the same shared cases (`tests/fixtures/polygons.json`), GeoJSON order | `cd frontend && npm test` |
| `tests/unit/test_commit_before_response.py` | A request's transaction commits before its response is sent | `pytest tests/unit` |
| `frontend/tests/e2e/planning.e2e.mjs` | The whole workflow through a real browser: 15 checks | see below |

The E2E test **writes a mission, sectors and a geofence to the target
backend's database**. Run it only against a test backend:

```bash
cd frontend
GCS_URL=http://127.0.0.1:8001/console/ \
GCS_USER=commander GCS_PASSWORD='…' \
GCS_VIEWER_USER=observer \
E2E_PROFILE_ROOT=/path/with/space \
npm run e2e:planning
```

It needs Chrome or Edge (set `BROWSER` if it is not found) and no aircraft;
with none connected it asserts that preflight refuses and launch stays
disabled. `SCREENSHOT_DIR` saves screenshots of key states and of any failure.

## Known limitations

- Aircraft cannot be un-assigned from a mission (no endpoint).
- Attaching an existing geofence from another mission is not offered.
- Auto-assignment considers assigned workload basis, but does not evaluate
  measured endurance, energy reserve, return energy, payload capability or
  aircraft-specific operating constraints.
- Planning-time route conflict analysis for simultaneous flight paths is not
  implemented. Geometric route intersection, predicted time-dependent
  conflicts and live aircraft separation are distinct analyses; none should be
  inferred from non-overlapping sectors.
- No calibrated search-aircraft energy consumption model is used to claim
  mission feasibility. Missing or stale battery data remains a preflight
  readiness issue; a percentage reading alone does not prove route endurance.
- Route generation validates the complete connecting path within a sector. A
  concave sector that requires a transit outside its boundary is rejected and
  needs manual subdivision or a future connector planner.
- The planning map does not refit after the window is resized; press **Fit**.
- Picking the launch point on the map and the tab-close guard are built but
  not exercised by the E2E test.

## Stage C part 1: mission file, automatic plan, operating mode

Status: IMPLEMENTED + TESTED in software (unit tests, no aircraft). Nothing
here is DEMONSTRATED on aircraft.

**Mission file import** — `POST /missions/{id}/boundary-import`
(multipart `file`; `?apply=false` validates only, `?apply=true` also sets the
search area and, if the file names one, the launch point). Parsing is offline
and pure (`app/core/mission_import.py`): KML, GeoJSON (RFC 7946, WGS 84 only)
and CSV with explicit `csv_latitude` / `csv_longitude` (optional `csv_role`)
columns. Ambiguous files are refused, never repaired: more than one polygon,
holes, open GeoJSON/KML rings, a non-WGS 84 CRS, self-intersection, zero area,
out-of-range coordinates, files over 1 MiB, KML with DOCTYPE/ENTITY. Unambiguous
normalisations are reported as warnings (dropped altitudes, removed repeated
vertex, closed CSV vertex list). Areas above 10 ha are a warning. Applying is
refused outside SETUP and while sectors exist, and writes a
`MISSION_BOUNDARY_IMPORTED` event with the file's SHA-256.

**Automatic plan** — `POST /missions/{id}/auto-plan` with `line_spacing_m`
(required: there is no camera model to derive it) and optional `speed_mps`.
Chains the existing equal-area partition (one sector per assigned scout),
lawnmower routes and workload-balanced allocation. The response keeps
geometry, planning, readiness (NOT_EVALUATED) and execution authorisation
(NOT_GRANTED) separate. With no linked scout, allocation is BLOCKED and the
plan is PARTIAL. Existing `auto_assign` picks among *all* connected scouts,
not only those assigned to the mission (pre-existing behaviour, unchanged).

**Operating mode** — derived from `MissionState`, never stored
(`app/services/mission_mode.py`): SETUP (DRAFT, READY), EXECUTION (PRECHECK
until terminal), DEBRIEF (terminal). Returned in `GET /missions/{id}/state`
(`mode`) and `GET /missions/{id}/setup` (also permitted actions, setup
progress and operator-input counts).

**Operator inputs** — a router-level dependency (`app/api/operator_inputs.py`)
records each mutating request made with an operator token against a mission
in EXECUTION as an `OPERATOR_INPUT` event: `SAFETY_ABORT` (abort),
`SAFETY_RECALL` (rtl-all) or `INTERVENTION` (anything else); a start request is
always recorded as `MISSION_START`. Attempts are recorded even if the endpoint
then refuses them. The intervention count is a query over these events.

**Decision log** — `GET /missions/{id}/decisions`. Planning decisions
(`SECTORS_PARTITIONED`, `ROUTE_GENERATED`, `SECTOR_ASSIGNED`,
`ALLOCATION_BLOCKED`) are written as `DECISION` events with reason, evidence
and provenance (LIVE or TEST). Orchestrator decision kinds for Stages D–G are
defined but not emitted, and the API lists them as not yet implemented.
Failed and blocked steps are recorded too: a sector whose route cannot be
generated is logged as `ROUTE_GENERATED` with outcome `FAILED`, followed by
`ALLOCATION_BLOCKED` (planning stops there, so scouts are not allocated), and
sectors left without a scout are logged as `ALLOCATION_BLOCKED`. Outcomes are
`APPLIED`, `BLOCKED`, `REJECTED` and `FAILED`.

**Route generation** — the lawnmower rows are laid on the sector shrunk 1 cm
inward (`ROUTE_EDGE_INSET_M`) and the finished route is still checked against
the original sector. Without the inset, turn points sat exactly on the edge
and a leg along a slightly tilted edge (any lat/lon rectangle once projected)
missed containment by floating-point error, so valid rectangles were refused.
Rows on a sector's own top or bottom edge are moved 1 cm inward rather than
dropped, so the strip along that edge is still searched.

**Readiness evidence** — every preflight check now carries `source`,
`observed_at` and `evidence_age_s`, and the report a `valid_until`. Aircraft
checks are dated by the aircraft's last contact (empty if never heard).
These fields are excluded from the plan-approval fingerprint.

**START MISSION** in the console is shown with every reason it is
unavailable and has no action attached; the execution-authorisation gate is
unchanged and refuses every aircraft action.

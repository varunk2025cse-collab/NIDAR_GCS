# Mission planner workspace

Status: built and rechecked 2026-12-22, uncommitted. Checked only with labelled sample data
(PREVIEW FIXTURE); there is no login, so it has not been checked against a running backend.

## What it is

The Planning page is laid out like a desktop ground-station planner, with three panes under one bar:

| Area | Shows |
|---|---|
| Context bar | mission, state, mode, data source, boundary file, validation counts, approval, execution (always "not authorised") |
| Left | eight sections, one open at a time: Mission settings, Mission area, Boundary validation, Sector generation, Fleet allocation, Search routes, Geofence, Mission validation |
| Centre | map: boundary, sectors, routes (with start/end marks and direction arrows), aircraft, launch point, geofences; click to select |
| Right | inspector for the selected boundary, sector, route or aircraft; a plan summary when nothing is selected |

The backend remains the only planner and validator. The page adds no planning,
partitioning, routing, allocation or validation logic. The existing step forms
(import, draw, auto-plan, partition, assign, waypoints, geofence, preflight,
approval) are reused unchanged.

## Backend capabilities and the APIs used

| Planning capability | Existing implementation | API | Where in the UI |
|---|---|---|---|
| Boundary import (KML, GeoJSON, CSV with named columns) | `app/core/mission_import.py` | `POST /missions/{id}/boundary-import?apply=false/true` | Mission area; result in Boundary validation and inspector |
| Boundary file record | `MISSION_BOUNDARY_IMPORTED` event | `GET /missions/{id}/setup` | context bar, inspector |
| Saved boundary, launch point, sectors, geofences | `app/api/map.py` | `GET /missions/{id}/map` | map, inspector |
| Sector generation (equal-area bands) | `search_manager.auto_partition` | `POST /missions/{id}/sectors/auto-partition` | Sector generation |
| One-step plan (partition → lawnmower → allocate) | `services/auto_planner.py` | `POST /missions/{id}/auto-plan` | Sector generation |
| Sector list, route length, duration, workload basis | `search.py::_sector_response` | `GET /missions/{id}/sectors` | tables, inspector |
| Lawnmower routes | `search_manager.generate_waypoints` | `GET/POST /missions/{id}/sectors/{sid}/waypoints` | map, Search routes, inspector |
| Allocation | `search_manager.auto_assign`, `assign` | `POST .../sectors/auto-assign`, `.../{sid}/assign` | Sector generation, Fleet allocation |
| Why a sector went where it did | decision log | `GET /missions/{id}/decisions` | Fleet allocation, inspector |
| Mission membership | `missions.assign_drones` | `POST /missions/{id}/drones`, `GET /missions/{id}/state` | Fleet allocation |
| Plan checks (geometry, fleet, safety, readiness) | `preflight.run` (read-only) | `GET /missions/{id}/review` (re-read every 15 s) | Boundary validation, Mission validation, inspector |
| Preflight run and plan approval | `missions.run_preflight`, approval | `POST /missions/{id}/preflight`, `POST /missions/{id}/review` | Mission validation |
| Geofence create/attach | `geofence_service` | `POST /geofences`, `POST /geofences/{gid}/attach/{id}` | Geofence |

## Rules the page keeps

- Check states are shown as PASS / FAIL / WARNING / UNKNOWN / NOT AVAILABLE. An unrecognised status is UNKNOWN and is never shown as PASS. No overall score is computed.
- The total route length is shown only when every sector has a backend length. The longest-sector duration is shown only when every sector has a backend estimate. Otherwise the page says "not calculated".
- The data source is the backend's own word (`safety.aircraft_source`). If it is missing, the page shows SOURCE UNKNOWN.
- Aircraft appear on the map only at positions they reported (the existing map rule).
- The layer menu lists only layers that have data.
- Map labels never sit on top of each other: labels that would collide are hidden (the marker and its tooltip stay), and aircraft tags are always kept. This also applies to Fly, Tactical and Live Ops.
- Nothing on this page commands or uploads to an aircraft. The disabled "Upload to aircraft" and "Hold to START MISSION" controls are unchanged.

## Missing backend capabilities (not invented in the UI)

- **Per-aircraft eligibility during planning:** the eligibility service runs per orchestrator task (`/tasks/{tid}/assignment-preview`), and tasks exist only after start. The inspector says so.
- **Location of import errors:** import issues carry a code and a message, but no coordinates, so a refused file cannot be marked on the map.
- **Input CRS after reload:** the input CRS is in the import event, but the setup summary does not return it. It is shown only for a file imported in this session.
- **Restricted areas other than exclusion geofences:** none exist. Exclusion fences are shown as "Restricted (keep out)".
- **Launch area as geometry:** the launch area is a queue and clearance rule, not a shape, so only the launch point is drawn.
- **Battery or endurance per route:** not provided by the planner. Nothing is shown.

## Files

- `frontend/src/workspaces/Planning.tsx`: new layout, inspector, validation and allocation views; existing step forms kept.
- `frontend/src/map/TacticalMap.tsx`: optional `plan` mode (selection, emphasis, arrows, start/end, coordinate readout, zoom buttons, layers with data only) and label decluttering for every map.
- `frontend/src/lib/planner.ts`: pure view helpers. `frontend/src/lib/searchPaths.ts`: optional route keys.
- `frontend/src/components/MissionSetup.tsx`: `onResult` callback on the file import; `showSectorTable` option on the automatic plan; styled inputs.
- `frontend/src/styles/planner.css`, imported in `main.tsx`.
- `frontend/tests/planner.test.ts`.
- `frontend/src/App.tsx`: light theme is the default unless dark was chosen. `frontend/src/styles/gcs.css`: `.tmap--light` map surface. `frontend/src/styles/cockpit.css`: scale-bar text colour.

## Recheck, 2026-12-22

A product-level recheck of the planner, run with the stateful workflow
fixture (`flow.mjs`: create mission, add aircraft, import boundary (check only),
apply it, automatic plan, select a sector by its map label, show its route,
allocation, validation, layers menu, clear the selection by clicking empty map).
All 11 steps pass at 1680×1000 and at 1366×768. The data is a labelled PREVIEW
FIXTURE / SYNTHETIC backend, not a real mission and not a running backend.

Defects found and fixed:

| Defect | Effect | Fix |
|---|---|---|
| Switching basemap (also the automatic fallback from Cached to No imagery) diffed the map style | every map overlay (area, sectors, routes, fences) was removed and never redrawn; Fly showed aircraft but no sectors | full style rebuild (`diff: false`); map effects wait for the new style's load before writing to it |
| Sector labels on the planner map could not be clicked | selecting a sector by its label did nothing | planner labels accept the pointer |
| Map did not move to a boundary preview, a newly applied area or new sectors | the area appeared mostly off-screen | the map refits when a preview appears, an area is saved or the sector count changes; never on other updates, so an operator's own view is kept |
| Sector generation listed the sectors twice | two near-identical tables | the automatic-plan result no longer repeats the table shown right below it |
| Aircraft table too wide at 1366 | route length cut off | tighter cells; no sticky header in short tables |
| Validation counts read "0 warn" | noise | zero counts are left out ("2 fail · 1 unknown · 7 pass") |
| Planner bar wrapped at 1366 | two-line header | the repeated "Execution" fact is hidden at 1500 px and below (the safety row above already says it) |
| Scale bar unreadable (dark on dark) over imagery in the light theme | scale not readable | fixed text colour on the dark box; white box on the light surface |
| Coordinate readout covered the map credits | overlap | moved to the bottom centre |

Light theme: the light theme is the default for every page. The plain map
surface (No imagery, or imagery that could not load) follows the theme: light
grey background, dark outlines and labels. Satellite and street imagery keep the
dark overlay palette, which reads better on photographs. The classic look in its
dark theme keeps the dark map.

Evidence: `run/deck-preview-20261222/planner/recheck/` (screens, scripts and
run outputs). Overlap checker: 0 overlaps on every planner screen. The one
remaining flag is on Fly ("1. D3" against its own wrapped line), a known false alarm
from inline text wrapping.

Not checked: Tactical and Live Ops with the light surface (they use the same map
component; no fixture covers them yet); any check against a running backend.

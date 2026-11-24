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
| 4 | Search sectors | Choose a count and **Generate sectors** (north–south strips); assign each to a scout | Every sector assigned |
| 5 | Search paths | Derive line spacing from the camera's horizontal field of view and side overlap at the search altitude, or give spacing directly; **Generate** per sector; **Review** draws the path | Every sector has a path |
| 6 | Geofence | **Draw geofence** or **Start from search area** and move the points outward; **Create and attach**; **Upload to aircraft** | One attached |
| 7 | Preflight and launch | **Run preflight** (reads aircraft, sends nothing). **Launch** is enabled only by a READY result less than 2 minutes old, and asks two safety acknowledgements | Launched |

Rules worth knowing:

- **The backend is the authority.** The console's boundary check mirrors the
  backend's so mistakes show while drawing, but the backend re-validates.
  Preflight is re-run by the backend on launch; there is no override.
- **To change the search area after sectors exist**, use **Clear sector plan**
  first. It is refused once any sector has been started.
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
| 7 | `POST /missions/{id}/preflight`, `POST /missions/{id}/start` |

## Tests

| Test | What it covers | Run |
|---|---|---|
| `tests/integration/test_planning_api.py` | Every planning call over HTTP against PostGIS: roles, geometry round trip, conflicts, preflight refusal | `TEST_DATABASE_URL=postgresql+asyncpg://…/<throwaway db with PostGIS> pytest tests/integration` |
| `tests/unit/test_planning_contracts.py` | Backend boundary validation on the shared cases | `pytest tests/unit` |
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
- Auto-assigning sectors to connected scouts is not offered in Planning.
- The planning map does not refit after the window is resized; press **Fit**.
- Picking the launch point on the map and the tab-close guard are built but
  not exercised by the E2E test.

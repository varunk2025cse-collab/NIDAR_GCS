# Endpoint-to-UI matrix

Which backend endpoints the console uses, where, and how each integration was
verified. Prefix `/api/v1` omitted. Status labels are defined in
[GCS_IMPLEMENTATION_INVENTORY.md](GCS_IMPLEMENTATION_INVENTORY.md).

## Mission planning (Phase 1)

| Endpoint | Console | Status | Verified by |
|---|---|---|---|
| `GET /missions` | Planning selector, Events › Missions | IMPLEMENTED AND VERIFIED | E2E |
| `POST /missions` | Planning › New mission | IMPLEMENTED AND VERIFIED | E2E, API |
| `PATCH /missions/{id}` (details) | Planning › Mission details | IMPLEMENTED AND VERIFIED | API |
| `PATCH /missions/{id}` (`search_area`) **new field** | Planning › Search area | IMPLEMENTED AND VERIFIED | E2E, API |
| `GET /missions/{id}/state` | Planning › Aircraft (assigned list), Live Ops | IMPLEMENTED AND VERIFIED | API |
| `GET /missions/{id}/map` | Every map | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /missions/{id}/drones` | Planning › Aircraft | IMPLEMENTED AND VERIFIED | E2E, API |
| `GET /drones` + `WS /ws/fleet` | Aircraft readiness everywhere | IMPLEMENTED AND VERIFIED | E2E |
| `GET /drones/registry` | Sector-to-aircraft mapping | IMPLEMENTED AND VERIFIED | API |
| `GET /missions/{id}/sectors` | Planning › Search sectors | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /missions/{id}/sectors/auto-partition` | Planning › Search sectors | IMPLEMENTED AND VERIFIED | E2E, API |
| `DELETE /missions/{id}/sectors` **new** | Planning › Clear sector plan | IMPLEMENTED AND VERIFIED | API |
| `POST /missions/{id}/sectors/{sid}/assign` | Planning › Search sectors | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /missions/{id}/sectors/auto-assign` | — | BACKEND EXISTS — UI MISSING | |
| `POST /missions/{id}/sectors/{sid}/waypoints` | Planning › Search paths | IMPLEMENTED AND VERIFIED | E2E, API |
| `GET /missions/{id}/sectors/{sid}/waypoints` **new** | Planning › Search paths, map review | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /geofences` | Planning › Geofence | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /geofences/{gid}/attach/{mid}` | Planning › Geofence | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /geofences/missions/{mid}/upload` | Planning › Geofence | HARDWARE DEPENDENCY | E2E (refusal per aircraft) |
| `GET /geofences` (list all) | — | BACKEND EXISTS — UI MISSING | Attaching an existing fence is not offered |
| `POST /missions/{id}/preflight` | Planning › Preflight | IMPLEMENTED AND VERIFIED | E2E, API |
| `POST /missions/{id}/start` | Planning › Launch | HARDWARE DEPENDENCY | API (409 PREFLIGHT_FAILED), E2E (UI gate) |

## New or changed backend contracts, and why

| Change | Why it was needed |
|---|---|
| `PolygonInput` rejects self-intersecting / degenerate rings (422) | A bow-tie search area was accepted and partitioned arbitrarily |
| `auto-partition` on a planned mission returns 409 | It raised an unhandled 500 (unique-constraint violation) |
| `DELETE /missions/{id}/sectors` | No way to re-plan sectors; refused once any sector has started |
| `PATCH /missions/{id}` accepts `search_area` | The area could only be set at creation; refused while sectors exist |
| `GET …/sectors/{sid}/waypoints`, coordinates on `WaypointResponse` | A generated path could not be reviewed |
| Request transaction commits before the response | See the inventory's defects table |

## Other workspaces

| Endpoint group | Console | Status |
|---|---|---|
| `POST /missions/{id}/pause · resume · rtl-all · abort · complete` | Live Ops | HARDWARE DEPENDENCY (state gating verified) |
| `POST /missions/{id}/sectors/{sid}/start · release`, `/sync-progress` | Live Ops | HARDWARE DEPENDENCY |
| `GET /missions/{id}/sectors/coverage` | Overview, Live Ops | IMPLEMENTED AND VERIFIED (Session) |
| `POST /drones/{id}/arm · disarm · takeoff · land · rtl · hold · goto` | Fleet, Live Ops | HARDWARE DEPENDENCY |
| `GET /drones/{id} · /health · /commands · /telemetry/history` | Fleet, Events | IMPLEMENTED BUT NOT VERIFIED (NO DATA without aircraft) |
| `GET /survivors · /survivors/{id}`, `POST …/confirm · reject · duplicate` | Survivors | IMPLEMENTED AND VERIFIED (Session) |
| `GET /deliveries · /{id} · /{id}/safety`, `POST /deliveries · /{id}/cancel` | Live Ops | IMPLEMENTED AND VERIFIED (Session) |
| `POST /deliveries/{id}/dispatch · release · confirm` | Live Ops | HARDWARE DEPENDENCY |
| `GET /alerts · /events · /audit` | Events | IMPLEMENTED AND VERIFIED (Session) |
| `POST /alerts/{id}/acknowledge` | Events | HARDWARE DEPENDENCY |
| `GET /system/health · /system/calibration · /video/*` | System, Cameras | IMPLEMENTED AND VERIFIED (Session) |
| `GET/POST/PATCH /auth/operators`, `POST /auth/password` | System | IMPLEMENTED BUT NOT VERIFIED (list verified) |
| `POST /survivors/events`, `POST /deliveries/{id}/confirm-onboard` | — | Companion-computer endpoints, not operator actions |
| `GET /deliveries/dispatcher/status`, `/survivors/summary`, `/audit/commands`, `/system/status` | — | BACKEND EXISTS — UI MISSING (not needed by current workflows) |

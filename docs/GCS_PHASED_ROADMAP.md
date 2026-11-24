# Phased roadmap

The order in which the GCS is being taken from "console that renders the
backend" to "rescue workflow that works end to end". One phase at a time;
a phase is closed only when its acceptance criteria are tested.

| Phase | Scope | Status |
|---|---|---|
| 0 | Audit; inventory, endpoint matrix, roadmap | **Done** — this document set |
| 1 | Mission planning | **Done** — all acceptance criteria tested (below) |
| 2 | Real PX4 integration: connection, identity, validated telemetry, verified commands, link-loss handling, Fleet UI (re-scoped by the Phase 2 directive; the tactical map's live-aircraft check rides on its bench session) | **Software complete and tested. Physical validation BLOCKED: no hardware. Not complete.** See [PHASE_2_PX4_INTEGRATION.md](PHASE_2_PX4_INTEGRATION.md) |
| 3 | Live Ops | Built; success paths need aircraft; re-tasking UI missing |
| 4 | Delivery | Built; blocked on energy calibration and on a payload actuator command |
| 5 | Camera centre | Built; WebRTC needs a gateway; frame capture not implemented |
| 6 | Survivor evidence | Built; evidence images need an HTTP endpoint on the companion |
| 7 | Fleet management | Built; needs aircraft |
| 8 | Events, replay, reporting | Events built; replay and PDF/KML export not implemented |
| 9 | System administration | Built; companion-computer health missing in the backend |
| 10 | Integration and hardware validation | Not started; needs the bench and an approved flight-test procedure |

Feature-level status is in [GCS_IMPLEMENTATION_INVENTORY.md](GCS_IMPLEMENTATION_INVENTORY.md).

## Phase 1 acceptance criteria

| Criterion | Result | Evidence |
|---|---|---|
| Mission creation works through the UI | PASS | E2E "mission is created and selected" |
| Mission listing and selection work | PASS | E2E (selection after reload) |
| Existing mission details load correctly | PASS | E2E (header, step summaries after reload) |
| Polygon drawing works on the MapLibre map | PASS | E2E (canvas clicks) |
| Coordinates use the backend's format and CRS | PASS | API: GeoJSON `[lon, lat]`, EPSG:4326, exact round trip |
| Geometry validation is enforced | PASS | E2E, API, shared-fixture unit tests (both validators) |
| Geometry saves and reloads correctly | PASS | E2E (page reload), API |
| Aircraft assignment uses real backend data | PASS | E2E, API |
| Aircraft readiness and identity status are visible | PASS | E2E |
| Sector auto-partition works through the UI | PASS | E2E |
| Generated sectors are visible on the map | PASS | E2E (sector labels on the map) |
| Sector assignment works where supported | PASS | E2E, API |
| Waypoint generation works and paths render | PASS | E2E, API |
| Geofence creation and attachment work | PASS | E2E, API |
| Preflight checks display actual backend results | PASS | E2E, API |
| Errors are understandable and recoverable | PASS | E2E (crossing boundary, disabled-with-reason), API (409/422 bodies) |
| No fabricated data is displayed | PASS | Readiness shows NO DATA / NOT VERIFIED with no aircraft |
| Existing application pages continue to work | PASS | Unit 292, integration 16, typecheck, build |
| Existing tests remain passing | PASS | As above |
| New tests cover the new workflow | PASS | 6 API tests, 10 unit tests, 11 frontend tests, 15-check E2E |

Last results (19 Nov 2026):

| Check | Command | Result |
|---|---|---|
| Backend unit tests | `pytest tests/unit` | 292 passed |
| Backend integration | `TEST_DATABASE_URL=… pytest tests/integration` | 16 passed |
| Lint | `ruff check app tests scripts alembic` | clean |
| Frontend types | `npm run typecheck` | clean |
| Frontend unit | `npm test` | 11 passed |
| Frontend build | `npm run build` | passes (bundle 1.48 MB; pre-existing size warning) |
| Planning E2E | `npm run e2e:planning` | 15/15 on three consecutive runs |
| Visual QA | Planning steps and dialog at 1920×1080, 1600×900, 1440×900, 1366×768 | no overflow; screenshots inspected |

## Phase 2 status (20 Nov 2026)

| Area | Result | Evidence |
|---|---|---|
| 2.1 Connection, identity gate, reconnect | Software PASS | Unit (identity status, identity enforcement); bench backend with real supervisors and no aircraft |
| 2.2 Telemetry validation and freshness | Software PASS | Unit (17 validation tests, fleet card publishing) |
| 2.3 Verified HOLD / RTL / LAND / ARM / DISARM | Software PASS | Unit (post-send evidence only, link epoch, FAILED/LINK_LOST) |
| 2.4 Failsafe and link-loss handling | Software PASS | Unit; bench backend (one held LINK_LOST alert per aircraft) |
| 2.5 Fleet UI | Software PASS | Frontend unit (command rules); visual QA at 1920×1080, 1600×900, 1440×900, 1366×768 |
| 2.6 Tests | PASS | Unit 326, integration 16, frontend 19, hardware 6 skipped; ruff, tsc and build clean |
| 2.7 Bench validation on PX4 hardware | **BLOCKED**: no flight controller attached | [PX4_BENCH_VALIDATION.md](PX4_BENCH_VALIDATION.md), all ten steps BLOCKED |

All software evidence comes from labelled test doubles or a backend with no
aircraft attached. None of it is hardware evidence. Phase 2 closes only when
the bench procedure passes on a real PX4 with its evidence recorded.

## Next: the hardware gate

Most of Phases 2–9 is already built, so the bottleneck is verification
against aircraft, not code. Recommended order:

1. **Bench session ([PX4_BENCH_VALIDATION.md](PX4_BENCH_VALIDATION.md), closes Phase 2)** with one PX4 airframe: identity,
   telemetry freshness, command acknowledgement vs completion, geofence upload.
   This turns most HARDWARE DEPENDENCY rows into verified ones.
2. **Phase 3 re-tasking**: offer "reassign" in Live Ops after a sector is
   released, using the existing assign endpoint.
3. **Phase 4 payload**: add a backend actuator command for release, and a
   delivery stage to `docs/hardware-validation.md`.
4. **Phase 5**: MediaMTX gateway on a companion computer; verify WHEP playback.
5. **Phase 8**: mission replay from persisted telemetry and timeline; KML export.

# Automatic sector reassignment

Date: 2026-11-26 · Code: `app/services/scout_availability.py`,
`app/services/sector_reassignment.py`, `app/services/reassignment_store.py`,
`app/api/reassignment.py`, `frontend/src/workspaces/Reassignment.tsx`.

Uses the existing search model — `search_sectors` (state, `progress`,
`progress_observed_at`, `attributes`), `search_assignments` (released rows are
history), `waypoints`, `missions` — plus one new table, `sector_reassignments`
(migration `0002_sector_reassignments`), for the decisions themselves. No second
sector-management system.

## 1. Scout availability state machine

```
           link degraded            no telemetry ≥ suspect_after_s, or
 AVAILABLE ───────────────► DEGRADED ─ failsafe / landing / battery condition ─► SUSPECTED_FAILURE
     ▲   ◄── healthy again ──┘                  (temporary interruption: back to AVAILABLE)  │
     │                                                                                       │ confirmed
     │ operator "return to service"                                                          ▼
 RECOVERED ◄── healthy + identity verified ≥ recovery_stable_s ── UNAVAILABLE ─► REASSIGNMENT_PENDING ─► REASSIGNED
 (old sector NOT restored)
```

| Trigger | Evidence | Confirmed when (defaults) |
|---|---|---|
| Link loss | seconds since *any* telemetry (`contact_age_s`) | suspect ≥ 5 s, **unavailable ≥ 20 s** — a missing packet never triggers |
| Autopilot failsafe | mode meaning RETURNING/LANDING (RTL, SMART_RTL, AUTO_RTL, LAND) **not** commanded by the GCS | persists ≥ 3 s |
| Unexpected landing | on the ground with unfinished work, **after having been airborne**, without a commanded land/return | persists ≥ 3 s |
| Critical battery | valid battery % ≤ `safety.battery_critical_pct` (existing GCS value, 25 %) | persists ≥ 3 s; NO DATA is never a battery failure |
| Operator | `POST /reassignment/scouts/{id}/unavailable` (reason audited) | immediate |
| Mission abort | the abort workflow returns every aircraft; nothing is reassigned | — |

Recovery: a confirmed-unavailable scout that reconnects is only `RECOVERED`
after `recovery_stable_s` (10 s) of a healthy link **and re-verified identity**.
It is never given its old sector back automatically; an operator returns it to
service (`accept-recovery`) and decides what it does next.

Configuration (`REASSIGNMENT__*`): `enabled`, `interval_s=1`,
`suspect_after_s=5`, `unavailable_after_s=20`, `confirm_condition_s=3`,
`recovery_stable_s=10`, `mode=propose|autonomous_sitl` (default `propose`),
`handover_timeout_s=60`. Timing only — no battery, altitude or fence value is
defined here.

## 2. Unfinished work (`remaining_work`)

* Frozen at the last progress **observed from telemetry** (`progress`,
  `progress_observed_at` — written by `sync_progress` only from fresh
  MISSION_CURRENT data of the assigned aircraft).
* `confirmed = floor(progress × waypoints)`. The leg the failed scout was on
  (`confirmed−1 → confirmed`) is **searched again** — its coverage is uncertain.
* No observed progress → the whole sector remains. A disconnect never counts as
  completion.
* Completed and remaining path lengths are reported; original sector and
  assignment history are preserved.

## 3. Replacement feasibility (`assess`)

Only **scouts** are candidates; D3 (DELIVERY) is never drafted into search.

| Check | PASS | Otherwise |
|---|---|---|
| MISSION_PHASE | mission is SEARCHING | FAIL when PAUSED / RTL / ABORTING / anything else (starting a plan would undo the operator's pause or return) |
| FAILED_SCOUT_CLEAR | evidence the lost scout left the area: last seen on the ground, landing or returning; or link lost with ArduPilot's GCS failsafe set to return/land, watching this GCS, *and* RescueSwarm was sending heartbeats on that link | **WARN** otherwise: it may still be flying its plan there, and no altitude separation is configured — an operator must confirm the airspace is clear. Never executed autonomously. On real D1 today this is always WARN (no heartbeat, `SYSID_MYGCS` 255) |
| ROLE | scout | FAIL |
| AVAILABILITY | AVAILABLE | FAIL |
| LINK | connected, telemetry ≤ `safety.command_requires_telemetry_age_s` | FAIL |
| IDENTITY | verified | FAIL |
| MISSION_STATE | airborne in AUTO/LOITER (in its search) | FAIL |
| COMMAND_LINK | upload + start supported by the link | **FAIL for every real aircraft today** (telemetry-only) |
| MISSION_TIME | own remaining + takeover + return fits the mission's remaining time | FAIL; BLOCKED if start time, max duration or waypoint speed unknown |
| BATTERY | calibrated energy model: battery − cost(own + takeover + return) ≥ reserve | FAIL; **WARN** if the energy model is uncalibrated (operator decides); **BLOCKED** with no valid battery data |
| GEOFENCE | every taken-over waypoint inside the mission fence | FAIL; BLOCKED with no fence loaded |
| OVERLAP | none of the taken-over waypoints inside the replacement's own sector | WARN (reported, not hidden) |

Deterministic choice: best worst-status, then least added distance, then drone id.
Any FAIL/BLOCKED → proposal **BLOCKED**, operator alerted, work preserved.

## 4. Workflow

1. Failure confirmed (state machine) → `FAILURE_CONFIRMED` audited with the evidence.
2. Progress frozen (`PROGRESS_FROZEN`), remaining work computed.
3. Candidates assessed → `PROPOSED` or `BLOCKED`, persisted, event
   `SECTOR_REASSIGNMENT_UPDATED` (mission timeline).
4. Approval: an operator (`POST /reassignment/proposals/{id}/approve`) —
   feasibility is **re-checked at approval**. `mode=autonomous_sitl` approves
   automatically only when the replacement is an ArduPilot SITL vehicle
   (`command_scope == "SITL"`) **and every check is PASS**. Real aircraft always
   need an operator — and are refused anyway at COMMAND_LINK.
5. Execution through the command service (preconditions, ACK, audit): upload
   the replacement's own remaining waypoints + the taken-over waypoints (the
   adapter reads the plan back and compares), then START (verified AUTO).
6. `AWAITING_HANDOVER` until the replacement's telemetry shows it flying the
   new plan (MISSION_CURRENT total = new plan **reported after the start**, mode
   AUTO, link up — an older report of a plan with the same length is ignored) → ownership
   moves: old assignment released with reason, new assignment row, sector
   `attributes.plan_segment` maps the combined plan back to each sector so
   `sync_progress` keeps per-sector progress correct → `HANDOVER_CONFIRMED`,
   failed scout `REASSIGNED`.
7. Any refusal/timeout → `FAILED`, ownership unchanged, work preserved.
8. GCS restart mid-execution → `INTERRUPTED` (never resumed blindly); operator
   re-evaluates.
9. Airspace conflict: if the lost scout reappears still airborne in AUTO while
   its work is being or has been handed over, a `CONFLICT` event is raised once
   (audit `RECOVERED_SCOUT_STILL_ON_OLD_PLAN`) telling the operator to hold or
   return one of them. Nothing is commanded automatically.

Decisions about a lost scout use the **last state seen while the link was up**
(the GCS clears live telemetry to NO DATA when a link drops) and its last
ArduPilot safety-config read.

## 5. API and UI

`GET /api/v1/reassignment/scouts`, `GET /reassignment/proposals?mission_id=`,
`POST /reassignment/proposals/{id}/approve|reject|reevaluate`,
`POST /reassignment/scouts/{id}/unavailable|accept-recovery`.
Live Ops → **Scouts** tab: availability with evidence (link, last telemetry,
identity, in-air, mode, battery shown as NO DATA when missing, unfinished work),
proposals with affected sectors, confirmed/remaining coverage, replacement,
added distance/time, every check, decision, audit trail, history.

## 6. Persistence and migration

Proposals (with their audit list) are stored in `sector_reassignments`.
**Migration 0002 has not been applied to any existing database** (your bench
database included). Until it is, the GCS runs normally and keeps proposals in
memory, logging `reassignment_not_persisted`. To apply (after approval):
`.venv\Scripts\python.exe -m alembic upgrade head`. Offline SQL:
`python -m alembic upgrade 0001_initial:0002_sector_reassignments --sql`.

## 7. Known limitations

* Re-tasks to one replacement per failed scout; does not split work across
  several scouts (only D1/D2 exist).
* Does not re-plan the remaining area (re-uses the remaining waypoints);
  overlap is reported, not removed.
* Progress resolution is one waypoint (MISSION_CURRENT); coverage between
  waypoints is not tracked from position telemetry.
* Not run on ArduPilot SITL or hardware (see END_TO_END_AUTONOMY_VALIDATION.md).

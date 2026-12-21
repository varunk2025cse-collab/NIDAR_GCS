# Stage E — survivor detection and intelligence: E0 audit (2026-12-20)

> **Stage E is complete (E0–E6).** The acceptance summary, item by item with evidence and limits, is in `docs/STAGE_E_SUMMARY.md`. This page keeps the audit and the per-phase detail.

Purpose: before any Stage E code, check each brief item against what already exists, list the gaps, and fix the order of work. No code was changed for this audit.

## Decisions (user, 2026-12-20)

1. **Test data.** Synthetic detection events and survivor rows are allowed in `nidar_gcs_itest` only, labelled `SYNTHETIC — INTEGRATION ONLY`. Never in the bench database or `nidar_gcs_test`.
2. **Unconfirmed survivor → automatic re-look.** The orchestrator creates a verification task to get an independent sighting. The operator confirm route is removed from the OPERATOR role. Reject and duplicate stay as ADMIN-only corrections that never count as evidence.
3. **Confirmation rule.** One multi-frame companion track = **one** sighting. Automatic confirmation needs **2 independent sightings** (different aircraft, or the same aircraft at least 30 s apart) **and** location accuracy of 30 m or better. Single-detection confirmation stays off.
4. **Processing location.** Companion only. The GCS ingests events and shows video; it runs no detection.

## Brief item by item

| # | Brief item | What exists | Gap |
|---|---|---|---|
| 1 | Live camera processing | `companion/rescueswarm_companion/camera.py` (V4L2/GStreamer/RTSP/file sources, throttled) and `pipeline.py` (per-frame stages, timed metrics). Uploading is separate from the camera loop, so a dead link never stalls it. | No run on companion hardware or real aerial footage. Decision 4: nothing to add on the GCS. |
| 2 | Human/survivor detection | `detector.py`: YOLOX ONNX (nano, s), person class. Inference proven on one COCO image only (`docs/SURVIVOR_DETECTION_VALIDATION.md`). | No aerial dataset, so no accuracy or recall claim is possible. That stays a stated limitation; detections must not be fabricated to fill it. |
| 3 | Detection confidence | Companion confidence filter (`tracking.filter_detections`, `classify`). GCS `min_confidence` 0.55 (`SurvivorConfig`). The validator records rejected detections (`record_rejected_detection`). | Companion and GCS thresholds are configured separately, and nothing checks that they agree. |
| 4 | Multi-frame confirmation | Companion `IouTracker`: an event only after `min_hits` frames (`tracking.due`). Messages carry `tracking_id`. | **The frame count is not sent** (`messages.build_message`), so the GCS can neither enforce nor record it. `independent_sightings` (`app/ai/evidence.py`) counts by aircraft and time gap, not by track. Decision 3 needs: track fields in the message, a GCS minimum-frames check, and one track = one sighting. |
| 5 | Duplicate suppression across drones | `survivor_manager._find_duplicate`: radius widened by both fixes' uncertainty (`duplicate_match_threshold_m`), time window 900 s, ingest idempotent per `(drone, detection_id)`. | **No lock.** Two aircraft reporting the same person at the same instant can both miss each other and create two survivors, which would send two deliveries. Needs a per-mission serialisation (an advisory lock or a mission-row lock) plus a concurrency test. |
| 6 | GPS geotagging | Companion `geolocate.project` (pose at capture, camera geometry). GCS `survivor_event_ingestion._resolve_position`: uses the capture pose, or live telemetry only within `max_pose_skew_s`; clock-skew correction. | Proven only by unit tests. |
| 7 | Location uncertainty | `app/ai/geolocation.py`: an explicit error budget (GPS, altitude, attitude, pixel), pessimistic default attitude error, "unknown" stays unknown. `fuse_positions` combines sightings. `max_auto_confirm_accuracy_m` is 30 m. | Matches decision 3 already. The re-look (item 8) should aim to *improve* accuracy (lower pass, nadir view) when it is worse than 30 m. |
| 8 | Automatic creation of survivor records | `ingest_detection` creates or attaches; `_try_confirm` applies the evidence rules; `detection_confirmed` refuses operator-confirmed survivors for delivery. | **Unconfirmed survivors wait for an operator** (`POST /survivors/{id}/confirm`, OPERATOR role), which contradicts decision 2. `TaskType.VERIFY_DETECTION` exists but nothing creates it. The orchestrator creates only delivery tasks, and only for detection-confirmed survivors. The D4 dispatch covers search sectors only. |
| 9 | Detection evidence and audit history | Every detection row (pose, pixel, camera, model, image reference, `evidence_sha256`, warnings); timeline events; rejected detections recorded; `GET /survivors/{id}/detections`. | No single per-survivor evidence chain showing which sightings counted, why, and under which policy version. The confirmation decision does not record the sightings it relied on. |

## Plan (proposed phases)

- **E1 — sighting evidence at the GCS.**
  - Companion message gains `track_frames` and `track_best_confidence`, with a schema version bump; older messages are accepted but count as a single frame.
  - The GCS validator refuses tracks below `min_track_frames`.
  - `independent_sightings` counts distinct tracks, not frames: the same aircraft and track is one sighting, and the same aircraft needs a gap of at least 30 s between tracks.
- **E2 — confirmation policy and roles.**
  - Confirm only on 2 or more independent sightings with accuracy of 30 m or better. The confirmation records the sighting ids and a policy version.
  - Remove confirm from the OPERATOR role; reject and duplicate become ADMIN-only. Delivery still requires `detection_confirmed`.
- **E3 — duplicate suppression under concurrency.** Serialise survivor creation per mission; test two aircraft ingesting at once.
- **E4 — automatic re-look.**
  - The orchestrator creates one `VERIFY_DETECTION` task per unconfirmed survivor. D2 chooses the aircraft (another aircraft first, or the same one after the gap).
  - A small verification pattern over the fused position, lower when accuracy is worse than 30 m, sent through the gated, journalled D4 dispatch.
  - The task completes on a new independent sighting. Otherwise it is retried (bounded), and the survivor ends `LOST` with a record. It never ends confirmed by default.
- **E5 — evidence chain.** A per-survivor record of the sightings counted, the ones rejected and why, the policy version and the timeline, exposed read-only.
- **E6 — tests and docs.**
  - Unit tests for every rule.
  - Integration tests on `nidar_gcs_itest` with `SYNTHETIC — INTEGRATION ONLY` rows: creation, dedupe across aircraft, concurrency, confirmation, re-look, audit.
  - Protected-database fingerprints taken before and after.

Unchanged throughout: the execution gate (every re-look dispatch is refused in this build, as in D4), no MAVLink, no SITL, no bench writes, and no fabricated detection presented as real evidence.

## E1 — sighting evidence at the GCS (done 2026-12-20)

- **Companion** (`messages.build_message`, `pipeline.py`): message schema **v2** adds `track_frames` (the tracker's `hits`) and `track_best_confidence`. `track_frames` is a required argument, so no caller can send a silent default.
- **Request schema** (`app/schemas/survivor.py`): accepts versions 0, 1 and 2. Version 2 requires `tracking_id` and `track_frames` (at least 1), with `track_best_confidence` between 0 and 1.
- **Validator** (`DetectionValidator`, setting `SURVIVOR__MIN_TRACK_FRAMES`, default 3): a reported track shorter than the minimum is refused as `TRACK_TOO_SHORT` and recorded as a rejected detection. No track information at all is not refused: the detection is kept and the ingest result warns "Not counted as a sighting".
- **Sighting count** (`app/ai/evidence.py`):
  - `sighting_track` decides whether a stored detection counts;
  - `independent_track_sightings` counts one sighting per track (dated by its first detection), then applies the 30 s per-aircraft gap;
  - `SurvivorManager.independent_sightings` reads the stored payload, so no migration was needed.
- **Bug found and fixed (older than E1)** in `SurvivorManager._attach_observation`: each attached sighting was fused **twice** (autoflush had already put it in the query, then it was appended again). That inflated `observation_count` and overstated the location accuracy: two 50 m fixes came out at 28.9 m, under the 30 m limit, and **auto-confirmed**. Now flushed once and fused exactly once.
- **Tests**:
  - unit: `tests/unit/test_e1_track_sightings.py` (19 tests), plus updates to `test_survivor_detail_sightings.py` (one new test), `test_companion_to_gcs.py` and the companion's own `test_companion.py`;
  - integration on `nidar_gcs_itest` with `SYNTHETIC — INTEGRATION ONLY` rows: `tests/integration/test_e1_track_sightings.py` (5 tests: a JSONB round trip of the track fields, one track = one sighting, confirmation by a second aircraft, no-track detections never count, the split-track and revisit gap, the double-fusion regression). With the old duplicate line put back, 3 of the 5 fail.
- **Open, for E2.** Position fusion (`fuse_positions`) treats every frame as independent, so many updates from **one** track shrink the stated uncertainty even though their errors are correlated (same GPS bias, same attitude error). For example, four updates of one 40 m track fuse to 20 m. Recommendation: fuse per track first (one position per track at its own accuracy), then across tracks.

## E2 — confirmation policy, per-track fusion, roles (done 2026-12-20)

- **Per-track fusion** (`fuse_tracks`, `fusion_track_key`; used by `SurvivorManager._attach_observation`):
  - within a track, the accuracy is that of its best frame, never better; tracks are then fused as independent;
  - untracked detections are grouped per aircraft.
  - This closes the open E1 item. Example: four 45 m updates of one track plus one 45 m track from another aircraft used to fuse to about 20 m and confirm. Now they fuse to 31.8 m, and the survivor stays unconfirmed.
- **Confirmation rule**: unchanged in substance. It needs 2 counted sightings (E1) **and** fused accuracy of 30 m or better; single-detection confirmation stays off by default. What changed is that the confirmation now records its evidence in the timeline (`data.evidence`):
  - the policy version `E2-confirmation-1` and the route;
  - the counted and required sightings;
  - the accuracy against the limit;
  - each counted sighting, with its aircraft, track, first time and detection ids (`counted_sightings`, `SurvivorManager.sighting_evidence`).
- **Roles**: confirm, reject and duplicate are ADMIN-only on the server (`AdminPrincipal`) and in the console (`Survivors.tsx`).
  - The confirm dialog used to say confirmation "makes this person eligible for an aid delivery". That was already false, because `detection_confirmed` refuses operator confirmations. It now says plainly that an administrator confirmation is not evidence and creates no delivery.
- **Tests**:
  - unit: `tests/unit/test_e2_confirmation.py` (13 tests: fusion, the track grouping key, the counted sightings, and the route dependencies requiring ADMIN);
  - integration on `nidar_gcs_itest` (3 more in `tests/integration/test_e1_track_sightings.py`, 8 in total): many updates cannot buy a confirmation; the confirmation records its sightings and policy, and they match the stored detections; an administrator confirmation is never detection evidence (a synthetic admin row with a non-login password marker);
  - frontend: typecheck clean, 115/115.
  - The per-track test fails against the pre-E2 manager (one track alone came out at 22.5 m instead of 45 m).
- **Not changed**: `mark_duplicate` moves detections but not their `SurvivorObservation` rows, and does not re-fuse the primary record's position. Addressed in E3: observations now move too, and merged rows are kept out of fusion and sighting counts.

## E3 — duplicate suppression under concurrency, admin merges (done 2026-12-20)

- **Race closed**: two aircraft reporting the same person at the same moment could both miss each other's uncommitted record. Both then created a survivor, or one failed with a `uq_survivors_code` violation.
  - `SurvivorManager.ingest_detection` and `mark_duplicate` now take a per-mission transaction-scoped advisory lock: `pg_advisory_xact_lock(SURVIVOR_LOCK_NAMESPACE, hashtext(mission_id))`.
  - The lock serialises the duplicate search, the code allocation and the insert for one mission. It is released at commit or rollback. Other missions are not blocked.
  - The lock is taken on PostgreSQL only; there is no lock on other dialects (the unit-test stand-ins).
- **Admin merge (`mark_duplicate`) is a record correction, never evidence**:
  - The secondary's detections move to the primary, marked with `payload["merged"]` and `is_duplicate_of_existing=True`. Its observations move too, as `observation_type="MERGED"`.
  - Merged detections are skipped by `sighting_evidence`, and MERGED observations are left out of position fusion. A merge therefore cannot add a counted sighting, improve the primary's accuracy or confirm it. Nothing is deleted, so the history stays visible.
  - The secondary goes to DUPLICATE with `data.evidence = {merged_into, moved_detections, moved_observations, counts_as_evidence: false}`.
  - Refused with a conflict: a merge into itself, a merge across missions, and a merge into a DUPLICATE, REJECTED or CANCELLED record.
- **Tests** (integration on `nidar_gcs_itest`; 4 more in `tests/integration/test_e1_track_sightings.py`, 12 in total):
  - two aircraft reporting one person at once give one record;
  - two people reported at once get distinct codes;
  - an admin merge keeps the history but is never evidence;
  - a merge into a closed record is refused.
  - The race tests hold both ingests at the duplicate search with a barrier. Against the pre-E3 manager both fail with a `uq_survivors_code` violation. Against the pre-E3 manager the merge test also fails: the merge added a counted sighting.
- **Not changed (policy trade-off)**: the duplicate radius is widened by both fixes' uncertainty. With poor fixes, two people close together can still be merged into one record.

## E4 — automatic re-look (done 2026-12-20)

A survivor still `VALIDATING` gets one `VERIFY_DETECTION` task, so no person is asked to confirm it. The re-look never confirms anything: only a new counted sighting (the E1 rules) can.

- **Creation** (`MissionOrchestrator._relook_work`): only while the mission is SEARCHING, which is the only state in which a dispatch is sent. The task records:
  - who has sighted the survivor (`seen_by`);
  - the sightings that already count (`sightings_before`);
  - the fix accuracy;
  - the attempt number.
  - The policy version is `E4-relook-1`.
- **Who flies it**: D2 alone decides eligibility (`AssignmentService.preview`). Among D2's ranked eligible aircraft, one that has not sighted the survivor is preferred (`choose_relook_aircraft`), and D2 re-judges that choice (`recommend_for`). If every eligible aircraft has already sighted it, the best one revisits; that revisit counts only after the 30 s independence gap. With no eligible aircraft the task waits, and the wait is explained once.
- **What is flown** (`app/services/relook.py`, `_add_relook`):
  - the pattern is the fix, then the four corners of a square centred on it, closing on the first corner (6 items);
  - the half-side follows the accuracy, clamped to 10–60 m; an unknown accuracy is treated as the worst case;
  - a fix worse than the confirmation limit is flown lower: two thirds of the search altitude, not below 15 m and never above the search altitude;
  - D2 costs the task from the same pattern (`eligibility_facts.task_facts`).
- **How it is sent**: only through the gated, journalled D4 dispatch. Before anything is sent, every point must be shown INSIDE or NEAR_BOUNDARY of the mission fence at the planned altitude. No geofence service, no fence loaded (UNKNOWN), or any point outside → the plan is refused and nothing is sent.
  - The dispatch verifies from telemetry as in D4. The task goes IN_PROGRESS when telemetry shows the aircraft in its segment.
  - A re-look can also be queued behind an active sector (as D4 follow-on work, calibrated energy model only), and is then promoted on the same evidence.
- **How it ends** (`_follow_relooks`):
  - survivor confirmed while the re-look was being flown → COMPLETED; confirmed, merged, rejected or cancelled before it flew → CANCELLED;
  - a new counted sighting → COMPLETED if flown, otherwise CANCELLED;
  - dispatch refused (BLOCKED), not resolved within `relook_timeout_s` (900 s), or flown with no new sighting within `relook_grace_s` (30 s) → FAILED.
- **Bounded**:
  - a failed re-look is retried through the task service (FAILED → PENDING, counted on the task). There is never more than one open re-look per survivor (the existing unique index);
  - after `relook_max_attempts` (2; never more than the task service's retry limit allows), the survivor is recorded **LOST**. The record lists every attempt with its outcome, says `counts_as_evidence: false`, and is written as a `RELOOK_EXHAUSTED` decision; the task is cancelled;
  - a refused re-look never raises "Abort/Recall required": re-look tasks are left out of the generic retry path.
- **A new detection reopens a LOST survivor**: it goes LOST → DETECTED with `attributes.reopened_at`, the detection rules run again, and attempts count again from the reopening. Before this, a LOST survivor that was seen again could never be confirmed.
- **Lost aircraft**: a re-look taken off a lost aircraft keeps the recovery record on the task (a re-look has no sector), and waits for the same airspace evidence as released sector work.
- **Tests**:
  - unit: `tests/unit/test_e4_relook.py` (13 tests: geometry, altitude, new sightings, aircraft preference, timeouts, configuration defaults);
  - integration on `nidar_gcs_itest`: `tests/integration/test_e4_relook.py` (9 tests);
    - the production gate refuses every re-look: bounded attempts, then LOST with the record, nothing sent and no execution record; then a new sighting reopens and confirms;
    - an aircraft that has not sighted the survivor is preferred; the same aircraft revisits when it is the only eligible one;
    - the journalled dispatch is verified from telemetry, and only the new sighting confirms the survivor;
    - flown with no sighting → failed after the grace, then retried, with no stale plan marker; a poor fix is flown lower and wider;
    - waiting for an aircraft → times out;
    - three fence cases: no service, no fence loaded, outside.
  - **Regression proof**: with the preference removed, or with the fence check removed, 6 of the 9 tests fail.
  - The existing D2/D3/D4 and E1–E3 integration suites are unchanged and still pass.
- **Limits**:
  - In this build the execution gate refuses every re-look, so on real hardware every unconfirmed survivor ends LOST after two refused attempts, about one retry cooldown apart.
  - With the uncalibrated energy model, a re-look can only go to an aircraft that holds no other task; busy scouts never queue one.
  - No plan readback (the D4 limit).
  - The pattern geometry is a code constant, not field-tuned. Nobody has measured detection quality from aerial footage.

## E5 — per-survivor evidence chain (done 2026-12-20)

`GET /survivors/{id}/evidence` answers "why is this survivor in this state?" from what is stored. It is read-only: viewer role, GET only, and nothing is judged or written.

- **Every detection on the record is labelled** (`app/ai/evidence.py`, `classify_detections`) by the same rules confirmation uses:
  - COUNTED: `SIGHTING_START`, or `SAME_TRACK` (a later frame of a counted track);
  - NOT_COUNTED, with a reason: `REFUSED`, `MERGED` (an admin merge, never evidence), `NO_TRACK`, `NO_FRAME_COUNT` (an older message; unknown stays unknown), `TRACK_TOO_SHORT`, or `WITHIN_GAP` (a split track on the same aircraft).
  - A randomised unit test checks, over 300 records, that the classifier and the confirmation count can never disagree.
- **Verdict**:
  - the counted sightings against the number required;
  - for an open record only, what the rules still need, in words (more sightings, or a better or known accuracy);
  - the confirmation and its source. `OPERATOR` is an administrator correction and is shown as "not detection evidence".
- **Also in the chain**:
  - the counted sightings, with the companion's detection ids (the same ids the confirmation record holds);
  - the policy and its thresholds (`E2-confirmation-1`, `E4-relook-1`);
  - every automatic re-look attempt with its outcome;
  - merges in both directions;
  - refused detections near the record. These are never linked to it and are shown only as context, so a misbehaving perception stack is visible. The radius is the duplicate radius plus the fix accuracy, over the duplicate window.
  - the timeline: every event and decision recorded against the record and against records merged into it, capped at 500 entries with a truncation flag.
- **Console**: an "Evidence chain" panel in the survivor review (`Survivors.tsx`, `chainVerdict` in `frontend/src/lib/evidence.ts`). It shows the verdict, each detection's status and reason, the re-looks, refused detections nearby and the timeline.
- **Tests**:
  - unit: `tests/unit/test_e5_evidence_chain.py` (11 tests: every code, the randomised agreement check, missing-evidence wording, the route being GET-only behind the viewer role);
  - integration on `nidar_gcs_itest`: `tests/integration/test_e5_evidence_chain.py` (4 tests):
    - every detection labelled, plus a refused detection nearby;
    - the chain matches the confirmation the GCS recorded;
    - an admin merge and an admin confirmation are shown as corrections;
    - re-look attempts, LOST and reopening appear in the chain;
    - each test also asserts that building the chain writes nothing;
  - frontend: `tests/evidenceChain.test.ts` (5 tests).
- **Not verified visually**: the panel was not rendered in a browser. The isolated UI database (`nidar_gcs_test`) holds no survivors, and synthetic survivors are not allowed there. It is checked by typecheck and the wording tests only.
- **Limits**:
  - A refused detection is linked to a record only by proximity in place and time, and the chain labels it that way.
  - Who an operator id belongs to is not resolved, only the id.

## Known limits before starting

- There is no aerial footage or companion hardware, so detection quality (recall, false positives) cannot be measured in this environment. Stage E can only make the GCS rules correct and auditable.
- The re-look dispatch reuses the D4 path, so it has the D4 limits: the gate refuses it in this build, and there is no plan readback.

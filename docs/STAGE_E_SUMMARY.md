# Stage E — survivor detection and intelligence: acceptance summary (2026-12-20)

Stage E is complete in software (E0–E6). This page checks every item of the Stage E brief against what was built and the evidence for it, and states what is **not** proven. Phase detail is in `docs/STAGE_E_E0_AUDIT.md`. Detection behaviour for operators is described in `docs/SURVIVOR_DETECTION_IMPLEMENTATION.md`.

**Headline limits.**
- There is no aerial footage and no companion hardware, so detection quality (recall, false positives) is **unmeasured**.
- The execution gate refuses every flight command in this build, so the automatic re-look is never flown, and an unconfirmed survivor ends `LOST` after its attempts.
- Everything below was proven with synthetic data in `nidar_gcs_itest` and with unit tests.

## Decisions it was built to (user, 2026-12-20)

1. Synthetic detection and survivor rows are allowed in `nidar_gcs_itest` only, labelled `SYNTHETIC — INTEGRATION ONLY`.
2. An unconfirmed survivor gets an automatic re-look; no operator confirmation. Confirm, reject and duplicate are ADMIN-only corrections, never evidence.
3. One multi-frame companion track = one sighting. Automatic confirmation needs 2 independent sightings **and** location accuracy of 30 m or better. Single-detection confirmation is off.
4. Detection runs on the companion only; the GCS ingests events.

## Brief item by item

| # | Brief item | Built / where | Evidence | Not proven |
|---|---|---|---|---|
| 1 | Live camera processing | Companion `camera.py` + `pipeline.py` (pre-existing; decision 4: nothing added on the GCS). | Companion suite, 27 tests. | No run on companion hardware or aerial footage. |
| 2 | Human/survivor detection | Companion YOLOX ONNX person detector (pre-existing). The GCS never invents a detection. | Companion suite; inference shown on one COCO image (`SURVIVOR_DETECTION_VALIDATION.md`). | **Accuracy and recall unmeasured**: no aerial dataset. |
| 3 | Detection confidence | Companion sends at score ≥ 0.25 and labels its detections; GCS refuses < 0.55 and **records** each refusal. E6 added a guard that the two sides agree. | `test_e6_companion_gcs_agreement.py` (2 tests: tracker `min_hits` = GCS `min_track_frames`; companion `min_score` ≤ GCS `min_confidence`, checked on both the defaults and the deployment example). | Threshold values not tuned on real footage. |
| 4 | Multi-frame confirmation | **E1**: message schema v2 carries `track_frames` and `track_best_confidence`; the GCS refuses tracks under 3 frames (`TRACK_TOO_SHORT`); one track = one sighting; same aircraft counts again only 30 s later. **E2**: the confirmation needs 2 counted sightings and accuracy of 30 m or better, and records its evidence (`E2-confirmation-1`). | Unit `test_e1_track_sightings.py` (19), `test_e2_confirmation.py` (13); integration `test_e1_track_sightings.py`. **E1 also fixed an older bug**: each sighting was fused twice, overstating accuracy and confirming falsely. The fix is regression-proven. | — |
| 5 | Duplicate suppression across drones | **E3**: a per-mission PostgreSQL advisory lock serialises ingest and merge; an admin merge moves history but never counts as evidence. | 4 integration tests. Both race tests fail without the lock (`uq_survivors_code`). | The radius is widened by uncertainty, so two people close together with poor fixes can merge (policy trade-off, kept). |
| 6 | GPS geotagging | Companion projection from the capture pose; GCS uses the capture pose, or live telemetry only within the skew limit (pre-existing). | Unit tests. | Not shown on real flights. |
| 7 | Location uncertainty estimation | Explicit error budget; unknown stays unknown. **E2**: per-track fusion, where a track is only as accurate as its best frame, so many frames cannot buy accuracy. **E4**: a poor fix is re-looked lower and wider. | `test_e2_confirmation.py`; integration test proving many updates cannot buy a confirmation; `test_e4_relook.py` (poor fix flown at 20 m over a 45 m box). | Error budget not calibrated against surveyed ground truth. |
| 8 | Automatic creation of survivor records | Records created and attached automatically. **E2**: no operator confirmation route. **E4**: automatic re-look (`VERIFY_DETECTION`):<br>• D2 decides eligibility, and an aircraft that has not sighted the survivor is preferred;<br>• flown only via the gated, journalled D4 dispatch, and only inside the fence;<br>• bounded attempts, then `LOST` with a record;<br>• a new detection reopens a LOST record. | Unit `test_e4_relook.py` (13); integration `test_e4_relook.py` (9). With the preference or the fence check removed, 6 of the 9 fail. | **Never flown**: the gate refuses every re-look in this build. With the uncalibrated energy model, only an aircraft holding no other task can take one. |
| 9 | Detection evidence and audit history | **E2**: confirmation records its sightings and detection ids. **E5**: `GET /survivors/{id}/evidence` (read-only, viewer role) labels every detection as counted or not, with the reason, plus what confirmation still needs, re-looks, merges, refused detections nearby and the timeline. A console "Evidence chain" panel shows it. | Unit `test_e5_evidence_chain.py` (11, including a randomised check that the chain never disagrees with the confirmation count); integration `test_e5_evidence_chain.py` (4, each asserting that it writes nothing); frontend `evidenceChain.test.ts` (5). | The console panel was not rendered in a browser: `nidar_gcs_test` has no survivors and synthetic ones are not allowed there. |

## What changed (by phase)

| Phase | Main files |
|---|---|
| E1 | `companion/rescueswarm_companion/{__init__,messages,pipeline}.py`, `app/schemas/survivor.py`, `app/core/config.py`, `app/ai/{detection_validator,survivor_event_ingestion,evidence}.py`, `app/api/survivors.py`, `app/services/survivor_manager.py` |
| E2 | `app/ai/{geolocation,evidence}.py`, `app/services/survivor_manager.py`, `app/api/survivors.py` (ADMIN-only corrections), `frontend/src/workspaces/Survivors.tsx` |
| E3 | `app/services/survivor_manager.py` (advisory lock, merge semantics) |
| E4 | `app/services/relook.py` (new), `app/services/orchestrator.py`, `app/services/eligibility_facts.py`, `app/services/task_service.py` (`relook` annotation key), `app/services/survivor_manager.py` (reopen), `app/core/config.py`, `app/container.py` |
| E5 | `app/ai/evidence.py` (classifier), `app/services/survivor_evidence_chain.py` (new), `app/schemas/survivor.py`, `app/api/survivors.py`, `frontend/src/{api/types.ts,api/client.ts,lib/evidence.ts,workspaces/Survivors.tsx}` |
| E6 | `tests/unit/test_e6_companion_gcs_agreement.py`, this page |

No database migration was needed for Stage E. JSONB fields and existing columns carry the new evidence.

## Final verification (E6, 2026-12-20)

| Check | Result |
|---|---|
| Integration on `nidar_gcs_itest` (127.0.0.1:5432, PostGIS 3.6.2; identity verified): D3, D4, orchestrator assignment and lifecycle, E1–E3, E4, E5 | **112 passed** |
| Unit suite | **1092 passed**; 3 failed and 19 errors, all from the baseline set (none new) |
| Companion suite | 27 passed |
| Frontend | typecheck clean; **120 passed** |
| Bench and `nidar_gcs_test` snapshots before and after E6 | **unchanged** (identical to the pre-Stage-E reference) |

The baseline unit failures are the same set as before Stage E: `test_hardware_setup`, two `test_planning_contracts` tests, and the setup errors in `test_ardupilot_fleet_sim`, `test_sector_reassignment`, `test_end_to_end_autonomy_sim` and `test_planning_geometry`. Not run, by standing instruction: `tests/integration/test_persistence.py` and `test_planning_api.py`.

## Post-acceptance audit and remediation (2026-12-20)

An independent audit after E6 returned **NOT ACCEPTED**. It found one Stage E defect that this summary had not shown:

- **Duplicate suppression could be beaten by a late report.** A buffered detection (accepted up to 1800 s old) overwrote the record's `last_observed_at`, pushing it back in time and out of the 900 s duplicate window, so the next live sighting of the same person opened a second survivor. It was reproduced on `nidar_gcs_itest`.
- **Fixed (R-1):** the observed span only widens. `last_observed_at` moves forward only, `first_detected_at` moves back only, and the duplicate window applies at both ends of the span. Tests: `test_a_late_buffered_report_never_moves_the_record_back_in_time` and `test_the_duplicate_window_applies_before_the_first_sighting_too`. Both fail on the old code.

The orchestrator items from the same audit (R-2, R-3, R-5) are recorded in `docs/ORCHESTRATOR.md`.

Verification after remediation:

| Check | Result |
|---|---|
| Unit suite | **1121 passed**. Not passing: 3 baseline failures, the baseline `test_planning_geometry` collection error, and `test_end_to_end_autonomy_sim`, which now fails because Pillow is missing from `.venv312` |
| Integration, same 7 files on `nidar_gcs_itest` | **116 passed** on a clean run. Two earlier full runs each had one different test fail (a D4 queue test, an E5 re-look test); each passes repeatedly on its own. **Intermittent; cause not yet found** |
| Companion / frontend | 27 passed / typecheck clean, 120 passed |

## Safety throughout Stage E

- `ENABLE_DRONE_CONNECTIONS=false`; no serial or UDP endpoint opened, no MAVLink sent, no SITL started.
- The execution gate is unchanged: in the integration tests, every re-look dispatch met the production gate refusal and nothing was sent.
- No change to `.env`, credentials, aircraft, camera or security configuration. The bench and `nidar_gcs_test` were not written to.
- No survivor was invented outside `nidar_gcs_itest`; every synthetic row is labelled.
- An administrator action is never detection evidence. No delivery is created from one, and the evidence chain says so.
- Nothing committed to git.

## Open items (after Stage E)

1. **Field validation**: aerial footage and companion hardware, to measure recall and false positives and to calibrate the geolocation error budget and thresholds.
2. **Execution authorisation**: until it is granted (a separate, approved step), re-looks cannot fly and unconfirmed survivors end `LOST`.
3. **Energy model calibration**: needed before a busy scout can take a re-look as follow-on work.
4. D4 warnings W-1, W-5, W-6, W-8 and the ranking half of W-9 are open (W-4, W-7 and auto-rejoin health remediated; register in `docs/ORCHESTRATOR.md`). The one-click start path has no post-start readback yet.
5. ~~A browser check of the Evidence chain panel~~ Done 2026-12-21 on `nidar_gcs_itest` (synthetic S001 confirmed by two aircraft, S002 one sighting with a pending re-look). Both render as intended. The check found that the survivor detail API returned the companion's track, status and camera as null (the detections were dumped and re-validated without the raw event). Fixed in `app/api/survivors.py`; test `tests/unit/test_survivor_detail_response.py`.
6. User-side, from earlier stages: deactivate `audit_operator`; change the `uitest_admin` password; rotate the JWT secret, companion API keys and video gateway password.

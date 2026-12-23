/**
 * Camera tile state and detection overlay selection. Inputs are hand-written
 * test cases, not camera output.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import type { RecentDetection } from "../src/api/types.ts";
import { containRect, displayState, overlayMarks, OVERLAY_MAX_AGE_S } from "../src/lib/videoState.ts";

const live = { state: "LIVE" as const, detail: "Gateway is receiving media." };
const unreachable = { state: "SOURCE_UNREACHABLE" as const, detail: "nothing publishing" };

test("LIVE only when this browser decodes frames", () => {
  // The gateway saying LIVE is not enough on its own.
  assert.equal(displayState(live, { state: "CONNECTING", detail: null }).state, "CONNECTING");
  assert.equal(displayState(live, { state: "PLAYING", detail: null }).state, "LIVE");
  assert.equal(displayState(null, { state: "PLAYING_UNMEASURED", detail: null }).label, "LIVE · UNMEASURED");
});

test("the backend explains a missing picture", () => {
  assert.equal(displayState(unreachable, { state: "CONNECTING", detail: null }).state, "SOURCE_UNREACHABLE");
  assert.equal(displayState(unreachable, { state: "FAILED", detail: "x" }).state, "SOURCE_UNREACHABLE");
  assert.equal(displayState({ state: "PLAYBACK_ERROR", detail: "401" }, { state: "RECONNECTING", detail: null }).state, "PLAYBACK_ERROR");
  assert.equal(displayState({ state: "STALE", detail: "silent" }, { state: "CONNECTING", detail: null }).state, "STALE");
});

test("player failures and stalls", () => {
  assert.equal(displayState(live, { state: "FAILED", detail: "ICE failed" }).state, "PLAYBACK_ERROR");
  assert.equal(displayState(live, { state: "FAILED", detail: "ICE failed" }).detail, "ICE failed");
  assert.equal(displayState(live, { state: "STALLED", detail: "No frame for 4s" }).state, "STALE");
  assert.equal(displayState(live, { state: "UNSUPPORTED", detail: "no HLS" }).state, "PLAYBACK_ERROR");
  assert.equal(displayState(live, { state: "PAUSED", detail: null }).state, "PAUSED");
});

test("no playback configured", () => {
  const nc = { state: "NOT_CONFIGURED" as const, detail: "No playback gateway is configured for this camera." };
  assert.equal(displayState(nc, { state: "UNCONFIGURED", detail: null }).state, "NOT_CONFIGURED");
  assert.equal(displayState(unreachable, { state: "UNCONFIGURED", detail: null }).state, "SOURCE_UNREACHABLE");
  assert.equal(displayState(undefined, { state: "UNCONFIGURED", detail: null }).state, "NOT_CONFIGURED");
  // A backend note about another stage is not given as the reason for NOT CONFIGURED.
  const reachable = displayState({ state: "CONNECTING", detail: "gateway has not reported frames" }, { state: "UNCONFIGURED", detail: null });
  assert.equal(reachable.state, "NOT_CONFIGURED");
  assert.equal(reachable.detail, "No browser playback is configured for this camera. Backend: gateway has not reported frames.");
});

function det(over: Partial<RecentDetection> = {}): RecentDetection {
  return {
    detection_id: "id-1",
    external_detection_id: "DET-1",
    drone_id: "D1",
    camera_id: "d1-thermal",
    survivor_id: "s-1",
    accepted: true,
    rejection_reason: null,
    confidence: 0.9,
    detected_at: "2026-11-25T10:00:00Z",
    received_at: "2026-11-25T10:00:00Z",
    age_s: 1,
    pixel_x: 320,
    pixel_y: 240,
    image_width: 640,
    image_height: 480,
    bbox: null,
    model_name: "test",
    image_reference: null,
    ...over,
  };
}

test("overlay draws only accepted, attributed, recent detections with pixels", () => {
  const marks = overlayMarks([det()], "d1-thermal", 0);
  assert.equal(marks.length, 1);
  assert.deepEqual([marks[0]!.x, marks[0]!.y, marks[0]!.w], [0.5, 0.5, null]);

  assert.equal(overlayMarks([det()], "d1-front", 0).length, 0, "other camera");
  assert.equal(overlayMarks([det({ camera_id: null })], "d1-thermal", 0).length, 0, "unattributed");
  assert.equal(overlayMarks([det({ accepted: false })], "d1-thermal", 0).length, 0, "rejected");
  assert.equal(overlayMarks([det({ pixel_x: null })], "d1-thermal", 0).length, 0, "no pixel");
  assert.equal(overlayMarks([det({ image_width: null })], "d1-thermal", 0).length, 0, "no image size");
  assert.equal(overlayMarks([det({ pixel_x: 9999 })], "d1-thermal", 0).length, 0, "outside the image");
  assert.equal(overlayMarks([det({ age_s: OVERLAY_MAX_AGE_S - 1 })], "d1-thermal", 2).length, 0, "aged since fetch");
});

test("overlay uses the bounding box when one is sent", () => {
  const [m] = overlayMarks([det({ bbox: [64, 48, 128, 96] })], "d1-thermal", 0);
  assert.deepEqual([m!.x, m!.y, m!.w, m!.h], [0.1, 0.1, 0.2, 0.2]);
  assert.equal(overlayMarks([det({ bbox: [600, 48, 128, 96] })], "d1-thermal", 0).length, 0, "box past the edge");
});

test("overlay follows the letterboxed picture", () => {
  // 16:9 picture in a 4:3 box: bars top and bottom.
  assert.deepEqual(containRect(800, 600, 1280, 720), { left: 0, top: 75, width: 800, height: 450 });
  // 4:3 picture in a 16:9 box: bars left and right.
  assert.deepEqual(containRect(1600, 900, 640, 480), { left: 200, top: 0, width: 1200, height: 900 });
});

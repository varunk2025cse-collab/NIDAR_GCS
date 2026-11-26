/**
 * Survivor corroboration as the console states it: independent sightings by
 * the backend's rule, never a raw count of detections. Inputs are hand-written.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import type { DetectionRecord } from "../src/api/types.ts";
import { corroboration, independentSightings, viewableImage } from "../src/lib/evidence.ts";

const T0 = Date.parse("2026-11-26T10:00:00Z");
const at = (s: number) => new Date(T0 + s * 1000).toISOString();

function det(drone: string | null, seconds: number, accepted = true, image_reference: string | null = null): DetectionRecord {
  return {
    id: `${drone}-${seconds}`, external_detection_id: `x-${drone}-${seconds}`, drone_id: drone, source: "COMPANION",
    detected_at: at(seconds), received_at: at(seconds), confidence: 0.7, estimated_accuracy_m: 8,
    geolocation_method: null, accepted, rejection_reason: accepted ? null : "outside area",
    is_duplicate_of_existing: false, duplicate_distance_m: null, model_name: null, model_version: null,
    image_reference, pixel_x: null, pixel_y: null, image_width: null, image_height: null, camera_metadata: {},
  };
}

test("frames from one pass are one sighting, a revisit after the gap is another", () => {
  const s = (drone: string, sec: number) => ({ drone, at: T0 + sec * 1000 });
  assert.equal(independentSightings([s("D1", 0), s("D1", 0.5), s("D1", 1)], 30), 1);
  assert.equal(independentSightings([s("D1", 0), s("D1", 29.9)], 30), 1);
  assert.equal(independentSightings([s("D1", 0), s("D1", 30)], 30), 2);
  assert.equal(independentSightings([s("D1", 0), s("D2", 0.2)], 30), 2, "different aircraft always count");
  // counted relative to the last *counted* sighting, not the last frame
  assert.equal(independentSightings([s("D1", 0), s("D1", 20), s("D1", 40)], 30), 2);
});

test("two quick detections from one aircraft do not corroborate (was shown PRESENT)", () => {
  const c = corroboration({ detections: [det("D2", 0), det("D2", 0.5)] });
  assert.equal(c.accepted, 2);
  assert.equal(c.independent, 1);
  assert.equal(c.independent >= c.required, false);
});

test("rejected detections count neither as sightings nor as aircraft", () => {
  const c = corroboration({ detections: [det("D1", 0), det("D2", 1, false)] });
  assert.equal(c.independent, 1);
  assert.equal(c.aircraft, 1);
});

test("the backend's count wins over the local fallback", () => {
  const c = corroboration({ detections: [det("D1", 0), det("D1", 1)], independent_sightings: 2, sightings_required: 3 });
  assert.equal(c.fromBackend, true);
  assert.equal(c.independent, 2);
  assert.equal(c.required, 3);
});

test("authenticated companion evidence is viewable; a bare file name is not", () => {
  assert.equal(viewableImage({ image_reference: "evidence:D1/abc123" }), true);
  assert.equal(viewableImage({ image_reference: "https://gcs/evidence.jpg" }), true);
  assert.equal(viewableImage({ image_reference: "frame_0001.jpg" }), false);
  assert.equal(viewableImage({ image_reference: null }), false);
});

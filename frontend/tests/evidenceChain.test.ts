/**
 * Stage E5: how the console states the backend's evidence chain. Inputs are
 * hand-written; the backend decides, the console only words it.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import type { EvidenceRelook, SurvivorEvidence } from "../src/api/types.ts";
import { chainVerdict } from "../src/lib/evidence.ts";

type Input = Pick<SurvivorEvidence, "state" | "verdict" | "relooks" | "merged_into">;

function chain(over: Partial<Input> & { verdict?: Partial<Input["verdict"]> } = {}): Input {
  return {
    state: over.state ?? "VALIDATING",
    relooks: over.relooks ?? [],
    merged_into: over.merged_into ?? null,
    verdict: { counted_sightings: 1, sightings_required: 2, missing: [], confirmation: null, ...over.verdict },
  };
}

function relook(state: string, outcomes: (string | null)[], extra: Partial<EvidenceRelook> = {}): EvidenceRelook {
  return {
    task_id: "t1", state, retries: outcomes.length - 1, assigned_drone_id: "SYN-S2", dispatch_state: null,
    blocked_reason: null, seen_by: ["SYN-S1"], flown_at: null,
    attempts: outcomes.map((outcome, i) => ({ attempt: i + 1, outcome, ended_at: null })), ...extra,
  };
}

test("an administrator confirmation is never presented as detection evidence", () => {
  const v = chainVerdict(chain({ state: "PENDING_DELIVERY", verdict: { confirmation: { at: "x", source: "OPERATOR", operator_id: "a", reason: null } } }));
  assert.equal(v.tone, "warn");
  assert.match(v.headline, /not detection evidence/);
  assert.match(v.lines[0], /no aid delivery/);
});

test("a detection-evidence confirmation says so with the counted sightings", () => {
  const v = chainVerdict(chain({ state: "PENDING_DELIVERY", verdict: { counted_sightings: 2, confirmation: { at: "x", source: "DETECTION_EVIDENCE", operator_id: null, reason: null } } }));
  assert.equal(v.tone, "ok");
  assert.deepEqual(v.lines, ["2 of 2 counted sighting(s)"]);
});

test("an open record states what is missing and the re-look in progress", () => {
  const v = chainVerdict(chain({
    verdict: { missing: ["1 more counted sighting(s) (another aircraft, or a revisit after the gap)"] },
    relooks: [relook("BLOCKED", ["NOT_FLOWN", null], { blocked_reason: "DISPATCH_FAILED: gate" })],
  }));
  assert.equal(v.tone, "warn");
  assert.equal(v.headline, "Awaiting detection evidence");
  assert.match(v.lines[0], /^Needs 1 more counted sighting/);
  assert.equal(v.lines[1], "Automatic re-look attempt 2: blocked (SYN-S2) — DISPATCH_FAILED: gate");
});

test("a lost record counts every re-look attempt and says a detection reopens it", () => {
  const v = chainVerdict(chain({ state: "LOST", relooks: [relook("CANCELLED", ["NOT_FLOWN", "NOT_FLOWN"])] }));
  assert.equal(v.tone, "bad");
  assert.deepEqual(v.lines, ["1 of 2 counted sighting(s); 2 re-look attempt(s).", "A new detection reopens this record."]);
});

test("a merged record names where its detections went and that a merge is not evidence", () => {
  const v = chainVerdict(chain({ state: "DUPLICATE", merged_into: { survivor_id: "p", survivor_code: "S001" } }));
  assert.equal(v.headline, "Merged into S001");
  assert.match(v.lines[0], /never evidence/);
});

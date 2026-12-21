import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { DroneCard, SafetyState } from "../src/api/types.ts";
import { attentionConditions } from "../src/lib/attention.ts";

const card = (overrides: Partial<DroneCard>): DroneCard =>
  ({ drone_id: "D1", role: "SCOUT", connection_state: "CONNECTED", identity_verified: true, identity_reason: null, ...overrides }) as DroneCard;
const safety = {} as SafetyState;

test("an unlinked aircraft needs attention even with zero alerts (UX-03)", () => {
  const found = attentionConditions([card({ connection_state: "DISCOVERING" })], safety, true);
  assert.equal(found.length, 1);
  assert.equal(found[0].title, "D1 has no live link");
});

test("a linked aircraft with an unverified identity needs attention", () => {
  const found = attentionConditions([card({ identity_verified: false })], safety, true);
  assert.equal(found[0].id, "identity-D1");
});

test("backend loss and unknown safety state are conditions", () => {
  const ids = attentionConditions([], null, false).map((c) => c.id);
  assert.deepEqual(ids, ["backend-link", "safety-unknown"]);
});

test("calm only when every enabled aircraft is linked and verified", () => {
  assert.deepEqual(attentionConditions([card({}), card({ drone_id: "D2" })], safety, true), []);
});

test("Overview no longer shows calm on zero alerts alone (source contract)", () => {
  const source = readFileSync(new URL("../src/workspaces/Overview.tsx", import.meta.url), "utf8");
  assert.match(source, /urgent\.length === 0 && conditions\.length === 0 \?/);
  assert.doesNotMatch(source, /No warning or critical alerts are active\./);
});

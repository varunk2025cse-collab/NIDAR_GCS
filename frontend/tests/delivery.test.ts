/** Stage F6: how the console states kit deliveries. Inputs are hand-written. */

import assert from "node:assert/strict";
import { test } from "node:test";
import type { DeliveryAttempt, DeliveryProgress } from "../src/api/types.ts";
import { attemptLine, kitChecklist, openFor, stageView } from "../src/lib/delivery.ts";

function attempt(over: Partial<DeliveryAttempt> = {}): DeliveryAttempt {
  return {
    number: 1, drone_id: "SYN-D1", task_code: "DEL-001", assigned_at: null, ended_at: null, outcome: null, kit_used: false,
    release_state: null, release_accepted_at: null, aircraft_to_drop_point_m: null, aircraft_to_estimate_m: null,
    estimate_accuracy_m: null, ...over,
  };
}

test("only a recorded delivery is shown as good", () => {
  assert.deepEqual(stageView("DELIVERED"), { tone: "ok", label: "DELIVERED" });
  for (const stage of ["WAITING", "HOLDING", "RELEASE_COMMANDED", "RELEASE_UNKNOWN", "FLIGHT_UNKNOWN", "FAILED", "COMPLETED", "SOMETHING_NEW"]) {
    assert.notEqual(stageView(stage).tone, "ok", stage);
  }
  assert.equal(stageView("SOMETHING_NEW").label, "SOMETHING NEW");
});

test("a delivery states where the aircraft was, never where the kit landed", () => {
  const line = attemptLine(attempt({ outcome: "DELIVERED", kit_used: true, aircraft_to_drop_point_m: 0.84, aircraft_to_estimate_m: 1.2, estimate_accuracy_m: 6 }));
  assert.match(line, /aircraft 0\.8 m from the drop point/);
  assert.match(line, /1\.2 m from the survivor's estimated position \(itself ±6\.0 m\)/);
  assert.match(line, /landing position not measured/);
  assert.match(attemptLine(attempt({ outcome: "DELIVERED", aircraft_to_estimate_m: 1 })), /accuracy unknown/);
});

test("an unanswered release says the kit counts as used and claims nothing", () => {
  const line = attemptLine(attempt({ outcome: "RELEASE_OUTCOME_UNKNOWN", kit_used: true }));
  assert.match(line, /may or may not have dropped; kit counted as used/);
  assert.match(attemptLine(attempt()), /under way$/);
  assert.match(attemptLine(attempt({ outcome: "NEW_CODE" })), /new code/);
});

test("the kit checklist needs a mass only when a kit is loaded", () => {
  assert.deepEqual(kitChecklist(new Set(), "abc"), { kits_loaded: [], kit_mass_g: null, error: null });
  assert.deepEqual(kitChecklist(new Set(["D3", "D2"]), " 800 "), { kits_loaded: ["D2", "D3"], kit_mass_g: 800, error: null });
  for (const bad of ["", "0", "-5", "1.5", "20001", "1e3"]) assert.ok(kitChecklist(new Set(["D3"]), bad).error, bad);
});

test("a survivor with an open orchestrated delivery is not offered a manual one", () => {
  const d = (state: string): DeliveryProgress => ({ task_id: "t", survivor_id: "s", survivor_code: "S001", state, stage: state, drone_id: null, dispatch_state: null, blocked_reason: null, kits_used: 0, attempts: [], last_decision: null });
  assert.ok(openFor([d("FAILED")], "s"), "it may still be retried");
  assert.ok(!openFor([d("COMPLETED")], "s") && !openFor([d("PENDING")], "other"));
});

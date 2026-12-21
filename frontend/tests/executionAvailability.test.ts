/** Source-contract checks for the fail-closed execution UI.
 * These are not React interaction tests; they verify the shared control type
 * and the workspace source declarations without launching a browser/backend.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import type { MissionPlanReview } from "../src/api/types.ts";
import { EXECUTION_UNAVAILABLE_REASON } from "../src/lib/aircraft.ts";

const source = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");

type Assert<T extends true> = T;
type AuthorizationRemainsFalse = Assert<MissionPlanReview["execution_authorized"] extends false ? true : false>;
const authorizationRemainsFalse: AuthorizationRemainsFalse = true;

test("current mission review contract cannot authorize execution", () => {
  assert.equal(authorizationRemainsFalse, true);
  assert.match(EXECUTION_UNAVAILABLE_REASON, /authorization has not been implemented/);
  assert.match(EXECUTION_UNAVAILABLE_REASON, /Mission approval and operator role do not authorize/);
});

test("absent, unknown, or stale authorization data cannot enable a control", () => {
  const types = source("../src/api/types.ts");
  const review = types.match(/export interface MissionPlanReview \{([\s\S]*?)\n\}/)?.[1];
  const component = source("../src/components/ExecutionControls.tsx");
  assert.ok(review);
  assert.match(review, /execution_authorized: false/);
  assert.doesNotMatch(review, /execution_authorized.*Freshness|execution_authorized.*status/i);
  assert.doesNotMatch(component, /authorizationState|isAuthorized|executionAuthorized/);
  assert.match(component, /disabledReason=\{EXECUTION_UNAVAILABLE_REASON\}/);
});

test("consequential workspace controls use a disabled component with no click-handler prop", () => {
  const component = source("../src/components/ExecutionControls.tsx");
  assert.match(component, /Omit<ComponentProps<typeof Button>, "onClick"/);
  assert.match(component, /disabledReason=\{EXECUTION_UNAVAILABLE_REASON\}/);
  const buttonImplementation = component.match(/export function ExecutionButton\([\s\S]*?\n\}/)?.[0];
  assert.ok(buttonImplementation);
  assert.match(buttonImplementation, /disabled/);
  assert.doesNotMatch(buttonImplementation, /onClick/);

  const workspaces = [
    ["../src/workspaces/Planning.tsx", "Upload to aircraft"],
    ["../src/workspaces/LiveOps.tsx", "Upload & start", "Resume", "RTL all", "Abort", "Dispatch"],
    ["../src/workspaces/Fleet.tsx", "Commands ·"],
    ["../src/workspaces/Reassignment.tsx", "Approve"],
  ] as const;
  for (const [path, ...labels] of workspaces) {
    const text = source(path);
    assert.match(text, /ExecutionUnavailableNotice/);
    assert.match(text, /<ExecutionButton/);
    for (const label of labels) assert.ok(text.includes(label), `${label} is still represented in ${path}`);
  }
});

test("delivery task creation is retained while immediate dispatch is fixed off", () => {
  const text = source("../src/workspaces/LiveOps.tsx");
  assert.match(text, /api\.createDelivery\([\s\S]*?dispatch_immediately: false/);
  assert.match(text, /Immediate dispatch is unavailable/);
  assert.match(text, /Create task/);
});

test("planning approval remains distinct from execution authorization", () => {
  const text = source("../src/workspaces/Planning.tsx");
  assert.match(text, /Approve saved mission plan/);
  assert.match(text, /Execution authorization: NOT AUTHORIZED/);
});

test("calibration and role copy no longer instructs flight or equates role with execution", () => {
  const system = source("../src/workspaces/System.tsx");
  const login = source("../src/components/Login.tsx");
  const liveOps = source("../src/workspaces/LiveOps.tsx");
  assert.doesNotMatch(system, /Fly the measurement profile/);
  assert.match(system, /Do not initiate aircraft flight based on this notice/);
  assert.doesNotMatch(system, /OPERATOR — fly missions/);
  assert.doesNotMatch(login, /Real autopilot link|Simulated values|Fly missions/);
  assert.doesNotMatch(liveOps, /Create and launch one in Planning/);
  assert.match(liveOps, /a plan created in Planning will not start aircraft/);
});

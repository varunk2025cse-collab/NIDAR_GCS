/**
 * Operator wording for hardware links. Inputs are hand-written test cases,
 * not data from an aircraft.
 */

import assert from "node:assert/strict";
import { test } from "node:test";
import { portLabel, problemPhrase } from "../src/lib/link.ts";

test("serial endpoints read as port and baud", () => {
  assert.equal(portLabel("serial://COM3:57600"), "COM3 @ 57600");
  assert.equal(portLabel("serial://COM4"), "COM4");
  assert.equal(portLabel("serial:///dev/ttyACM0:115200"), "/dev/ttyACM0 @ 115200");
  assert.equal(portLabel("udpin://0.0.0.0:14541"), "udpin://0.0.0.0:14541");
});

test("each link problem names the port and the fix", () => {
  const card = (link_problem: string | null) => ({ endpoint: "serial://COM3:57600", link_problem });
  assert.match(problemPhrase(card("PORT_BUSY")) ?? "", /COM3.*QGroundControl/);
  assert.match(problemPhrase(card("PORT_NOT_FOUND")) ?? "", /COM3 does not exist/);
  assert.match(problemPhrase(card("NO_HEARTBEAT")) ?? "", /no MAVLink heartbeat/);
  assert.match(problemPhrase(card("IDENTITY_REJECTED")) ?? "", /different aircraft/);
  assert.equal(problemPhrase(card(null)), null);
});

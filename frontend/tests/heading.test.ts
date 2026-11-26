/** Heading is a verified bearing only with a confirmed compass. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { headingTag, headingVerified } from "../src/lib/heading.ts";

test("only COMPASS is a verified bearing", () => {
  assert.equal(headingVerified("COMPASS"), true);
  assert.equal(headingTag("COMPASS"), null);
});

test("no compass is tagged NO COMPASS", () => {
  assert.equal(headingVerified("NO_COMPASS"), false);
  assert.equal(headingTag("NO_COMPASS"), "NO COMPASS");
});

test("unknown or missing compass health is never verified", () => {
  for (const r of ["UNKNOWN", undefined, null] as const) {
    assert.equal(headingVerified(r), false);
    assert.equal(headingTag(r), "UNVERIFIED");
  }
});

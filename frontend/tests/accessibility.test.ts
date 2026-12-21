import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { tabTargetIndex } from "../src/lib/accessibility.ts";

const source = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");

test("tab navigation wraps with arrows and supports Home and End", () => {
  assert.equal(tabTargetIndex("ArrowRight", 0, 4), 1);
  assert.equal(tabTargetIndex("ArrowLeft", 0, 4), 3);
  assert.equal(tabTargetIndex("Home", 2, 4), 0);
  assert.equal(tabTargetIndex("End", 0, 4), 3);
  assert.equal(tabTargetIndex("Enter", 1, 4), null);
  assert.equal(tabTargetIndex("ArrowRight", 0, 0), null);
});

test("tab controls expose roving focus, labels and linked tab panels", () => {
  const ui = source("../src/components/ui.tsx");
  assert.match(ui, /aria-orientation="horizontal"/);
  assert.match(ui, /aria-controls=\{`\$\{idPrefix\}-panel`\}/);
  assert.match(ui, /aria-selected=\{t\.id === value\}/);
  assert.match(ui, /tabIndex=\{t\.id === value \? 0 : -1\}/);
  assert.match(ui, /role="tabpanel" aria-labelledby=\{`\$\{idPrefix\}-tab-\$\{value\}`\}/);
  assert.match(ui, /refs\.current\[next\]\?\.focus\(\)/);
});

test("modal source traps focus, makes background inert, handles Escape, and restores opener", () => {
  const ui = source("../src/components/ui.tsx");
  assert.match(ui, /aria-modal="true" aria-labelledby=\{id\}/);
  assert.match(ui, /entry\.element\.inert = true/);
  assert.match(ui, /event\.key === "Escape" && closeOnEscape/);
  assert.match(ui, /event\.key !== "Tab"/);
  assert.match(ui, /opener\.focus\(\)/);
  assert.match(ui, /createPortal\(/);
});

test("camera selection and stream controls are separate native buttons", () => {
  const cameras = source("../src/workspaces/Cameras.tsx");
  assert.match(cameras, /<article className=\{`tile/);
  assert.match(cameras, /className="tile__select"[\s\S]*?aria-pressed=\{selected\}/);
  assert.match(cameras, /aria-label=\{`Select \$\{camera\.drone_id\}/);
  assert.match(cameras, /aria-label=\{`\$\{paused \? "Resume" : "Pause"\}/);
  assert.match(cameras, /aria-label=\{`Reconnect \$\{camera\.drone_id\} stream`\}/);
  assert.match(cameras, /role="status" aria-live="polite" aria-atomic="true">\{streamAnnouncement\}/);
  assert.doesNotMatch(cameras, /onKeyDown=\{\(e\) => e\.key === "Enter"/);
});

test("mission selection uses a named button inside a semantic table cell", () => {
  const history = source("../src/workspaces/History.tsx");
  assert.match(history, /className="hist__mission-select"[\s\S]*?aria-pressed=\{selected === m\.id\}/);
  assert.match(history, /aria-label=\{`Select mission \$\{m\.name\}, status \$\{m\.state\}`\}/);
  assert.doesNotMatch(history, /<tr key=\{m\.id\}[^>]*onClick=/);
});

test("important state changes use polite, concise status announcements", () => {
  const app = source("../src/App.tsx");
  const history = source("../src/workspaces/History.tsx");
  const survivors = source("../src/workspaces/Survivors.tsx");
  const execution = source("../src/components/ExecutionControls.tsx");
  const toasts = source("../src/components/Toasts.tsx");
  assert.match(app, /role="status" aria-live="polite" aria-atomic="true">\{stateAnnouncement\}/);
  assert.match(history, /Alert \$\{a\.code\} acknowledged\. It remains active until its condition resolves\./);
  assert.match(survivors, /role="status" aria-live="polite" aria-atomic="true"[\s\S]*Reviewing \$\{selected\.survivor_code\}/);
  assert.match(toasts, /MISSION_STATE_CHANGED:[\s\S]*title: "Mission state"/);
  assert.match(toasts, /<div className="toasts" role="status" aria-live="polite">/);
  assert.match(execution, /role="status" aria-live="polite"/);
});

test("execution controls remain disabled and their reason is programmatically associated", () => {
  const ui = source("../src/components/ui.tsx");
  const execution = source("../src/components/ExecutionControls.tsx");
  assert.match(ui, /aria-describedby=\{disabledReason \? blockedId : undefined\}/);
  assert.match(execution, /<Button \{\.\.\.props\} disabled disabledReason=\{EXECUTION_UNAVAILABLE_REASON\}/);
});

test("critical text and focus token pairs meet 4.5:1 normal-text contrast", () => {
  const css = source("../src/index.css");
  const cockpit = source("../src/styles/cockpit.css");
  const darkBlock = css.match(/:root\s*\{([^}]+)\}/)?.[1] ?? "";
  const lightBlock = css.match(/:root\[data-theme="light"\]\s*\{([^}]+)\}/)?.[1] ?? "";
  const instrumentBlock = cockpit.match(/\.inst\s*\{([^}]+)\}/)?.[1] ?? "";
  const token = (block: string, name: string) => block.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`))?.[1]?.toLowerCase() ?? "";
  const luminance = (hex: string) => {
    const channels = [1, 3, 5].map((offset) => parseInt(hex.slice(offset, offset + 2), 16) / 255);
    const linear = channels.map((value) => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
    return 0.2126 * linear[0]! + 0.7152 * linear[1]! + 0.0722 * linear[2]!;
  };
  const ratio = (foreground: string, background: string) => {
    const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
    return (values[0]! + 0.05) / (values[1]! + 0.05);
  };
  assert.ok(ratio(token(darkBlock, "t4"), token(darkBlock, "panel")) >= 4.5, "dark secondary metadata");
  assert.ok(ratio(token(darkBlock, "t4"), token(darkBlock, "panel-3")) >= 4.5, "dark metadata on raised panel");
  assert.ok(ratio(token(lightBlock, "t4"), token(lightBlock, "panel")) >= 4.5, "light secondary metadata");
  assert.ok(ratio(token(lightBlock, "t4"), token(lightBlock, "panel-3")) >= 4.5, "light metadata on raised panel");
  assert.ok(ratio(token(lightBlock, "warn"), token(lightBlock, "panel")) >= 4.5, "light warning text");
  assert.ok(ratio(token(instrumentBlock, "t4"), "#050a14") >= 4.5, "dark instrument secondary labels");
  assert.ok(ratio(token(darkBlock, "cy"), token(darkBlock, "panel")) >= 4.5, "dark focus outline");
  assert.ok(ratio(token(lightBlock, "cy"), token(lightBlock, "panel")) >= 4.5, "light focus outline");
});

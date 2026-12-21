/**
 * Mission-planning workflow, end to end, through the real console.
 *
 * Drives a headless Chrome/Edge over the DevTools protocol (no extra
 * dependencies) against a running backend, and asserts each Phase 1
 * acceptance criterion through the UI an operator uses.
 *
 * IT WRITES TO THE TARGET BACKEND'S DATABASE (a mission, sectors, a geofence).
 * Point it at a test database, never at a field ground station. No aircraft
 * needs to be connected; with none, preflight must refuse and that is asserted.
 *
 *   GCS_URL=http://127.0.0.1:8001/console/ \
 *   GCS_USER=commander GCS_PASSWORD=... \
 *   [GCS_VIEWER_USER=observer GCS_VIEWER_PASSWORD=...] \
 *   [BROWSER="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"] \
 *   [SCREENSHOT_DIR=./e2e-shots] [VIEWPORT=1600x900] \
 *   [E2E_PROFILE_ROOT=<where the throwaway browser profile goes; default OS temp>] \
 *   npm run e2e:planning
 */

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const URL_ = process.env.GCS_URL ?? "http://127.0.0.1:8001/console/";
const USER = process.env.GCS_USER;
const PASSWORD = process.env.GCS_PASSWORD;
const VIEWER = process.env.GCS_VIEWER_USER;
const VIEWER_PASSWORD = process.env.GCS_VIEWER_PASSWORD ?? PASSWORD;
const SHOTS = process.env.SCREENSHOT_DIR ?? null;
const [W, H] = (process.env.VIEWPORT ?? "1600x900").split("x").map(Number);
if (!USER || !PASSWORD) {
  console.error("Set GCS_USER and GCS_PASSWORD (an OPERATOR or ADMIN account on a TEST backend).");
  process.exit(2);
}

const BROWSERS = [
  process.env.BROWSER,
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].filter(Boolean);
const BROWSER = BROWSERS.find((p) => existsSync(p));
if (!BROWSER) {
  console.error("No Chrome/Edge found. Set BROWSER to its executable.");
  process.exit(2);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
if (SHOTS) mkdirSync(SHOTS, { recursive: true });

/* ---------------------------------------------------------------- browser */

const port = 9500 + Math.floor(Math.random() * 400);
// A throwaway profile (tens of MB), removed on exit so repeated runs do not
// accumulate on the system drive.
const profile = mkdtempSync(join(process.env.E2E_PROFILE_ROOT ?? tmpdir(), "gcs-e2e-"));
const browser = spawn(BROWSER, [
  "--headless=new",
  "--use-angle=swiftshader",
  "--enable-unsafe-swiftshader",
  `--remote-debugging-port=${port}`,
  `--user-data-dir=${profile}`,
  `--window-size=${W},${H}`,
  "about:blank",
], { stdio: "ignore" });

let target;
for (let i = 0; i < 80 && !target; i++) {
  await sleep(250);
  try {
    target = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((t) => t.type === "page");
  } catch {
    /* not up yet */
  }
}
assert.ok(target, "browser did not start");
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let nextId = 0;
const pending = new Map();
const jsErrors = [];
const dialogs = [];
let dialogAccept = false;
ws.onmessage = (m) => {
  const msg = JSON.parse(m.data);
  if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg);
    pending.delete(msg.id);
  }
  if (msg.method === "Runtime.exceptionThrown") jsErrors.push(msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text);
  if (msg.method === "Page.javascriptDialogOpening") {
    dialogs.push(msg.params.message);
    void send("Page.handleJavaScriptDialog", { accept: dialogAccept });
  }
};
const send = (method, params = {}) =>
  new Promise((r) => {
    const n = ++nextId;
    pending.set(n, r);
    ws.send(JSON.stringify({ id: n, method, params }));
  });
const js = async (expression) => {
  const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
  if (r.result?.exceptionDetails) throw new Error(`page script failed: ${r.result.exceptionDetails.text}`);
  return r.result?.result?.value;
};
const shot = async (name) => {
  if (!SHOTS) return;
  const r = await send("Page.captureScreenshot", { format: "png" });
  writeFileSync(join(SHOTS, `${name}.png`), Buffer.from(r.result.data, "base64"));
};

/* ------------------------------------------------------------- UI helpers */

const q = JSON.stringify;
const clickText = (selector, text) =>
  js(`(() => { const el = [...document.querySelectorAll(${q(selector)})].find(e => e.textContent.trim().startsWith(${q(text)})); if (el) el.click(); return !!el; })()`);
const button = (text, scope = "") =>
  js(`(() => { const b = [...document.querySelectorAll(${q(`${scope} button.b`)})].find(x => x.textContent.trim().startsWith(${q(text)})); return b ? { disabled: b.disabled, why: b.title } : null; })()`);
const press = async (text, scope = "") => {
  const state = await button(text, scope);
  assert.ok(state, `button "${text}" not found`);
  assert.equal(state.disabled, false, `button "${text}" is disabled: ${state.why}`);
  await clickText(`${scope} button.b`, text);
};
const setField = (label, value) =>
  js(`(() => { const f = [...document.querySelectorAll('.field')].find(x => x.querySelector('.field__l')?.textContent.trim().startsWith(${q(label)}));
    const el = f?.querySelector('input, textarea, select'); if (!el) return false;
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : el.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, ${q(value)});
    el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true })); return true; })()`);
const setSelect = (selector, index, value) =>
  js(`(() => { const s = document.querySelectorAll(${q(selector)})[${index}]; if (!s) return false;
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, ${q(value)});
    s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
const text = (selector) => js(`[...document.querySelectorAll(${q(selector)})].map(e => e.innerText.replace(/\\n/g, ' | ')).join(' || ')`);
const openStep = (title) =>
  js(`(() => { const h = [...document.querySelectorAll('.step__h')].find(x => x.querySelector('.step__t')?.textContent.trim() === ${q(title)});
    if (!h) return 'missing'; if (h.disabled) return 'locked'; if (!h.closest('.step').classList.contains('step--open')) h.click(); return 'open'; })()`);
const stepClass = (title) =>
  js(`[...document.querySelectorAll('.step')].find(s => s.querySelector('.step__t')?.textContent.trim() === ${q(title)})?.className ?? ''`);
const waitFor = async (expression, what, ms = 8000) => {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (await js(expression)) return;
    await sleep(200);
  }
  throw new Error(`timed out waiting for ${what}`);
};
// fx/fy are fractions of the visible map: the plan panel floats over the
// map's left edge, so the region it covers is excluded.
const mapClick = async (fx, fy) => {
  const r = await js(`(() => { const c = document.querySelector('.plan__map canvas').getBoundingClientRect();
    const s = document.querySelector('.plan__side').getBoundingClientRect();
    const overlaps = s.right > c.x && s.left < c.right && s.bottom > c.y && s.top < c.bottom;
    const x = overlaps ? Math.max(c.x, s.right + 8) : c.x;
    return { x, y: c.y, w: c.right - x, h: c.height }; })()`);
  const x = r.x + r.w * fx;
  const y = r.y + r.h * fy;
  // An alert toast can sit over the map; dismiss it as an operator would,
  // and refuse to click anything else that is not the map.
  for (let i = 0; i < 6; i++) {
    const over = await js(`(() => { const el = document.elementFromPoint(${x}, ${y});
      if (!el || el.tagName === 'CANVAS' || el.closest('.plan__map .maplibregl-canvas-container')) return null;
      const t = el.closest('.toast'); if (t) { t.querySelector('.toast__x')?.click(); return 'toast'; }
      return el.className || el.tagName; })()`);
    if (over === null) break;
    if (over !== "toast") throw new Error(`map click at ${fx},${fy} would land on ${over}`);
    await sleep(400);
  }
  await send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
  await send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
  await send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
  await sleep(300);
};
const login = async (user, password) => {
  await js(`sessionStorage.clear()`);
  await send("Page.navigate", { url: URL_ });
  await waitFor(`!!document.querySelector('form input')`, "sign-in form", 15000);
  await js(`(() => { const set = (el, v) => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, v); el.dispatchEvent(new Event('input', { bubbles: true })); };
    const i = document.querySelectorAll('form input'); set(i[0], ${q(user)}); set(i[1], ${q(password)}); document.querySelector('form button[type=submit]').click(); })()`);
  await waitFor(`!!document.querySelector('.rail')`, "console after sign-in", 15000);
};

/* ----------------------------------------------------------------- checks */

const results = [];
async function check(name, fn) {
  try {
    await fn();
    results.push({ name, ok: true });
    console.log(`  PASS  ${name}`);
  } catch (error) {
    results.push({ name, ok: false, error: String(error.message ?? error) });
    console.log(`  FAIL  ${name}\n        ${error.message ?? error}`);
    await shot(`FAIL-${name.replace(/\W+/g, "-")}`);
  }
}

await send("Runtime.enable");
await send("Page.enable");
await send("Emulation.setDeviceMetricsOverride", { width: W, height: H, deviceScaleFactor: 1, mobile: false });
await send("Page.navigate", { url: URL_ });
await sleep(1500);

const missionName = `E2E planning ${new Date().toISOString().slice(0, 19)}`;
let areaSummary = "";

console.log(`Planning workflow against ${URL_} at ${W}x${H}`);

await check("operator signs in", () => login(USER, PASSWORD));

await check("mission form validates before creating", async () => {
  await clickText(".rail__i", "Planning");
  await waitFor(`!!document.querySelector('.plan__pick')`, "planning workspace");
  await press("New");
  await waitFor(`[...document.querySelectorAll('.plan__h')].some(h => h.textContent.includes('New mission'))`, "create form");
  assert.equal((await button("Create mission")).disabled, true, "empty name must block creation");
  await setField("Mission name", missionName);
  await setField("Search altitude", "600");
  await sleep(150);
  assert.equal((await button("Create mission")).disabled, true, "600 m altitude must block creation");
  assert.match(await text(".field__e"), /0 and 500/);
  await setField("Search altitude", "40");
});

await check("mission is created and selected", async () => {
  await press("Create mission");
  await waitFor(`document.querySelector('.plan__mhead')?.innerText.includes(${q(missionName)})`, "new mission header");
  assert.match(await text(".plan__mhead"), /DRAFT/);
});

await check("dependent steps are locked until their input exists", async () => {
  assert.match(await stepClass("Search sectors"), /step--locked/);
  assert.match(await stepClass("Search paths"), /step--locked/);
  assert.equal(await openStep("Search sectors"), "locked");
});

await check("crossing boundary is refused while drawing", async () => {
  assert.equal(await openStep("Search area"), "open");
  await setField("Centre map at", "12.9680, 77.5930");
  await press("Centre");
  await sleep(1200);
  await press("Draw on map");
  for (const [x, y] of [[0.3, 0.3], [0.7, 0.7], [0.7, 0.3], [0.3, 0.7]]) await mapClick(x, y);
  assert.match(await text(".step--open .notice"), /cross/i);
  const save = await button("Save search area");
  assert.equal(save.disabled, true, "save must be blocked for a crossing boundary");
  await shot("01-crossing-refused");
});

await check("leaving with an unsaved drawing asks first", async () => {
  dialogAccept = false;
  const before = dialogs.length;
  await clickText(".rail__i", "Overview");
  await sleep(500);
  assert.equal(dialogs.length, before + 1, "no discard prompt appeared");
  assert.ok(await js(`!!document.querySelector('.plan__pick')`), "navigation should have been cancelled");
});

await check("valid boundary saves to the backend", async () => {
  await press("Clear points");
  for (const [x, y] of [[0.3, 0.3], [0.7, 0.3], [0.7, 0.7], [0.3, 0.7]]) await mapClick(x, y);
  assert.match(await text(".step--open .notice"), /valid/i);
  await press("Save search area");
  await waitFor(`document.querySelector('.step--open .kv')?.innerText.includes('Vertices')`, "saved area summary");
  areaSummary = await text(".step--open .kv");
  assert.match(areaSummary, /Vertices \| 4/);
});

await check("geometry reloads identically after a page reload", async () => {
  await send("Page.reload");
  await waitFor(`!!document.querySelector('.rail')`, "console after reload", 15000);
  await clickText(".rail__i", "Planning");
  // The selector renders before the mission list has loaded; wait for the entry.
  await waitFor(
    `[...document.querySelectorAll('.plan__pick option')].some(o => o.textContent.startsWith(${q(missionName)}))`,
    "mission to be listed after reload",
    15000,
  );
  const id = await js(`[...document.querySelectorAll('.plan__pick option')].find(o => o.textContent.startsWith(${q(missionName)}))?.value`);
  assert.ok(id, "mission not listed after reload");
  await setSelect(".plan__pick select", 0, id);
  await waitFor(`document.querySelector('.plan__mhead')?.innerText.includes(${q(missionName)})`, "mission header after reload");
  await openStep("Search area");
  await waitFor(`document.querySelector('.step--open .kv')?.innerText.includes('Vertices')`, "area after reload");
  assert.equal(await text(".step--open .kv"), areaSummary);
});

await check("aircraft show identity and readiness, and assign", async () => {
  await openStep("Aircraft");
  const cards = await text(".step--open .acft");
  // One of the four identity states Phase 2 reports; with no aircraft it is UNVERIFIED.
  assert.match(cards, /IDENTITY (VERIFIED|UNVERIFIED|NOT PROBED|REJECTED)/);
  assert.match(cards, /NO LINK|UNVERIFIED|NO DATA|DEGRADED|TELEMETRY FRESH/);
  await js(`[...document.querySelectorAll('.step--open label.acft input')].slice(0, 2).forEach(i => { if (!i.checked && !i.disabled) i.click(); })`);
  await sleep(150);
  await press("Assign");
  await waitFor(`(document.querySelector('.step--open .checks-grid')?.innerText.match(/ASSIGNED/g) ?? []).length >= 2`, "two assigned aircraft");
});

await check("sectors generate, render on the map and assign", async () => {
  assert.equal(await openStep("Search sectors"), "open");
  await setField("Number of sectors", "2");
  await press("Generate sectors");
  await waitFor(`document.querySelectorAll('.step--open .tbl tbody tr').length === 2`, "two sectors listed");
  await waitFor(`[...document.querySelectorAll('.plan__map .mlabel')].filter(l => /^S[12]\\b/.test(l.textContent)).length === 2`, "sector labels on the map");
  const drones = await js(`[...document.querySelectorAll('.step--open .tbl select')[0].options].map(o => o.value).filter(Boolean)`);
  assert.ok(drones.length >= 1, "no scout available to assign");
  await setSelect(".step--open .tbl select", 0, drones[0]);
  await waitFor(`document.querySelectorAll('.step--open .tbl tbody tr')[0]?.innerText.includes('ASSIGNED')`, "sector assigned", 10000);
});

await check("search path generates and is reviewable", async () => {
  assert.equal(await openStep("Search paths"), "open");
  await js(`[...document.querySelectorAll('.step--open .tbl tbody tr')][0].querySelectorAll('button.b')[1].click()`);
  await waitFor(`/\\d+ · [\\d.]+ (k?m)/.test(document.querySelectorAll('.step--open .tbl tbody tr')[0]?.innerText ?? '')`, "waypoint count and length", 10000);
  // Step state follows the loaded paths, which arrive asynchronously.
  await waitFor(
    `/step--(warn|done)/.test([...document.querySelectorAll('.step')].find(s => s.querySelector('.step__t')?.textContent.trim() === 'Search paths')?.className ?? '')`,
    "search-path step to show progress",
  );
  assert.match(await text(".step--open p.small"), /footprint is [\d.]+ m wide/);
  await shot("02-search-path");
});

await check("geofence is created, attached and its upload result is shown", async () => {
  assert.equal(await openStep("Geofence"), "open");
  await press("Start from search area");
  await press("Create and attach");
  await waitFor(`document.querySelector('.step--open .plainlist')?.innerText.includes('INCLUSION')`, "attached geofence");
  await press("Upload to aircraft");
  await waitFor(`!!document.querySelector('.step--open .tbl')`, "per-aircraft upload result", 15000);
});

await check("preflight shows real results and gates launch", async () => {
  assert.equal(await openStep("Preflight and launch"), "open");
  assert.match((await button("Launch mission")).why, /Run preflight first/);
  await press("Run preflight");
  await waitFor(`!!document.querySelector('.step--open .pfgroup')`, "preflight checks", 15000);
  assert.match(await text(".step--open .pfgroup"), /PASS|FAIL|UNKNOWN/);
  const launch = await button("Launch mission");
  const ready = (await text(".step--open .btnrow .chip")).includes("READY");
  if (!ready) assert.equal(launch.disabled, true, "launch must stay disabled when preflight fails");
  await shot("03-preflight");
});

if (VIEWER) {
  await check("a viewer can read the plan but not change it", async () => {
    await login(VIEWER, VIEWER_PASSWORD);
    await clickText(".rail__i", "Planning");
    await waitFor(`!!document.querySelector('.plan__pick')`, "planning workspace");
    assert.match((await button("New")).why, /read-only/i);
  });
}

await check("no uncaught script errors", () => {
  assert.deepEqual(jsErrors, []);
});

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
ws.close();
browser.kill();
await new Promise((r) => browser.once("exit", r));
try {
  rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
} catch {
  /* best effort; the OS temp cleaner will get it */
}
process.exit(failed.length ? 1 : 0);

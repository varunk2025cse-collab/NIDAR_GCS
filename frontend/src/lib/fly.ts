/**
 * What the Fly screen says: one sentence for the whole mission, one line per
 * aircraft, one progress line per survivor.
 *
 * Everything is derived from what the backend reported. Missing or old data
 * is worded as unknown and is never "ok"; the calm sentence appears only when
 * nothing at all is wrong.
 */
import type {
  ActiveAlert,
  Decision,
  DeliveryProgress,
  DroneCard,
  Mission,
  SafetyState,
  SectorCoverage,
  SurvivorState,
} from "../api/types";
import { attentionConditions } from "./attention.ts";
import { stageView } from "./delivery.ts";

export type FlyTone = "ok" | "warn" | "bad" | "unknown" | "neutral";

export interface Headline {
  tone: FlyTone;
  title: string;
  next: string;
  /** Other problems that are not in the sentence. */
  more: number;
}

export interface FlyInput {
  mission: Mission | null;
  fleet: DroneCard[];
  safety: SafetyState | null;
  linkOpen: boolean;
  alerts: ActiveAlert[];
  /** null: not received. */
  deliveries: DeliveryProgress[] | null;
}

const FINISHED = new Set(["DELIVERED", "CANCELLED", "FAILED"]);
const NOT_STARTED = new Set(["DRAFT", "READY", "PRECHECK"]);
/** Mission states that decide the sentence before anything else does. */
const STATE: Record<string, [FlyTone, string, string]> = {
  PARTIAL_ABORT_FAILURE: ["bad", "The abort did not reach every aircraft.", "Check each aircraft on the left."],
  EMERGENCY: ["bad", "The mission is in emergency.", "Check each aircraft on the left."],
  FAILED: ["bad", "The mission failed.", "Its record is in Events."],
  ABORTING: ["bad", "Aborting the mission.", "Waiting for each aircraft to confirm."],
  ABORTED: ["bad", "Mission aborted.", "No new task will start."],
  RTL: ["warn", "Recall ordered. Aircraft are to return.", "Waiting for them to land."],
  PAUSED: ["warn", "The mission is paused.", "No new task will start."],
};
/** Of those, the ones that leave no room for a more serious problem. */
const STATE_FIRST = new Set(["PARTIAL_ABORT_FAILURE", "EMERGENCY"]);

const sentence = (text: string) => (/[.!?]$/.test(text) ? text : `${text}.`);

export function headline(x: FlyInput): Headline {
  const issues: Omit<Headline, "more">[] = [];
  const state = x.mission ? STATE[x.mission.state] : undefined;
  const add = (tone: FlyTone, title: string, next: string) => issues.push({ tone, title: sentence(title), next });

  if (!x.linkOpen) add("bad", "No connection to the ground station", "What you see may be out of date.");
  if (x.mission && state && STATE_FIRST.has(x.mission.state)) add(...state);
  for (const a of x.alerts) {
    if (a.severity === "EMERGENCY" || a.severity === "CRITICAL") add("bad", a.message, a.drone_id ? `Reported for ${a.drone_id}.` : "See Events for details.");
  }
  if (x.mission && state && !STATE_FIRST.has(x.mission.state)) add(...state);
  for (const c of attentionConditions(x.fleet, x.safety, true)) {
    add(c.severity === "CRITICAL" ? "bad" : "warn", c.title, c.detail);
  }
  for (const d of x.deliveries ?? []) {
    const stage = stageView(d.stage);
    if (stage.tone === "bad") {
      add("warn", `Kit for ${d.survivor_code ?? "a survivor"}: ${stage.label.toLowerCase()}`, d.last_decision?.reason ?? d.blocked_reason ?? "No reason was recorded.");
    }
  }
  for (const a of x.alerts) {
    if (a.severity === "WARNING") add("warn", a.message, a.drone_id ? `Reported for ${a.drone_id}.` : "See Events for details.");
  }

  // Before a start and after the end, the aircraft's problems are not the story.
  if (!x.mission) return { tone: "neutral", title: "No mission is open.", next: "Create or choose one in Planning.", more: issues.length };
  if (NOT_STARTED.has(x.mission.state)) return { tone: "neutral", title: "This mission has not started.", next: "Prepare it in Planning.", more: issues.length };
  if (issues.length) return { ...issues[0]!, more: issues.length - 1 };
  if (x.mission.state === "COMPLETED") return { tone: "ok", title: "Mission complete.", next: "Its record is in Events.", more: 0 };
  if (x.fleet.length === 0) return { tone: "unknown", title: "No aircraft is reporting.", next: "The state of the fleet is unknown.", more: 0 };
  if (x.deliveries === null) return { tone: "unknown", title: "The state of the deliveries is unknown.", next: "Waiting for the ground station to report it.", more: 0 };
  const flying = x.deliveries.find((d) => d.drone_id && !FINISHED.has(d.stage) && d.stage !== "WAITING");
  if (flying) return { tone: "ok", title: `${flying.drone_id} is taking a kit to ${flying.survivor_code ?? "a survivor"}.`, next: `Now: ${stageView(flying.stage).label.toLowerCase()}.`, more: 0 };
  return { tone: "ok", title: "The mission is running. No problem is reported.", next: "", more: 0 };
}

/** What an aircraft is doing. Without the ground station it is only the last
 *  thing heard, whatever it was, and is said to be so. */
export function aircraftTask(card: DroneCard, deliveries: DeliveryProgress[] | null, linkOpen: boolean): { tone: FlyTone; text: string } {
  const now = reportedTask(card, deliveries);
  return linkOpen ? now : { tone: "unknown", text: `Last known: ${now.text.charAt(0).toLowerCase()}${now.text.slice(1)}` };
}

function reportedTask(card: DroneCard, deliveries: DeliveryProgress[] | null): { tone: FlyTone; text: string } {
  if (card.identity_status === "REJECTED") return { tone: "bad", text: "Wrong aircraft on this link" };
  if (card.connection_state !== "CONNECTED") return { tone: "unknown", text: "No contact, state unknown" };
  if (!card.identity_verified) return { tone: "unknown", text: "Identity not verified" };
  if (card.in_air === null || card.in_air_status !== "FRESH") return { tone: "unknown", text: "Not known whether it is flying" };
  const kit = (deliveries ?? []).find((d) => d.drone_id === card.drone_id && !FINISHED.has(d.stage));
  if (kit) {
    const stage = stageView(kit.stage);
    return { tone: stage.tone === "bad" ? "warn" : "ok", text: `Kit for ${kit.survivor_code ?? "a survivor"}: ${stage.label.toLowerCase()}` };
  }
  if (card.in_air) {
    if (card.flight_mode_status === "FRESH" && card.flight_mode === "RTL") return { tone: "warn", text: "Returning home" };
    if (card.flight_mode_status === "FRESH" && card.flight_mode === "LAND") return { tone: "warn", text: "Landing where it is" };
    return card.sector_code ? { tone: "ok", text: `Flying, sector ${card.sector_code}` } : { tone: "ok", text: "Flying, no task reported" };
  }
  // Down but not switched off: ArduPilot can miss a landing in strong wind.
  if (card.armed === null || card.armed_status !== "FRESH") return { tone: "unknown", text: "On the ground, motors unknown" };
  if (card.armed) return { tone: "warn", text: "On the ground, motors armed: keep away" };
  return { tone: "ok", text: "On the ground, motors off" };
}

export const SURVIVOR_STEPS = ["Seen", "Confirmed", "Assigned", "On the way", "Delivered"] as const;

const STEP: Partial<Record<SurvivorState, number>> = {
  DETECTED: 0, VALIDATING: 0, CONFIRMED: 1, PENDING_DELIVERY: 1, ASSIGNED: 2, DELIVERY_IN_PROGRESS: 3, DELIVERED: 4,
};

/** Index into SURVIVOR_STEPS; null for a record that is no longer pursued. */
export function survivorStep(state: string): number | null {
  return STEP[state as SurvivorState] ?? null;
}

/** Share of the whole area known to be searched, or null when nothing was
 *  measured. Area that nobody measured is not counted as searched. */
export function searchedPercent(c: SectorCoverage | null): number | null {
  if (!c || c.sector_count === 0 || c.unmeasured_sectors >= c.sector_count || c.total_area_m2 <= 0) return null;
  return Math.floor((100 * c.covered_area_m2) / c.total_area_m2);
}

/** The backend's codes inside a reason, in words: "BATTERY_UNKNOWN x2" -> "battery unknown (2)". */
export function plainReason(reason: string): string {
  return reason
    .replace(/\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/g, (code) => code.replace(/_/g, " ").toLowerCase())
    .replace(/ x(\d+)\b/g, " ($1)");
}

export function latestDecisions(decisions: Decision[], limit = 4): Decision[] {
  return [...decisions].sort((a, b) => b.occurred_at.localeCompare(a.occurred_at)).slice(0, limit);
}

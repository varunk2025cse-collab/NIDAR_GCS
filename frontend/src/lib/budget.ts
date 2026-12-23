/**
 * Stage 1A + Stage 2 on the Fly screen: the mission's time budget, each
 * aircraft's battery and payload status, and the shared launch area.
 *
 * Wording only. Every figure comes from the backend with its basis; nothing
 * here estimates, fills a gap or turns UNKNOWN into a number. UNKNOWN is never
 * shown as ok.
 */
import type {
  AircraftBudget,
  BudgetBasis,
  BudgetItem,
  DeadlineStatus,
  LaunchAreaEvent,
  LaunchAreaState,
  LaunchAreaView,
  MissionBudget,
} from "../api/types";
import type { FlyTone } from "./fly.ts";

export function clock(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "Unknown";
  const s = Math.max(0, Math.round(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

export const DEADLINE_TEXT: Record<DeadlineStatus, string> = {
  ON_TRACK: "On track",
  AT_RISK: "At risk",
  DEADLINE_EXCEEDED: "Time is up",
  UNKNOWN: "Unknown",
};

export function deadlineTone(status: DeadlineStatus): FlyTone {
  return status === "ON_TRACK" ? "ok" : status === "AT_RISK" ? "warn" : status === "DEADLINE_EXCEEDED" ? "bad" : "unknown";
}

export const BASIS_TEXT: Record<BudgetBasis, string> = {
  MEASURED: "measured",
  CALCULATED: "calculated",
  CONFIGURED: "configured",
  UNKNOWN: "unknown",
};

/** One row of the budget: the time, or "Unknown" with why. */
export function itemText(item: BudgetItem): string {
  return item.basis === "UNKNOWN" || item.seconds === null ? "Unknown" : clock(item.seconds);
}

/** Why there is no finish estimate yet (empty when there is one). */
export function missingText(budget: MissionBudget): string {
  if (budget.estimate_supported) return "";
  return budget.missing.length ? `No estimate: ${budget.missing.join(", ").toLowerCase()} not known` : "No estimate";
}

export const BATTERY_MODEL_TEXT: Record<AircraftBudget["battery_model"], string> = {
  CALIBRATED: "Calibrated",
  UNCALIBRATED: "Not calibrated",
  INSUFFICIENT_DATA: "Not enough data",
  STALE_TELEMETRY: "Battery data old",
  UNSUPPORTED_CONFIGURATION: "No model for this aircraft",
};

export function payloadTone(status: string): FlyTone {
  if (status === "OVER CAPACITY") return "bad";
  if (status === "CAPACITY UNVERIFIED") return "warn";
  return "neutral";
}

export function workloadText(w: AircraftBudget["workload"]): string {
  const parts = [
    w.search ? `${w.search} search` : "",
    w.delivery ? `${w.delivery} delivery` : "",
    w.relook ? `${w.relook} re-look` : "",
  ].filter(Boolean);
  return parts.length ? parts.join(", ") : "No work";
}

// -- the launch area ----------------------------------------------------------
export const AREA_TEXT: Record<LaunchAreaState, string> = {
  AVAILABLE: "Clear",
  RESERVED: "Reserved",
  OCCUPIED: "Occupied",
  CLEARANCE_PENDING: "Waiting for clearance",
  BLOCKED: "Blocked",
  UNKNOWN: "Unknown",
};

export function areaTone(state: LaunchAreaState): FlyTone {
  if (state === "AVAILABLE") return "ok";
  if (state === "RESERVED" || state === "OCCUPIED") return "neutral";
  if (state === "CLEARANCE_PENDING") return "warn";
  if (state === "BLOCKED") return "bad";
  return "unknown";
}

/** One sentence for the area: who has it, or what keeps it from a launch. */
export function areaSentence(view: LaunchAreaView): string {
  if (view.holder) {
    const phase = view.holder.phase === "CLEARANCE_PENDING" ? "until it is seen clear" : view.holder.phase.toLowerCase();
    return `${view.holder.drone_id} has it (${view.holder.purpose.toLowerCase()}, ${phase})`;
  }
  const first = view.blockers[0];
  if (first) return `${first.drone_id}: ${first.reason}`;
  if (view.landing.length) return `${view.landing.join(", ")} coming down`;
  return view.state === "AVAILABLE" ? "No aircraft is in the way" : AREA_TEXT[view.state];
}

const SAFETY_TRANSITIONS = new Set([
  "LAUNCH_REQUEST", "LAUNCH_WAITING", "RESERVATION_GRANTED", "TAKEOFF_STARTED", "AREA_CLEARED",
  "RELEASED", "CLEARANCE_PENDING", "LANDING_REQUEST", "LANDING_CONFLICT", "LANDING_VERIFIED",
  "LANDING_LEFT", "AREA_STATE",
]);

/** Newest first, at most ``limit``: what happened at the launch area. */
export function safetyEvents(history: LaunchAreaEvent[], limit = 30): LaunchAreaEvent[] {
  return history.filter((e) => SAFETY_TRANSITIONS.has(e.transition)).slice(-limit).reverse();
}

export function eventTone(transition: string): FlyTone {
  if (transition === "LANDING_CONFLICT" || transition === "CLEARANCE_PENDING") return "warn";
  if (transition === "AREA_CLEARED" || transition === "RELEASED" || transition === "LANDING_VERIFIED") return "ok";
  return "neutral";
}

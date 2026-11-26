/**
 * Aircraft status and command availability, as pure functions of the card the
 * backend sends.
 *
 * These decide what the console *offers* and how it explains a disabled
 * control. They are a courtesy, not a gate: the backend re-checks every
 * precondition (link, identity, telemetry freshness, battery, GPS, health)
 * before anything is sent, and its answer is what the operator sees.
 */

import type { DroneCard, IdentityStatus } from "../api/types";

export type StatusTone = "ok" | "warn" | "bad" | "unknown" | "info" | "neutral";

export function identityLabel(status: IdentityStatus | undefined, reason: string | null = null): {
  label: string;
  tone: StatusTone;
  why: string;
} {
  switch (status) {
    case "VERIFIED":
      return { label: "IDENTITY VERIFIED", tone: "ok", why: "MAVLink system id observed on the wire matches fleet.yaml" };
    case "NOT_PROBED":
      return {
        label: "IDENTITY NOT PROBED",
        tone: "warn",
        why: reason ?? "The identity probe is disabled; the system id was taken from configuration, not observed",
      };
    case "REJECTED":
      return { label: "IDENTITY REJECTED", tone: "bad", why: reason ?? "A different aircraft answered on this endpoint" };
    default:
      return { label: "IDENTITY UNVERIFIED", tone: "warn", why: reason ?? "No identity has been observed on this link yet" };
  }
}

/** One-word readiness, derived only from what the aircraft reports. */
export function readiness(card: DroneCard): { tone: StatusTone; label: string; why: string } {
  if (card.identity_status === "REJECTED") {
    return { tone: "bad", label: "WRONG AIRCRAFT", why: card.identity_reason ?? "Identity rejected" };
  }
  if (card.connection_state !== "CONNECTED" && card.connection_state !== "DEGRADED") {
    return { tone: "bad", label: "NO LINK", why: `Link is ${card.connection_state}` };
  }
  if (!card.identity_verified) return { tone: "warn", label: "UNVERIFIED", why: "MAVLink identity not verified" };
  const missing = [
    card.battery_status === "NO_DATA" ? "BATTERY" : null,
    card.gps_status === "NO_DATA" ? "GPS" : null,
  ].filter((m): m is string => m !== null);
  if (missing.length) {
    return {
      tone: "unknown",
      label: `NO ${missing.join(" / ")} DATA`,
      why: `Link up and identity verified, but no ${missing.join(" or ").toLowerCase()} telemetry is being reported`,
    };
  }
  if (card.gps_fix && !["FIX_3D", "FIX_DGPS", "RTK_FLOAT", "RTK_FIXED", "FIX_STATIC", "FIX_PPP"].includes(card.gps_fix)) {
    return { tone: "warn", label: "NO GPS FIX", why: `GPS reports ${card.gps_fix}; there is no position` };
  }
  if (card.connection_state === "DEGRADED") return { tone: "warn", label: "DEGRADED", why: "Telemetry has gone quiet" };
  return { tone: "ok", label: "REPORTING", why: "Link up, identity verified, telemetry arriving" };
}

export type AircraftCommand = "arm" | "disarm" | "takeoff" | "land" | "rtl" | "hold" | "goto";

const RECOVERY: ReadonlySet<AircraftCommand> = new Set(["hold", "rtl", "land"]);

export interface CommandContext {
  canOperate: boolean;
  roleReason: string;
  /** Backend ENVIRONMENT. Flight-initiating commands are not offered on the bench. */
  environment: string | null;
}

/**
 * Why a command is not offered right now, or null if it is.
 * Mirrors the backend's preconditions; the backend still decides.
 */
export function commandUnavailable(card: DroneCard, command: AircraftCommand, ctx: CommandContext): string | null {
  if (!ctx.canOperate) return ctx.roleReason;
  if ((command === "takeoff" || command === "goto") && ctx.environment === "bench") {
    return "Bench environment: take-off and fly-to are not offered. Propellers-off bench tests use arm, disarm, hold, RTL and land only.";
  }
  if (card.identity_status === "REJECTED") {
    return `Identity rejected — a different aircraft is on this endpoint. ${card.identity_reason ?? ""}`.trim();
  }
  const linkUp = card.connection_state === "CONNECTED";
  const degraded = card.connection_state === "DEGRADED";
  if (!linkUp && !(degraded && RECOVERY.has(command))) {
    return degraded
      ? "Link is DEGRADED; only hold, RTL and land are offered on a degraded link."
      : `No link to ${card.drone_id} (${card.connection_state}).`;
  }
  if (!card.identity_verified) return "MAVLink identity has not been verified on this link.";
  // The backend's own static gates (telemetry-only link, not yet validated
  // on ArduPilot): shown here so the button is greyed out with the same reason.
  const blocked = card.command_blocks?.[command.toUpperCase()];
  if (blocked) return blocked;
  if (card.busy_with_command) return `${card.drone_id} is executing ${card.busy_with_command}; one command at a time.`;

  const armedKnown = card.armed !== null && card.armed_status !== "NO_DATA";
  const inAirKnown = card.in_air !== null && card.in_air_status !== "NO_DATA";
  switch (command) {
    case "arm":
      if (!armedKnown) return "Armed state is not being reported.";
      if (card.armed) return "Already armed.";
      return null;
    case "disarm":
      if (!armedKnown) return "Armed state is not being reported.";
      if (!card.armed) return "Already disarmed.";
      if (inAirKnown && card.in_air) return "Reported airborne; the autopilot refuses to disarm in flight.";
      return null;
    case "takeoff":
      if (inAirKnown && card.in_air) return "Already airborne.";
      return null;
    case "land":
    case "rtl":
      if (inAirKnown && card.in_air === false) return "Reported on the ground.";
      return null;
    default:
      return null;
  }
}

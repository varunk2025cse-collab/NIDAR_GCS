/**
 * Aircraft status and command availability, as pure functions of the card the
 * backend sends.
 *
 * These decide what the console offers and explain disabled controls. The
 * backend remains authoritative, and this frontend also fails closed while
 * execution authorization is not implemented.
 */

import type { DroneCard, IdentityStatus } from "../api/types";

export type StatusTone = "ok" | "warn" | "bad" | "unknown" | "info" | "neutral";

export const EXECUTION_UNAVAILABLE_REASON =
  "Aircraft execution is unavailable: backend execution authorization has not been implemented. Mission approval and operator role do not authorize aircraft actions.";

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

/** Telemetry reporting status, not flight readiness. */
export function readiness(card: DroneCard): { tone: StatusTone; label: string; why: string } {
  if (card.identity_status === "REJECTED") {
    return { tone: "bad", label: "WRONG AIRCRAFT", why: card.identity_reason ?? "Identity rejected" };
  }
  if (card.connection_state !== "CONNECTED" && card.connection_state !== "DEGRADED") {
    return { tone: "bad", label: "NO LINK", why: `Link is ${card.connection_state}` };
  }
  if (!card.identity_verified) return { tone: "warn", label: "UNVERIFIED", why: "MAVLink identity not verified" };
  const missing = [
    (card.battery_status !== "FRESH" && card.battery_status !== "STALE") || card.battery_percent === null ? "BATTERY" : null,
    (card.gps_status !== "FRESH" && card.gps_status !== "STALE") || card.gps_fix === null ? "GPS" : null,
    (card.position_status !== "FRESH" && card.position_status !== "STALE") || card.latitude === null || card.longitude === null
      ? "POSITION"
      : null,
  ].filter((m): m is string => m !== null);
  if (missing.length) {
    return {
      tone: "unknown",
      label: `NO ${missing.join(" / ")} DATA`,
      why: `Link up and identity verified, but no ${missing.join(" or ").toLowerCase()} telemetry is being reported`,
    };
  }
  const stale = [
    card.battery_status === "STALE" ? "BATTERY" : null,
    card.gps_status === "STALE" ? "GPS" : null,
    card.position_status === "STALE" ? "POSITION" : null,
  ].filter((m): m is string => m !== null);
  if (stale.length) {
    return {
      tone: "warn",
      label: `STALE ${stale.join(" / ")}`,
      why: `Last-known ${stale.join(", ").toLowerCase()} telemetry is not fresh. This is not flight readiness.`,
    };
  }
  if (card.gps_fix && !["FIX_3D", "FIX_DGPS", "RTK_FLOAT", "RTK_FIXED", "FIX_STATIC", "FIX_PPP"].includes(card.gps_fix)) {
    return { tone: "warn", label: "NO GPS FIX", why: `GPS reports ${card.gps_fix}; there is no position` };
  }
  if (card.connection_state === "DEGRADED") return { tone: "warn", label: "DEGRADED", why: "Telemetry has gone quiet" };
  return {
    tone: "info",
    label: "TELEMETRY FRESH",
    why: "Required battery, GPS, and position telemetry is fresh. This does not mean flight-ready.",
  };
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
 * Why a command is unavailable right now, or null if all local checks pass.
 * Even when local checks pass, aircraft execution remains unavailable until
 * the backend implements an authoritative execution-authorization signal.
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

  const armedKnown = card.armed !== null && card.armed_status === "FRESH";
  const inAirKnown = card.in_air !== null && card.in_air_status === "FRESH";
  switch (command) {
    case "arm":
      if (!armedKnown) return card.armed_status === "STALE" ? "Armed state is stale." : "Armed state is not being reported.";
      if (card.armed) return "Already armed.";
      return EXECUTION_UNAVAILABLE_REASON;
    case "disarm":
      if (!armedKnown) return card.armed_status === "STALE" ? "Armed state is stale." : "Armed state is not being reported.";
      if (!card.armed) return "Already disarmed.";
      if (inAirKnown && card.in_air) return "Reported airborne; the autopilot refuses to disarm in flight.";
      if (!inAirKnown) return card.in_air_status === "STALE" ? "Airborne state is stale." : "Airborne state is not being reported.";
      return EXECUTION_UNAVAILABLE_REASON;
    case "takeoff":
      if (inAirKnown && card.in_air) return "Already airborne.";
      if (!inAirKnown) return card.in_air_status === "STALE" ? "Airborne state is stale." : "Airborne state is not being reported.";
      return EXECUTION_UNAVAILABLE_REASON;
    case "land":
    case "rtl":
      if (inAirKnown && card.in_air === false) return "Reported on the ground.";
      if (!inAirKnown) return card.in_air_status === "STALE" ? "Airborne state is stale." : "Airborne state is not being reported.";
      return EXECUTION_UNAVAILABLE_REASON;
    default:
      return EXECUTION_UNAVAILABLE_REASON;
  }
}

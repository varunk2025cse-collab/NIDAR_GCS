import type { DroneCard, SafetyState } from "../api/types";

/**
 * The permanent safety strip (audit UX-01..04).
 *
 * Every value comes from the backend: execution, environment and the
 * configured/enabled counts from `SafetyState` (which the backend obtains by
 * asking its real execution gate), the linked count from live aircraft cards.
 * When the backend has not answered, a value is UNKNOWN -- never a guess, and
 * never "DISABLED" merely because that is the usual answer.
 *
 * Tone is never the only signal: each value is also spelled out in words.
 */
export type SafetyTone = "ok" | "warn" | "fault" | "unknown" | "info";

export interface SafetyItem {
  key: "execution" | "environment" | "aircraft" | "backend" | "data";
  label: string;
  value: string;
  tone: SafetyTone;
  /** Longer explanation for the tooltip and screen readers. */
  detail: string;
}

export type BackendLink = "CONNECTING" | "OPEN" | "RECONNECTING" | "CLOSED";

export interface SafetyInput {
  safety: SafetyState | null;
  cards: DroneCard[];
  link: BackendLink;
  /** fleetTelemetryLabel(cards, link === "OPEN") from lib/operatorStatus. */
  telemetry: string;
}

export function executionItem(safety: SafetyState | null, link: BackendLink): SafetyItem {
  if (!safety) {
    return {
      key: "execution", label: "EXECUTION", value: "UNKNOWN", tone: "unknown",
      detail: "The backend has not reported whether aircraft execution is available.",
    };
  }
  const cached = link !== "OPEN" ? " · LAST REPORTED" : "";
  if (safety.execution.state === "DISABLED") {
    return {
      key: "execution", label: "EXECUTION", value: `DISABLED${cached}`, tone: "info",
      detail: safety.execution.reason,
    };
  }
  return {
    key: "execution", label: "EXECUTION", value: `AVAILABLE${cached}`, tone: "warn",
    detail: `The backend execution gate accepts protected commands. ${safety.execution.reason}`,
  };
}

export function environmentItem(safety: SafetyState | null): SafetyItem {
  if (!safety) {
    return {
      key: "environment", label: "ENVIRONMENT", value: "UNKNOWN", tone: "unknown",
      detail: "The backend has not reported its configured environment.",
    };
  }
  const env = safety.environment.toUpperCase();
  return {
    key: "environment", label: "ENVIRONMENT", value: `${env} · SOURCE ${safety.aircraft_source}`,
    tone: safety.aircraft_source === "UNVERIFIED" ? "warn" : "info",
    detail:
      `Configured environment: ${env}. Aircraft source: ${safety.aircraft_source} ` +
      "(from verified aircraft identities only; the configured environment is not evidence " +
      "of what is on the other end of a link).",
  };
}

export function aircraftItem(safety: SafetyState | null, cards: DroneCard[]): SafetyItem {
  const linked = cards.filter((card) => card.connection_state === "CONNECTED").length;
  if (!safety) {
    return {
      key: "aircraft", label: "AIRCRAFT", value: `${linked} LINKED · CONFIGURED UNKNOWN`, tone: "unknown",
      detail: "Configured and enabled aircraft counts have not been received from the backend.",
    };
  }
  const { enabled, configured } = safety.fleet;
  const tone: SafetyTone = enabled === 0 ? "unknown" : linked < enabled ? "fault" : "ok";
  const disabled = safety.aircraft.filter((a) => !a.enabled).map((a) => a.drone_id);
  return {
    key: "aircraft", label: "AIRCRAFT",
    value: `${linked} LINKED / ${enabled} ENABLED / ${configured} CONFIGURED`,
    tone,
    detail:
      `${linked} of ${enabled} enabled aircraft have a live link. ${configured} are configured` +
      (disabled.length ? `; ${disabled.join(", ")} disabled for this session.` : "."),
  };
}

export function backendItem(link: BackendLink): SafetyItem {
  const value = link === "OPEN" ? "CONNECTED" : link === "CLOSED" ? "DISCONNECTED" : link;
  const tone: SafetyTone = link === "OPEN" ? "ok" : link === "CLOSED" ? "fault" : "warn";
  return {
    key: "backend", label: "BACKEND", value, tone,
    detail: "Ground-station backend live link. Aircraft links are reported separately.",
  };
}

export function dataItem(cards: DroneCard[], label: string): SafetyItem {
  const linked = cards.some((card) => card.connection_state === "CONNECTED");
  const value = label.replace(/^TELEMETRY /, "");
  const tone: SafetyTone =
    label === "TELEMETRY FRESH" ? "ok"
      : label === "NO TELEMETRY" ? (linked ? "fault" : "unknown")
        : label === "TELEMETRY UNKNOWN" ? "unknown"
          : "warn";
  return {
    key: "data", label: "TELEMETRY", value, tone,
    detail: "Freshness of position, battery, GPS, mode and armed state across enabled aircraft.",
  };
}

export function safetyItems({ safety, cards, link, telemetry }: SafetyInput): SafetyItem[] {
  return [
    executionItem(safety, link),
    environmentItem(safety),
    aircraftItem(safety, cards),
    backendItem(link),
    dataItem(cards, telemetry),
  ];
}

/** Top-bar fleet count: linked of enabled, with configured alongside (UX-04). */
export function fleetCount(safety: SafetyState | null, cards: DroneCard[]): { text: string; title: string } {
  const linked = cards.filter((card) => card.connection_state === "CONNECTED").length;
  if (!safety) return { text: `${linked}/?`, title: `${linked} linked; enabled and configured counts unknown` };
  const { enabled, configured } = safety.fleet;
  return {
    text: `${linked}/${enabled} · ${configured} cfg`,
    title: `${linked} linked of ${enabled} enabled aircraft; ${configured} configured`,
  };
}

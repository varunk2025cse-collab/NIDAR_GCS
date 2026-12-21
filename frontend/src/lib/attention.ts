import type { DroneCard, SafetyState } from "../api/types";

/**
 * Conditions that need the operator but are not (yet) backend alerts.
 *
 * Audit UX-03: Overview showed a green "nothing needs attention" while D1
 * had no link, because only alerts were consulted. Overall calm now requires
 * every enabled aircraft to be linked with a verified identity, the backend
 * link to be up and the safety state to be known -- not just zero alerts.
 */
export interface AttentionCondition {
  id: string;
  severity: "WARNING" | "CRITICAL";
  title: string;
  detail: string;
  droneId: string | null;
}

export function attentionConditions(
  cards: DroneCard[],
  safety: SafetyState | null,
  backendOpen: boolean,
): AttentionCondition[] {
  const out: AttentionCondition[] = [];
  if (!backendOpen) {
    out.push({
      id: "backend-link",
      severity: "CRITICAL",
      title: "Backend live link is down",
      detail: "Aircraft and alert data shown may be out of date until the link recovers.",
      droneId: null,
    });
  }
  if (!safety) {
    out.push({
      id: "safety-unknown",
      severity: "WARNING",
      title: "Safety state not received",
      detail: "Execution availability and configured aircraft are unknown.",
      droneId: null,
    });
  }
  for (const card of cards) {
    if (card.connection_state !== "CONNECTED") {
      out.push({
        id: `link-${card.drone_id}`,
        severity: "WARNING",
        title: `${card.drone_id} has no live link`,
        detail: `Link state ${card.connection_state}. No telemetry is being received from this aircraft.`,
        droneId: card.drone_id,
      });
    } else if (!card.identity_verified) {
      out.push({
        id: `identity-${card.drone_id}`,
        severity: "WARNING",
        title: `${card.drone_id} identity is not verified`,
        detail: card.identity_reason ?? "The link is up but the aircraft has not proved which vehicle it is.",
        droneId: card.drone_id,
      });
    }
  }
  return out;
}

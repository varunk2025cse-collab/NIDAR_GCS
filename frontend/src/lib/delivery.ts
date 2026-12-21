/**
 * Stage F6: how the console words the orchestrated kit deliveries.
 *
 * The backend decides and records; this only states it. Two things are never
 * said: that a kit was delivered before the backend records it, and where a
 * kit landed (nothing measures that -- only where the aircraft was).
 */

import type { DeliveryAttempt, DeliveryProgress } from "../api/types";

export type StageTone = "ok" | "warn" | "bad" | "info" | "neutral";

const STAGE: Record<string, [StageTone, string]> = {
  WAITING: ["warn", "WAITING"],
  ASSIGNED: ["info", "ASSIGNED"],
  SENT: ["info", "PLAN SENT"],
  EN_ROUTE: ["info", "EN ROUTE"],
  HOLDING: ["info", "HOLDING OVER SURVIVOR"],
  RELEASE_COMMANDED: ["warn", "RELEASE COMMANDED"],
  RELEASE_UNKNOWN: ["bad", "RELEASE NOT ANSWERED"],
  FLIGHT_UNKNOWN: ["bad", "FLIGHT NOT KNOWN"],
  DELIVERED: ["ok", "DELIVERED"],
  FAILED: ["bad", "NOT DELIVERED"],
  BLOCKED: ["bad", "BLOCKED"],
  CANCELLED: ["neutral", "CANCELLED"],
};

/** An unknown stage is shown as it is, never as a good one. */
export function stageView(stage: string): { tone: StageTone; label: string } {
  const [tone, label] = STAGE[stage] ?? (["neutral", stage.replace(/_/g, " ")] as [StageTone, string]);
  return { tone, label };
}

const OUTCOME: Record<string, string> = {
  DELIVERED: "delivered",
  RELEASE_NOT_EVIDENCED: "released, but not shown to be over the drop point; not counted as delivered",
  RELEASE_OUTCOME_UNKNOWN: "release never answered; the kit may or may not have dropped",
  HOLD_ENDED_NO_RELEASE: "no release during the hold; kit still aboard",
  FLIGHT_ABANDONED: "left its plan before a release; kit still aboard",
  AIRCRAFT_LOST: "aircraft lost before a release",
};

const metres = (v: number | null): string | null => (typeof v === "number" ? `${v.toFixed(1)} m` : null);

/** One flight: who flew, how it ended, and what the release evidence shows. */
export function attemptLine(a: DeliveryAttempt): string {
  const end = a.outcome ? (OUTCOME[a.outcome] ?? a.outcome.replace(/_/g, " ").toLowerCase()) : "under way";
  const parts = [`Flight ${a.number}: ${a.drone_id ?? "?"} — ${end}`];
  if (a.outcome === "DELIVERED") {
    const drop = metres(a.aircraft_to_drop_point_m);
    const estimate = metres(a.aircraft_to_estimate_m);
    if (drop) parts.push(`aircraft ${drop} from the drop point at the release`);
    if (estimate) {
      parts.push(
        `${estimate} from the survivor's estimated position (${a.estimate_accuracy_m != null ? `itself ±${a.estimate_accuracy_m.toFixed(1)} m` : "accuracy unknown"})`,
      );
    }
    parts.push("landing position not measured");
  } else if (a.kit_used) {
    parts.push("kit counted as used");
  }
  return parts.join("; ");
}

/** Deliveries the orchestrator still works on: no manual record beside them. */
export function openFor(progress: readonly DeliveryProgress[], survivorId: string): boolean {
  return progress.some((d) => d.survivor_id === survivorId && !["COMPLETED", "CANCELLED"].includes(d.state));
}

export interface KitChecklist {
  kits_loaded: string[];
  kit_mass_g: number | null;
  /** Why it cannot be recorded yet; null when it can. */
  error: string | null;
}

/** The pre-Start kit checklist as it will be sent. No kits is a valid answer. */
export function kitChecklist(loaded: ReadonlySet<string>, massText: string): KitChecklist {
  const kits_loaded = [...loaded].sort();
  if (kits_loaded.length === 0) return { kits_loaded, kit_mass_g: null, error: null };
  const text = massText.trim();
  if (!/^\d+$/.test(text) || Number(text) < 1 || Number(text) > 20000) {
    return { kits_loaded, kit_mass_g: null, error: "Enter the kit mass in whole grams (1–20000)." };
  }
  return { kits_loaded, kit_mass_g: Number(text), error: null };
}

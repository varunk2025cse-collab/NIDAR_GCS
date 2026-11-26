/**
 * Survivor evidence as the console states it.
 *
 * Corroboration is *independent sightings*, the rule the backend confirms with
 * (app/ai/evidence.py): a different aircraft, or the same aircraft again after
 * a gap. Several detections of one pass -- frames, a re-sent track, a tracker
 * that split one person in two -- are one sighting, not several. The backend
 * reports the count on the survivor detail; the local computation below is
 * only a fallback for an older backend and mirrors that rule exactly.
 */

import type { DetectionRecord, SurvivorDetail } from "../api/types";

/** Backend default for SURVIVOR__INDEPENDENT_OBSERVATION_GAP_S. */
export const DEFAULT_GAP_S = 30;
/** Backend default for SURVIVOR__CORROBORATIONS_FOR_CONFIRM. */
export const DEFAULT_REQUIRED = 2;

export function independentSightings(sightings: { drone: string; at: number }[], gapS: number): number {
  const lastCounted = new Map<string, number>();
  let count = 0;
  for (const s of [...sightings].sort((a, b) => a.at - b.at)) {
    const previous = lastCounted.get(s.drone);
    if (previous === undefined || (s.at - previous) / 1000 >= gapS) {
      lastCounted.set(s.drone, s.at);
      count += 1;
    }
  }
  return count;
}

export interface Corroboration {
  independent: number;
  required: number;
  accepted: number;
  aircraft: number;
  /** True when the number came from the backend rather than the fallback. */
  fromBackend: boolean;
}

export function corroboration(d: Pick<SurvivorDetail, "detections"> & Partial<Pick<SurvivorDetail, "independent_sightings" | "sightings_required" | "independent_gap_s">>): Corroboration {
  const accepted = d.detections.filter((x) => x.accepted);
  const aircraft = new Set(accepted.map((x) => x.drone_id).filter(Boolean)).size;
  const fromBackend = typeof d.independent_sightings === "number";
  const independent = fromBackend
    ? (d.independent_sightings as number)
    : independentSightings(
        accepted.map((x) => ({ drone: x.drone_id ?? "unknown", at: Date.parse(x.detected_at) })).filter((s) => !Number.isNaN(s.at)),
        d.independent_gap_s ?? DEFAULT_GAP_S,
      );
  return { independent, required: d.sightings_required ?? DEFAULT_REQUIRED, accepted: accepted.length, aircraft, fromBackend };
}

/** An image the GCS can show: a URL, or an authenticated companion upload. */
export function viewableImage(x: Pick<DetectionRecord, "image_reference">): boolean {
  const ref = x.image_reference ?? "";
  return /^https?:\/\//.test(ref) || ref.startsWith("evidence:");
}

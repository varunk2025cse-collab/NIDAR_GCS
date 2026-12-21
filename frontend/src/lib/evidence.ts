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

import type { DetectionRecord, SurvivorDetail, SurvivorEvidence } from "../api/types";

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

/* ---- Stage E5: the evidence chain, stated -------------------------------- */

export interface ChainVerdict {
  tone: "ok" | "warn" | "bad" | "neutral";
  headline: string;
  lines: string[];
}

type ChainInput = Pick<SurvivorEvidence, "state" | "verdict" | "relooks" | "merged_into">;

/**
 * One sentence for why the record is in its state, from the backend's chain.
 * An administrator confirmation is never presented as detection evidence.
 */
export function chainVerdict(c: ChainInput): ChainVerdict {
  const v = c.verdict;
  const counted = `${v.counted_sightings} of ${v.sightings_required} counted sighting(s)`;
  if (v.confirmation?.source === "OPERATOR") {
    return {
      tone: "warn",
      headline: "Administrator confirmation — not detection evidence",
      lines: [`${counted}; no aid delivery is created from an administrator confirmation.`],
    };
  }
  if (v.confirmation) {
    return { tone: "ok", headline: "Confirmed from detection evidence", lines: [counted] };
  }
  if (c.state === "DUPLICATE") {
    return {
      tone: "neutral",
      headline: `Merged into ${c.merged_into?.survivor_code ?? "another record"}`,
      lines: ["Its detections moved to that record; a merge is never evidence."],
    };
  }
  if (c.state === "LOST") {
    const attempts = c.relooks.reduce((n, r) => n + r.attempts.length, 0);
    return {
      tone: "bad",
      headline: "Not confirmed after automatic re-looks",
      lines: [`${counted}; ${attempts} re-look attempt(s).`, "A new detection reopens this record."],
    };
  }
  if (c.state === "REJECTED" || c.state === "CANCELLED") {
    return { tone: "neutral", headline: `Record ${c.state.toLowerCase()}`, lines: [counted] };
  }
  const open = c.relooks.find((r) => !["COMPLETED", "CANCELLED"].includes(r.state));
  const lines = v.missing.length ? v.missing.map((m) => `Needs ${m}`) : [counted];
  if (open) {
    const attempt = open.attempts[open.attempts.length - 1]?.attempt ?? 1;
    lines.push(
      `Automatic re-look attempt ${attempt}: ${open.state.toLowerCase()}` +
        (open.assigned_drone_id ? ` (${open.assigned_drone_id})` : "") +
        (open.blocked_reason ? ` — ${open.blocked_reason}` : ""),
    );
  }
  return { tone: v.missing.length ? "warn" : "ok", headline: v.missing.length ? "Awaiting detection evidence" : counted, lines };
}

/** Short label for why a detection counts or not (backend codes). */
export const DETECTION_CODE_LABEL: Record<string, string> = {
  SIGHTING_START: "Sighting",
  SAME_TRACK: "Same track",
  WITHIN_GAP: "Too soon",
  REFUSED: "Refused",
  MERGED: "Merged",
  NO_TRACK: "No track",
  NO_FRAME_COUNT: "No frame count",
  TRACK_TOO_SHORT: "Track too short",
};

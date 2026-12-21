/**
 * Presentation rules for mission setup and the Setup / Execution / Debrief
 * mode. The mode and every fact here come from the backend
 * (GET /missions/{id}/setup); this module only decides how to show them.
 *
 * The start gate lists every reason START MISSION is unavailable. In this
 * build the backend reports execution authorisation as UNAVAILABLE, so the
 * gate can never open; the other reasons are still listed so the operator
 * sees what setup work remains.
 */
import type { BoundaryImportResult, MissionSetup, OperatingMode } from "../api/types";

export const PREFLIGHT_FRESH_S = 120;

export interface StartGate {
  available: boolean;
  reasons: string[];
}

export function startGate(setup: MissionSetup | null, nowMs: number): StartGate {
  if (!setup) return { available: false, reasons: ["Mission setup status is UNKNOWN (not loaded from the backend)."] };
  const reasons: string[] = [];
  if (setup.mode !== "SETUP") reasons.push(`The mission is in ${setup.mode} mode; it can only be started from SETUP.`);
  if (!setup.boundary.present) reasons.push("No search boundary: import the mission file.");
  const p = setup.plan;
  if (p.sector_count === 0) reasons.push("No plan: generate the automatic plan.");
  else {
    if (p.routed_sector_count < p.sector_count) reasons.push(`${p.sector_count - p.routed_sector_count} of ${p.sector_count} sectors have no search route.`);
    if (p.assigned_sector_count < p.sector_count) reasons.push(`${p.sector_count - p.assigned_sector_count} of ${p.sector_count} sectors have no scout allocated.`);
  }
  if (!setup.preflight) reasons.push("Readiness is UNKNOWN: preflight has not been run.");
  else {
    const age = (nowMs - Date.parse(setup.preflight.ran_at)) / 1000;
    if (!setup.preflight.ready) reasons.push(`Preflight has ${setup.preflight.blocking_count} blocking FAIL or UNKNOWN check(s).`);
    else if (!(age <= PREFLIGHT_FRESH_S)) reasons.push("The last passing preflight is out of date; run it again.");
  }
  // Fail closed: anything other than an explicit AVAILABLE keeps the gate shut.
  if ((setup.execution_authorization as string) !== "AVAILABLE") {
    reasons.push("Execution authorisation is UNAVAILABLE in this build: no aircraft action can be issued.");
  }
  return { available: reasons.length === 0, reasons };
}

export interface ModeView {
  label: string;
  tone: "info" | "warn" | "neutral" | "unknown";
  detail: string;
}

export function modeView(mode: OperatingMode | null | undefined): ModeView {
  switch (mode) {
    case "SETUP":
      return { label: "SETUP", tone: "info", detail: "Import, plan and check readiness. Nothing is flying." };
    case "EXECUTION":
      return { label: "EXECUTION", tone: "warn", detail: "Mission configuration is locked. Only ABORT and RECALL are intended operator actions." };
    case "DEBRIEF":
      return { label: "DEBRIEF", tone: "neutral", detail: "The mission has ended. Records are read-only." };
    default:
      return { label: "MODE UNKNOWN", tone: "unknown", detail: "The backend has not reported the mission mode." };
  }
}

export function formatHectares(m2: number | null | undefined): string {
  if (m2 === null || m2 === undefined || !Number.isFinite(m2)) return "—";
  return `${(m2 / 10_000).toFixed(2)} ha (${Math.round(m2).toLocaleString("en-US")} m²)`;
}

/** Tone for a decision outcome: only APPLIED is good; FAILED is an error,
 *  BLOCKED / REJECTED (and anything unrecognised) a warning. */
export function decisionTone(outcome: string): "ok" | "warn" | "bad" {
  if (outcome === "APPLIED") return "ok";
  if (outcome === "FAILED") return "bad";
  return "warn";
}

export function interventionLabel(setup: MissionSetup | null): string {
  if (!setup) return "UNKNOWN";
  const n = setup.operator_inputs.interventions;
  return `${n} intervention${n === 1 ? "" : "s"}`;
}

/** Facts shown for an imported file, in display order. */
export function importFacts(r: BoundaryImportResult): [string, string][] {
  return [
    ["File", `${r.filename} · ${r.format ?? "unknown format"} · ${r.size_bytes.toLocaleString("en-US")} bytes`],
    ["Area", formatHectares(r.area_m2)],
    ["Vertices", r.boundary ? String(r.boundary.length) : "—"],
    ["Coordinates", r.crs["input"] ?? "—"],
    ["Planning projection", r.planning_crs ?? "—"],
    ["Launch point", r.launch_point ? `${r.launch_point.latitude.toFixed(6)}, ${r.launch_point.longitude.toFixed(6)}` : "not in file"],
    ["SHA-256", `${r.sha256.slice(0, 16)}…`],
  ];
}

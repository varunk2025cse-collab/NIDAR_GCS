/**
 * Stage C part 1 panels: mission-file import, automatic plan, the
 * Setup / Execution / Debrief mode bar, and the decision log.
 *
 * Every fact shown comes from the backend. Nothing here can command an
 * aircraft: START MISSION is shown with the reasons it is unavailable and has
 * no action attached, because the backend reports execution authorisation as
 * UNAVAILABLE in this build.
 */
import { useRef, useState } from "react";
import { api } from "../api/client";
import type { AutoPlanResult, BoundaryImportResult, LatLng, Mission, MissionSetup } from "../api/types";
import { decisionTone, formatHectares, importFacts, interventionLabel, modeView, startGate } from "../lib/missionSetup";
import { useAction, useQuery, type Query } from "../lib/query";
import { ExecutionButton } from "./ExecutionControls";
import { Chip, type Tone } from "./primitives";
import { Button, ErrorNotice, Field, KV, Notice, fmtDuration, fmtTime, parseNumber } from "./ui";

export function useMissionSetup(missionId: string | null): Query<MissionSetup> {
  return useQuery(missionId ? (signal) => api.missionSetup(missionId, signal) : null, [missionId], { intervalMs: 5000 });
}

/* -------------------------------------------------------------------------- */
/* mode bar                                                                   */
/* -------------------------------------------------------------------------- */

const MODE_TONE: Record<string, Tone> = { info: "info", warn: "warn", neutral: "neutral", unknown: "unknown" };

export function MissionModeBar({ setup, compact = false }: { setup: Query<MissionSetup>; compact?: boolean }) {
  const s = setup.data;
  const view = modeView(setup.error && !s ? null : s?.mode);
  const gate = startGate(s, Date.now());
  return (
    <section className={`modebar modebar--${(s?.mode ?? "unknown").toLowerCase()}`} aria-label="Mission mode">
      <div className="modebar__head">
        <Chip tone={MODE_TONE[view.tone] ?? "unknown"} title={view.detail}>{view.label}</Chip>
        <span className="modebar__detail">{view.detail}</span>
        <span className="spacer" />
        {s && s.mode !== "SETUP" ? (
          <>
            <Chip tone={s.operator_inputs.interventions > 0 ? "warn" : "neutral"} title={s.operator_inputs.source}>
              {interventionLabel(s)}
            </Chip>
            <Chip tone="neutral" title="ABORT and RECALL requests recorded on this mission">
              {s.operator_inputs.safety_actions} safety action{s.operator_inputs.safety_actions === 1 ? "" : "s"}
            </Chip>
          </>
        ) : null}
      </div>
      {s && s.mode === "SETUP" && !compact ? (
        <>
          <ol className="modebar__steps">
            <SetupStep
              label="Mission file"
              state={s.boundary.present ? "PASS" : "FAIL"}
              detail={
                s.boundary.imported_file
                  ? `${s.boundary.imported_file.filename} · ${formatHectares(s.boundary.imported_file.area_m2)} · ${fmtTime(s.boundary.imported_file.imported_at)}`
                  : s.boundary.present
                    ? "boundary drawn by hand (no file imported)"
                    : "no search boundary"
              }
            />
            <SetupStep
              label="Plan"
              state={s.plan.sector_count > 0 && s.plan.routed_sector_count === s.plan.sector_count && s.plan.assigned_sector_count === s.plan.sector_count ? "PASS" : s.plan.sector_count > 0 ? "FAIL" : "FAIL"}
              detail={s.plan.sector_count ? `${s.plan.sector_count} sectors · ${s.plan.routed_sector_count} routed · ${s.plan.assigned_sector_count} allocated` : "not generated"}
            />
            <SetupStep
              label="Readiness"
              state={s.preflight ? (s.preflight.ready ? "PASS" : "FAIL") : "UNKNOWN"}
              detail={s.preflight ? `${s.preflight.ready ? "ready" : `${s.preflight.blocking_count} blocking`} · preflight ${fmtTime(s.preflight.ran_at)}` : "preflight not run"}
            />
            <SetupStep label="Execution authorisation" state="FAIL" detail="UNAVAILABLE in this build" />
          </ol>
          <div className="modebar__start">
            {/* No click handler exists: ExecutionButton is always disabled while
                the backend reports execution authorisation UNAVAILABLE. */}
            <ExecutionButton variant="primary" icon="play">
              Hold to START MISSION
            </ExecutionButton>
            <ul className="modebar__why">
              {gate.reasons.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
          </div>
        </>
      ) : null}
      {setup.error && !s ? <ErrorNotice error={setup.error} compact /> : null}
    </section>
  );
}

function SetupStep({ label, state, detail }: { label: string; state: "PASS" | "FAIL" | "UNKNOWN"; detail: string }) {
  const tone: Tone = state === "PASS" ? "ok" : state === "FAIL" ? "bad" : "unknown";
  return (
    <li className="modebar__step">
      <Chip tone={tone}>{state}</Chip>
      <div>
        <strong>{label}</strong>
        <span>{detail}</span>
      </div>
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* mission-file import                                                        */
/* -------------------------------------------------------------------------- */

export function MissionFileImport({
  mission,
  readOnlyReason,
  sectorCount,
  onPreview,
  onApplied,
  onResult,
}: {
  mission: Mission;
  readOnlyReason: string | null;
  sectorCount: number;
  onPreview: (points: LatLng[] | null) => void;
  onApplied: () => void;
  /** The backend's latest validation answer for the chosen file (null when cleared). */
  onResult?: (result: BoundaryImportResult | null) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [lat, setLat] = useState("");
  const [lon, setLon] = useState("");
  const [role, setRole] = useState("");
  const check = useAction<BoundaryImportResult>();
  const apply = useAction<BoundaryImportResult>();
  const isCsv = Boolean(file && file.name.toLowerCase().endsWith(".csv"));
  const preview = check.result;
  const blocked = readOnlyReason ?? (sectorCount > 0 ? "Clear the sector plan before replacing the boundary." : null);

  const run = async (f: File) => {
    apply.reset();
    const r = await check.run(() =>
      api.importBoundary(mission.id, f, { apply: false, csvLatitude: lat || undefined, csvLongitude: lon || undefined, csvRole: role || undefined }),
    );
    onPreview(r?.valid && r.boundary ? r.boundary : null);
    onResult?.(r ?? null);
  };

  return (
    <div className="mfile">
      <div className="mfile__row">
        <input
          ref={input}
          type="file"
          accept=".kml,.geojson,.json,.csv"
          className="sr-only"
          aria-label="Mission boundary file"
          onChange={(e) => {
            const f = e.target.files?.[0] ?? null;
            setFile(f);
            onPreview(null);
            onResult?.(null);
            check.reset();
            apply.reset();
            if (f && !f.name.toLowerCase().endsWith(".csv")) void run(f);
          }}
        />
        <Button icon="upload" disabledReason={blocked} onClick={() => input.current?.click()}>
          Import mission file…
        </Button>
        <span className="muted small">KML, GeoJSON, or CSV with chosen columns · validated offline · nothing changes until you apply</span>
      </div>
      {isCsv && file ? (
        <div className="mfile__csv">
          <Field label="Latitude column">
            <input className="in" value={lat} onChange={(e) => setLat(e.target.value)} placeholder="e.g. lat" />
          </Field>
          <Field label="Longitude column">
            <input className="in" value={lon} onChange={(e) => setLon(e.target.value)} placeholder="e.g. lon" />
          </Field>
          <Field label="Role column" hint="optional: boundary / launch">
            <input className="in" value={role} onChange={(e) => setRole(e.target.value)} placeholder="optional" />
          </Field>
          <Button busy={check.busy} disabledReason={!lat || !lon ? "Name the latitude and longitude columns." : null} onClick={() => void run(file)}>
            Validate
          </Button>
        </div>
      ) : null}
      {check.error ? <ErrorNotice error={check.error} /> : null}
      {preview ? (
        <div className={`mfile__result ${preview.valid ? "" : "mfile__result--bad"}`}>
          <Notice tone={preview.valid ? (preview.warnings.length ? "warn" : "ok") : "bad"} title={preview.valid ? `Valid boundary${preview.warnings.length ? ` · ${preview.warnings.length} warning(s)` : ""}` : "Boundary refused"}>
            {preview.valid ? "Shown on the map as a preview. Apply it to make it the mission's search area." : "Nothing was changed. Fix the file and import it again."}
          </Notice>
          <KV rows={importFacts(preview)} />
          {[...preview.errors.map((i) => ({ ...i, bad: true })), ...preview.warnings.map((i) => ({ ...i, bad: false }))].length ? (
            <ul className="mfile__issues">
              {preview.errors.map((i) => (
                <li key={`e-${i.code}-${i.message}`} className="mfile__issue mfile__issue--bad">
                  <Chip tone="bad">{i.code}</Chip> {i.message}
                </li>
              ))}
              {preview.warnings.map((i) => (
                <li key={`w-${i.code}-${i.message}`} className="mfile__issue">
                  <Chip tone="warn">{i.code}</Chip> {i.message}
                </li>
              ))}
            </ul>
          ) : null}
          {preview.valid && file ? (
            <div className="mfile__apply">
              <Button
                variant="primary"
                icon="check"
                busy={apply.busy}
                disabledReason={blocked}
                onClick={() =>
                  void apply
                    .run(() => api.importBoundary(mission.id, file, { apply: true, csvLatitude: lat || undefined, csvLongitude: lon || undefined, csvRole: role || undefined }))
                    .then((r) => {
                      if (r?.applied) {
                        onResult?.(r);
                        onPreview(null);
                        onApplied();
                      }
                    })
                }
              >
                Apply as search area{preview.launch_point ? " and launch point" : ""}
              </Button>
              <Button variant="ghost" onClick={() => { check.reset(); onPreview(null); onResult?.(null); setFile(null); }}>
                Discard
              </Button>
            </div>
          ) : null}
          {apply.error ? <ErrorNotice error={apply.error} /> : null}
        </div>
      ) : null}
      {apply.result?.applied ? (
        <Notice tone="ok" title="Boundary applied">
          {apply.result.filename} · {formatHectares(apply.result.area_m2)} · imported {fmtTime(apply.result.imported_at)}
        </Notice>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* automatic plan                                                             */
/* -------------------------------------------------------------------------- */

const STATUS_TONE: Record<string, Tone> = {
  VALID: "ok", PLANNED: "ok", PARTIAL: "warn", FAILED: "bad", INVALID: "bad", MISSING: "bad",
  UNKNOWN: "unknown", NOT_EVALUATED: "unknown", NOT_GRANTED: "neutral",
};

export function AutoPlanPanel({
  mission,
  readOnlyReason,
  hasArea,
  sectorCount,
  onPlanned,
  showSectorTable = true,
}: {
  mission: Mission;
  readOnlyReason: string | null;
  hasArea: boolean;
  sectorCount: number;
  onPlanned: () => void;
  /** False where the page already lists the saved sectors right below. */
  showSectorTable?: boolean;
}) {
  const [spacing, setSpacing] = useState("");
  const [speed, setSpeed] = useState("");
  const plan = useAction<AutoPlanResult>();
  const spacingN = parseNumber(spacing);
  const speedN = parseNumber(speed);
  const spacingErr = spacingN === null || Number.isNaN(spacingN) || spacingN <= 0 || spacingN > 500 ? "0–500 m, from the camera footprint" : null;
  const speedErr = speedN !== null && (Number.isNaN(speedN) || speedN <= 0 || speedN > 30) ? "0–30 m/s" : null;
  const blocked =
    readOnlyReason ??
    (!hasArea ? "Needs a search boundary." : sectorCount > 0 ? "A plan exists; clear it below to generate a new one." : !mission.search_altitude_m ? "Set the search altitude in Mission details." : spacingErr || speedErr ? "Check the inputs." : null);
  const r = plan.result;

  return (
    <div className="autoplan">
      <div className="autoplan__form">
        <Field label="Line spacing (m)" error={spacing ? spacingErr : null} hint="camera ground footprint × (1 − overlap)">
          <input className="in" inputMode="decimal" value={spacing} onChange={(e) => setSpacing(e.target.value)} placeholder="e.g. 20" />
        </Field>
        <Field label="Cruise speed (m/s)" error={speedErr} hint="optional; enables duration estimate">
          <input className="in" inputMode="decimal" value={speed} onChange={(e) => setSpeed(e.target.value)} placeholder="optional" />
        </Field>
        <Button
          variant="primary"
          icon="route"
          busy={plan.busy}
          disabledReason={blocked}
          onClick={() =>
            void plan
              .run(() => api.autoPlan(mission.id, { line_spacing_m: spacingN as number, ...(speedN ? { speed_mps: speedN } : {}) }))
              .then((res) => {
                if (res) onPlanned();
              })
          }
        >
          Generate automatic plan
        </Button>
      </div>
      <p className="muted small">Splits the area into equal sectors, one per assigned scout, lays a search route in each and allocates scouts. No aircraft is contacted.</p>
      {plan.error ? <ErrorNotice error={plan.error} /> : null}
      {r ? (
        <div className="autoplan__result">
          <ul className="autoplan__checks">
            <li>
              <span>Geometry</span> <Chip tone={STATUS_TONE[r.geometry.status] ?? "unknown"}>{r.geometry.status}</Chip>
              <span className="muted small">{formatHectares(r.geometry.area_m2)}</span>
            </li>
            <li>
              <span>Planning</span> <Chip tone={STATUS_TONE[r.planning.status] ?? "unknown"}>{r.planning.status}</Chip>
              <span className="muted small">
                {r.planning.total_route_length_m !== null ? `${Math.round(r.planning.total_route_length_m).toLocaleString("en-US")} m of route` : "no route"}
                {r.planning.estimated_search_duration_s !== null ? ` · search ≈ ${fmtDuration(r.planning.estimated_search_duration_s)} (scouts in parallel)` : " · duration not estimated"}
              </span>
            </li>
            <li>
              <span>Readiness</span> <Chip tone={STATUS_TONE[r.readiness.status] ?? "unknown"}>{r.readiness.status.replace(/_/g, " ")}</Chip>
              <span className="muted small">{r.readiness.detail}</span>
            </li>
            <li>
              <span>Execution</span> <Chip tone="neutral">{r.execution_authorization.status.replace(/_/g, " ")}</Chip>
              <span className="muted small">{r.execution_authorization.detail}</span>
            </li>
          </ul>
          {showSectorTable && r.planning.sectors.length ? (
            <table className="tbl tbl--compact">
              <thead>
                <tr>
                  <th scope="col">Sector</th>
                  <th scope="col">Area</th>
                  <th scope="col">Route</th>
                  <th scope="col">Est. time</th>
                  <th scope="col">Scout</th>
                </tr>
              </thead>
              <tbody>
                {r.planning.sectors.map((s) => (
                  <tr key={s.sector_code}>
                    <th scope="row">{s.sector_code}</th>
                    <td>{Math.round(s.area_m2).toLocaleString("en-US")} m²</td>
                    <td>{s.route_length_m !== null ? `${Math.round(s.route_length_m)} m` : "—"}</td>
                    <td>{s.estimated_duration_s !== null ? fmtDuration(s.estimated_duration_s) : "—"}</td>
                    <td>{s.drone_id ?? <Chip tone="warn">UNALLOCATED</Chip>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
          {r.planning.issues.length ? (
            <ul className="mfile__issues">
              {r.planning.issues.map((i) => (
                <li key={i.code} className="mfile__issue">
                  <Chip tone={i.code === "DURATION_UNKNOWN" ? "unknown" : "warn"}>{i.code}</Chip> {i.message}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* decision log                                                               */
/* -------------------------------------------------------------------------- */

export function DecisionLogPanel({ missionId }: { missionId: string }) {
  const q = useQuery((signal) => api.missionDecisions(missionId, signal), [missionId], { intervalMs: 5000 });
  const d = q.data;
  return (
    <div className="declog">
      {q.error && !d ? <ErrorNotice error={q.error} compact /> : null}
      {d && d.decisions.length === 0 ? (
        <p className="muted pad">No autonomous decisions recorded for this mission yet.</p>
      ) : null}
      {d?.decisions.length ? (
        <ol className="declog__list">
          {d.decisions.map((x) => (
            <li key={x.event_id} className={`declog__i declog__i--${x.outcome.toLowerCase()}`}>
              <div className="declog__h">
                <span className="mono small">{fmtTime(x.occurred_at)}</span>
                <strong>{x.kind.replace(/_/g, " ")}</strong>
                <Chip tone={decisionTone(x.outcome)}>{x.outcome}</Chip>
                {x.provenance !== "LIVE" ? <Chip tone="vi">{x.provenance ?? "UNKNOWN"} DATA</Chip> : null}
              </div>
              <p>
                {[x.drone_id, x.sector_code].filter(Boolean).join(" · ")}
                {x.drone_id || x.sector_code ? " — " : ""}
                {x.reason}
              </p>
              {x.confidence !== null || x.uncertainty_m !== null ? (
                <p className="muted small">
                  {x.confidence !== null ? `confidence ${x.confidence.toFixed(2)}` : ""}
                  {x.uncertainty_m !== null ? ` · ±${x.uncertainty_m.toFixed(1)} m` : ""}
                </p>
              ) : null}
            </li>
          ))}
        </ol>
      ) : null}
      {d ? (
        <p className="muted small pad">
          Not yet produced by this build: {d.not_yet_implemented.map((k) => k.replace(/_/g, " ").toLowerCase()).join(", ")}.
        </p>
      ) : null}
    </div>
  );
}

/**
 * Survivors and evidence review.
 *
 * A survivor record is the GCS's conclusion; the detections are the evidence.
 * Review shows both, keeps classifier confidence and position accuracy as
 * separate numbers, and makes missing evidence explicit: an operator who
 * confirms without an image must tick that they are doing so.
 */

import { useEffect, useMemo, useState } from "react";
import { api, evidenceObjectUrl } from "../api/client";
import type { DetectionRecord, LocationQuality, Survivor, SurvivorDetail } from "../api/types";
import { Icon } from "../components/common/Icon";
import { DETECTION_CODE_LABEL, chainVerdict, corroboration, viewableImage } from "../lib/evidence";
import { Chip, Empty, type Tone } from "../components/primitives";
import {
  BlockedReason,
  Button,
  ConfirmDialog,
  ErrorNotice,
  Field,
  KV,
  Loading,
  Modal,
  Section,
  Tabs,
  TabPanel,
  Updated,
  fmtTime,
} from "../components/ui";
import { DeliveryChip, SurvivorChip } from "../components/widgets";
import { DeliveryProgressItem } from "../components/DeliveryProgress";
import { useAction, useQuery } from "../lib/query";
import { TacticalMap, type MapFocus } from "../map/TacticalMap";
import { useConsole } from "../state/console";
import { useGcs } from "../state/store";
import { NoMissionContext } from "../components/NoMissionContext";
import { toneStyle } from "./Fleet";

type Filter = "review" | "active" | "delivered" | "dismissed" | "all";

const FILTERS: { id: Filter; label: string; match: (s: Survivor) => boolean }[] = [
  { id: "review", label: "Needs review", match: (s) => s.state === "DETECTED" || s.state === "VALIDATING" },
  { id: "active", label: "Awaiting / receiving aid", match: (s) => ["CONFIRMED", "PENDING_DELIVERY", "ASSIGNED", "DELIVERY_IN_PROGRESS"].includes(s.state) },
  { id: "delivered", label: "Delivered", match: (s) => s.state === "DELIVERED" },
  { id: "dismissed", label: "Dismissed", match: (s) => ["DUPLICATE", "REJECTED", "CANCELLED", "LOST"].includes(s.state) },
  { id: "all", label: "All", match: () => true },
];

const REVIEWABLE = new Set(["DETECTED", "VALIDATING"]);
const CLOSED = new Set(["DELIVERED", "DUPLICATE", "REJECTED", "CANCELLED"]);

/** The path a survivor record takes, with how many records sit at each stage now. */
const PIPELINE: { label: string; hint: string; states: string[]; tone: Tone }[] = [
  { label: "Detected", hint: "An onboard detector reports a person", states: ["DETECTED", "VALIDATING"], tone: "warn" },
  { label: "Confirmed", hint: "Confirmed from detection evidence, or by an administrator", states: ["CONFIRMED", "PENDING_DELIVERY"], tone: "vi" },
  { label: "Aid on the way", hint: "A delivery aircraft is dispatched", states: ["ASSIGNED", "DELIVERY_IN_PROGRESS"], tone: "info" },
  { label: "Delivered", hint: "Release accepted with the aircraft shown at the drop point, or confirmed on a manual delivery", states: ["DELIVERED"], tone: "ok" },
];

function SurvivorPipeline({ list }: { list: Survivor[] }) {
  return (
    <section className="spipe" aria-label="Survivor pipeline">
      <header>
        <Icon name="survivor" size={18} />
        <div>
          <h2>No survivor records yet</h2>
          <p>Detections arrive from the companion computers while a mission is in flight. Each record then moves through these stages.</p>
        </div>
      </header>
      <ol className="spipe__l">
        {PIPELINE.map((stage, i) => (
          <li key={stage.label} className="spipe__s" style={toneStyle(stage.tone)}>
            <span className="spipe__n">{i + 1}</span>
            <strong>{stage.label}</strong>
            <span className="spipe__c mono">{list.filter((s) => stage.states.includes(s.state)).length}</span>
            <small>{stage.hint}</small>
          </li>
        ))}
      </ol>
      <p className="muted small">Duplicates and rejected detections are dismissed and never counted as survivors.</p>
    </section>
  );
}

export function SurvivorsWorkspace() {
  const ui = useConsole();
  const q = ui.mission.survivors;
  const list = q.data ?? [];
  const [filter, setFilter] = useState<Filter>(() => (list.some(FILTERS[0]!.match) ? "review" : "all"));
  const [search, setSearch] = useState("");
  const shown = list
    .filter(FILTERS.find((f) => f.id === filter)!.match)
    .filter((s) => !search || s.survivor_code.toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => b.priority - a.priority || b.first_detected_at.localeCompare(a.first_detected_at));
  const selected = list.find((s) => s.id === ui.selectedSurvivorId) ?? null;

  if (!ui.focusMission) {
    return (
      <NoMissionContext icon="survivor" title="No mission: no survivor records">
        Survivor records are created only from detections that a scout's companion computer reports against a mission.
        Each starts DETECTED (unverified); it becomes CONFIRMED only after an operator reviews its evidence, or is marked
        DUPLICATE or REJECTED. With no mission there are no records to review.
      </NoMissionContext>
    );
  }

  return (
    <div className="surv">
      <Section className="surv__list" title="Survivors" icon="survivor" actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />} flush>
        <Tabs<Filter> value={filter} onChange={setFilter} idPrefix="survivor-filter" ariaLabel="Filter survivor records" tabs={FILTERS.map((f) => ({ id: f.id, label: f.label, count: list.filter(f.match).length }))} />
        <TabPanel<Filter> idPrefix="survivor-filter" value={filter} className="surv__filtered">
          <div className="pad">
            <input className="in" placeholder="Search by code (S001…)" value={search} onChange={(e) => setSearch(e.target.value)} />
          </div>
          <ErrorNotice error={q.error} compact />
          {shown.length === 0 ? (
            <p className="muted pad">
              {list.length === 0
                ? "No survivor records. Detections arrive from the companion computers while a mission is in flight."
                : "Nothing matches this filter."}
            </p>
          ) : (
            <ul className="srows">
              {shown.map((s) => (
                <li key={s.id}>
                  <button type="button" className={`srow2 ${selected?.id === s.id ? "srow2--on" : ""}`} aria-pressed={selected?.id === s.id} onClick={() => ui.selectSurvivor(s.id)}>
                  <div className="srow2__h">
                    <strong className="mono">{s.survivor_code}</strong>
                    <SurvivorChip state={s.state} />
                    {s.priority > 0 ? <Chip tone="warn">P{s.priority}</Chip> : null}
                    <LocationQualityChip quality={s.location_quality} />
                  </div>
                  <div className="srow2__n">
                    <span title="Classifier confidence — how sure the model is this is a person">
                      Confidence <strong>{Number.isFinite(s.best_confidence) ? `${Math.round((s.best_confidence as number) * 100)}%` : "--"}</strong>
                    </span>
                    <span title="Position accuracy — how well the location is known">
                      Located <strong>{s.location_accuracy_m !== null ? `±${s.location_accuracy_m.toFixed(0)} m` : "accuracy unknown"}</strong>
                    </span>
                  </div>
                  <div className="srow2__m">
                    {s.observation_count} detection{s.observation_count === 1 ? "" : "s"} · first {fmtTime(s.first_detected_at)}
                  </div>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </TabPanel>
      </Section>
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {selected ? `Reviewing ${selected.survivor_code}, state ${selected.state}.` : "No survivor selected for review."}
      </span>
      {selected ? (
        <SurvivorReview key={selected.id} survivor={selected} all={list} />
      ) : list.length === 0 ? (
        <SurvivorPipeline list={list} />
      ) : (
        <div className="ws-empty surv__empty">
          <Empty icon="eye" title="Select a survivor to review">
            Evidence, location, sightings and actions appear here.
          </Empty>
        </div>
      )}
    </div>
  );
}

interface EvidenceItem {
  key: string;
  label: string;
  tone: Tone;
  detail: string;
  missing: boolean;
}

function assessEvidence(d: SurvivorDetail): EvidenceItem[] {
  const images = d.detections.filter((x) => x.image_reference);
  // evidence:D1/<id> is an authenticated companion upload the GCS can show.
  const viewable = images.filter(viewableImage);
  const c = corroboration(d);
  return [
    {
      key: "image",
      label: "Detection image",
      tone: viewable.length ? "ok" : images.length ? "warn" : "bad",
      detail: viewable.length
        ? `${viewable.length} image(s) viewable below`
        : images.length
          ? "Referenced on the companion computer but not retrievable by the GCS"
          : "No image was reported with any detection",
      missing: viewable.length === 0,
    },
    {
      key: "accuracy",
      label: "Position accuracy",
      tone: d.location_accuracy_m === null ? "bad" : d.location_accuracy_m > 30 ? "warn" : "ok",
      detail: d.location_accuracy_m === null ? "Unknown — the location cannot be relied on" : `±${d.location_accuracy_m.toFixed(1)} m`,
      missing: d.location_accuracy_m === null,
    },
    {
      key: "corroboration",
      label: "Corroboration",
      // Independent sightings (another aircraft, or a revisit), not frames.
      tone: c.independent >= c.required ? "ok" : "warn",
      detail:
        `${c.independent} of ${c.required} independent sighting(s) · ` +
        `${c.accepted} accepted detection(s) ` +
        (c.aircraft === 0 && c.accepted > 0 ? "(aircraft not identified)" : `from ${c.aircraft} aircraft`),
      missing: c.independent < c.required,
    },
    {
      key: "confidence",
      label: "Classifier confidence",
      tone: d.best_confidence === null ? "bad" : d.best_confidence >= 0.85 ? "ok" : "warn",
      detail: d.best_confidence === null ? "Not reported" : `${Math.round(d.best_confidence * 100)}% (best sighting)`,
      missing: d.best_confidence === null,
    },
  ];
}

function SurvivorReview({ survivor, all }: { survivor: Survivor; all: Survivor[] }) {
  const ui = useConsole();
  const gcs = useGcs();
  const detail = useQuery((signal) => api.survivor(survivor.id, signal), [survivor.id, survivor.state, survivor.observation_count], { intervalMs: 10000 });
  const [dialog, setDialog] = useState<"confirm" | "reject" | "duplicate" | null>(null);
  const [notes, setNotes] = useState("");
  const [primary, setPrimary] = useState("");
  const action = useAction();
  const d = detail.data;
  const evidence = d ? assessEvidence(d) : [];
  const corr = d ? corroboration(d) : null;
  const missing = evidence.filter((e) => e.missing);
  // Stage E2: survivors are confirmed automatically from detection evidence;
  // these are administrator corrections only, and never count as evidence.
  const blocked = ui.isAdmin
    ? null
    : "Only an administrator can correct survivor records. Survivors are confirmed automatically from detection evidence.";
  const focus = useMemo<MapFocus | null>(() => (d ? { latitude: d.latitude, longitude: d.longitude, zoom: 17, key: 1 } : null), [d?.latitude, d?.longitude]); // eslint-disable-line react-hooks/exhaustive-deps
  const duplicatesHere = all.filter((s) => s.duplicate_of_id === survivor.id);
  const duplicateOf = survivor.duplicate_of_id ? all.find((s) => s.id === survivor.duplicate_of_id) : null;
  const candidates = all.filter((s) => s.id !== survivor.id && !["DUPLICATE", "REJECTED", "CANCELLED"].includes(s.state));

  const done = () => {
    setDialog(null);
    detail.refresh();
    ui.mission.refreshAll();
  };

  return (
    <div className="review">
      <header className="review__h">
        <div>
          <h1>
            {survivor.survivor_code} <SurvivorChip state={survivor.state} />
          </h1>
          <span className="muted small">
            first detected {fmtTime(survivor.first_detected_at, true)} · last seen {fmtTime(survivor.last_observed_at)}
            {survivor.confirmed_at ? ` · confirmed ${fmtTime(survivor.confirmed_at)}` : ""}
          </span>
        </div>
        <div className="btnrow">
          <Button
            variant="primary"
            icon="check"
            disabledReason={blocked ?? (!REVIEWABLE.has(survivor.state) ? `Already ${survivor.state}.` : !d ? "Loading evidence…" : null)}
            onClick={() => setDialog("confirm")}
          >
            Admin confirm
          </Button>
          <Button variant="danger" icon="close" disabledReason={blocked ?? (CLOSED.has(survivor.state) ? `Record is ${survivor.state}.` : null)} onClick={() => setDialog("reject")}>
            Reject
          </Button>
          <Button icon="layers" disabledReason={blocked ?? (CLOSED.has(survivor.state) ? `Record is ${survivor.state}.` : candidates.length === 0 ? "No other record to merge into." : null)} onClick={() => setDialog("duplicate")}>
            Mark duplicate
          </Button>
        </div>
      </header>
      <ErrorNotice error={detail.error ?? action.error} compact />
      {!d ? (
        <Loading label="Loading evidence" />
      ) : (
        <div className="review__grid">
          <Section title="Location and certainty" icon="gps">
            <div className="twonum">
              <div>
                <span>Position accuracy</span>
                <strong>{d.location_accuracy_m !== null ? `±${d.location_accuracy_m.toFixed(1)} m` : "unknown"}</strong>
                <small>how well the location is known — deliveries are flown against this</small>
              </div>
              <div>
                <span>Classifier confidence</span>
                <strong>{Number.isFinite(d.best_confidence) ? `${Math.round((d.best_confidence as number) * 100)}%` : "--"}</strong>
                <small>how sure the detector is this is a person</small>
              </div>
            </div>
            <KV
              rows={[
                ["Latitude", <span className="mono">{d.latitude.toFixed(6)}</span>],
                ["Longitude", <span className="mono">{d.longitude.toFixed(6)}</span>],
                ["Detections", d.observation_count],
                ["Independent sightings", corr ? `${corr.independent} of ${corr.required} needed` : "--"],
                ["Priority", d.priority],
              ]}
            />
            {d.rejection_reason ? <p className="small t-bad">Rejected: {d.rejection_reason}</p> : null}
            {d.notes ? <p className="small">Notes: {d.notes}</p> : null}
          </Section>

          <Section title="Evidence" icon="shield">
            <ul className="evid">
              {evidence.map((e) => (
                <li key={e.key}>
                  <Chip tone={e.tone}>{e.missing ? "MISSING" : e.tone === "warn" ? "WEAK" : "PRESENT"}</Chip>
                  <div>
                    <strong>{e.label}</strong>
                    <span>{e.detail}</span>
                  </div>
                </li>
              ))}
            </ul>
          </Section>

          <Section className="review__map" title="Position" icon="map" flush>
            <TacticalMap
              mapData={ui.mission.map.data ?? null}
              fleet={gcs.fleet}
              variant="preview"
              selectedSurvivorId={survivor.id}
              focus={focus}
              hideLayers={["trails", "waypoints"]}
            />
          </Section>

          <Section className="review__images" title="Detection imagery" icon="camera">
            <EvidenceImages detections={d.detections} />
          </Section>

          <Section className="review__wide" title={`Detections (${d.detections.length})`} icon="list" flush>
            <div className="tblwrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>Detected</th>
                    <th>Aircraft · camera</th>
                    <th>Confidence</th>
                    <th>Accuracy</th>
                    <th>Method</th>
                    <th>Track · companion label</th>
                    <th>Accepted</th>
                    <th>Duplicate match</th>
                    <th>Model</th>
                  </tr>
                </thead>
                <tbody>
                  {d.detections.map((x) => (
                    <tr key={x.id}>
                      <td className="mono small" title={`received ${fmtTime(x.received_at)}`}>
                        {fmtTime(x.detected_at)}
                        <br />
                        <span className="muted">{x.external_detection_id}</span>
                      </td>
                      <td>
                        {x.drone_id ?? <span className="muted">not identified</span>}
                        {typeof x.camera_metadata["camera_id"] === "string" ? <span className="muted"> · {String(x.camera_metadata["camera_id"])}</span> : null}
                      </td>
                      <td>{Math.round(x.confidence * 100)}%</td>
                      <td>{x.estimated_accuracy_m !== null ? `±${x.estimated_accuracy_m.toFixed(1)} m` : "--"}</td>
                      <td className="small">
                        {x.geolocation_method ?? "--"}
                        <div><LocationQualityChip quality={x.location_quality} /></div>
                      </td>
                      <td className="small">
                        <span className="mono">{x.tracking_id ?? "--"}</span>
                        {x.detection_status ? <div className="muted">{x.detection_status.replace("_", " ")}</div> : null}
                        {x.buffered ? <Chip tone="warn" title="Held in the companion's offline buffer; located with the pose recorded at capture">LATE</Chip> : null}
                      </td>
                      <td>{x.accepted ? <Chip tone="ok">YES</Chip> : <Chip tone="bad" title={x.rejection_reason ?? ""}>NO</Chip>}{x.rejection_reason ? <div className="small muted">{x.rejection_reason}</div> : null}</td>
                      <td className="small">{x.is_duplicate_of_existing ? `folded in at ${x.duplicate_distance_m?.toFixed(1) ?? "?"} m` : "new"}</td>
                      <td className="small">{x.model_name ? `${x.model_name} ${x.model_version ?? ""}` : "--"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Section>

          <EvidenceChain survivorId={survivor.id} refreshKey={`${survivor.state}:${survivor.observation_count}`} />

          <Section title="Related records" icon="layers">
            <KV
              rows={[
                ["Duplicate of", duplicateOf ? <button type="button" className="linkbtn" onClick={() => ui.selectSurvivor(duplicateOf.id)}>{duplicateOf.survivor_code}</button> : "—"],
                ["Merged into this", duplicatesHere.length ? duplicatesHere.map((s) => s.survivor_code).join(", ") : "—"],
              ]}
            />
          </Section>

          <Section title="Aid deliveries" icon="package">
            {d.delivery_tasks.length ? (
              <ul className="plainlist">
                {d.delivery_tasks.map((t) => (
                  <li key={t.id}>
                    <strong className="mono">{t.task_code}</strong> <DeliveryChip state={t.state} />
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted small">No delivery has been created.</p>
            )}
            <Button size="sm" icon="activity" onClick={() => ui.navigate("ops")}>
              Manage in Live Ops
            </Button>
          </Section>
        </div>
      )}

      {dialog === "confirm" && d ? (
        <ConfirmDialog
          title={`Record an administrator confirmation of ${survivor.survivor_code}?`}
          body={
            <>
              This is recorded under your name but is <strong>not detection evidence</strong>: no aid delivery is created
              from it. Automatic confirmation needs two independent sightings and a position known to ±30 m; until then
              the system re-looks automatically. Recorded position
              {d.location_accuracy_m !== null ? ` known to ±${d.location_accuracy_m.toFixed(0)} m.` : " accuracy unknown."}
              {missing.length ? <p className="t-warn">The following evidence is missing. Tick each to confirm anyway:</p> : <p>All evidence items are present.</p>}
              <Field label="Notes (optional)" hint="Recorded with the confirmation">
                <textarea className="in" rows={2} maxLength={2000} value={notes} onChange={(e) => setNotes(e.target.value)} />
              </Field>
            </>
          }
          acknowledgements={missing.map((m) => `I am confirming without: ${m.label.toLowerCase()} (${m.detail}).`)}
          confirmLabel="Record admin confirmation"
          busy={action.busy}
          error={action.error}
          onClose={() => setDialog(null)}
          onConfirm={async () => {
            const r = await action.run(() => api.confirmSurvivor(survivor.id, notes.trim() || null));
            if (r) done();
          }}
        />
      ) : null}
      {dialog === "reject" ? (
        <ConfirmDialog
          title={`Reject ${survivor.survivor_code}?`}
          body="The record is kept with its detections as evidence of a false positive; it will not receive aid."
          reasonLabel="Why is this not a survivor?"
          confirmLabel="Reject"
          variant="danger"
          busy={action.busy}
          error={action.error}
          onClose={() => setDialog(null)}
          onConfirm={async (reason) => {
            const r = await action.run(() => api.rejectSurvivor(survivor.id, reason));
            if (r) done();
          }}
        />
      ) : null}
      {dialog === "duplicate" ? (
        <Modal
          title={`Merge ${survivor.survivor_code} into another record`}
          onClose={() => setDialog(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setDialog(null)}>
                Cancel
              </Button>
              <Button
                variant="primary"
                busy={action.busy}
                disabledReason={primary ? null : "Choose the record that is the same person."}
                onClick={async () => {
                  const r = await action.run(() => api.markDuplicate(survivor.id, primary));
                  if (r) done();
                }}
              >
                Merge as duplicate
              </Button>
            </>
          }
        >
          <div className="stack">
            <p>The detections move to the primary record, so no evidence is lost.</p>
            <Field label="Same person as">
              <select className="in" value={primary} onChange={(e) => setPrimary(e.target.value)}>
                <option value="">Choose…</option>
                {candidates.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.survivor_code} · {s.state} · ±{s.location_accuracy_m?.toFixed(0) ?? "?"} m
                  </option>
                ))}
              </select>
            </Field>
            <ErrorNotice error={action.error} />
          </div>
        </Modal>
      ) : null}
      <BlockedReason>{blocked}</BlockedReason>
    </div>
  );
}

/**
 * Stage E5: the backend's read-only evidence chain -- why this record is in
 * its state, which detections count and why, automatic re-looks and the full
 * timeline. Nothing here acts on the record.
 */
function EvidenceChain({ survivorId, refreshKey }: { survivorId: string; refreshKey: string }) {
  const chain = useQuery((signal) => api.survivorEvidence(survivorId, signal), [survivorId, refreshKey], { intervalMs: 15000 });
  const c = chain.data;
  const verdict = c ? chainVerdict(c) : null;
  return (
    <Section className="review__wide" title="Evidence chain" icon="shield">
      <ErrorNotice error={chain.error} compact />
      {!c || !verdict ? (
        <Loading label="Loading evidence chain" />
      ) : (
        <div className="chain">
          <p>
            <Chip tone={verdict.tone}>{c.state}</Chip> <strong>{verdict.headline}</strong>
          </p>
          <ul className="plainlist small">
            {verdict.lines.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
          <p className="muted small">
            Policy {c.policy.confirmation_policy_version}: {c.policy.sightings_required} counted sightings (another aircraft, or the same one after{" "}
            {c.policy.independent_gap_s} s), tracks of at least {c.policy.min_track_frames} frames, located to ±{c.policy.max_accuracy_m} m.
            {c.policy.relook_max_attempts ? ` Up to ${c.policy.relook_max_attempts} automatic re-looks (${c.policy.relook_policy_version}).` : ""}
          </p>

          <div className="tblwrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>Detected</th>
                  <th>Aircraft</th>
                  <th>Track</th>
                  <th>Counts?</th>
                  <th>Why</th>
                </tr>
              </thead>
              <tbody>
                {c.detections.map((x) => (
                  <tr key={x.detection_id}>
                    <td className="mono small">
                      {fmtTime(x.detected_at)}
                      <br />
                      <span className="muted">{x.external_detection_id}</span>
                    </td>
                    <td>{x.drone_id ?? <span className="muted">not identified</span>}</td>
                    <td className="mono small">{x.track ?? "--"}</td>
                    <td>
                      <Chip tone={x.status === "COUNTED" ? "ok" : "neutral"}>{DETECTION_CODE_LABEL[x.code] ?? x.code}</Chip>
                    </td>
                    <td className="small">{x.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {c.relooks.length ? (
            <>
              <h4>Automatic re-looks</h4>
              <ul className="plainlist small">
                {c.relooks.flatMap((r) =>
                  r.attempts.map((a) => (
                    <li key={`${r.task_id}:${a.attempt}`}>
                      Attempt {a.attempt}: {a.outcome ? a.outcome.replace(/_/g, " ").toLowerCase() : r.state.toLowerCase()}
                      {a.attempt === r.attempts[r.attempts.length - 1]?.attempt && r.assigned_drone_id ? ` · ${r.assigned_drone_id}` : ""}
                      {a.ended_at ? <span className="muted"> · {fmtTime(a.ended_at)}</span> : null}
                    </li>
                  )),
                )}
              </ul>
            </>
          ) : null}

          {c.deliveries?.length ? (
            <>
              <h4>Kit deliveries</h4>
              {c.deliveries.map((x) => (
                <DeliveryProgressItem key={x.task_id} delivery={x} showSurvivor={false} />
              ))}
            </>
          ) : null}

          {c.refused_nearby.length ? (
            <>
              <h4>Refused detections nearby (never part of this record)</h4>
              <ul className="plainlist small">
                {c.refused_nearby.map((x) => (
                  <li key={x.detection_id}>
                    {fmtTime(x.detected_at)} · {x.drone_id ?? <span className="muted">not identified</span>} · {x.distance_m} m away — {x.rejection_reason ?? "no reason recorded"}
                  </li>
                ))}
              </ul>
            </>
          ) : null}

          <details>
            <summary className="small">Timeline ({c.timeline.length}{c.timeline_truncated ? "+, truncated" : ""})</summary>
            <ul className="plainlist small">
              {c.timeline.map((e, i) => (
                <li key={`${e.at}:${i}`}>
                  <span className="mono muted">{fmtTime(e.at)}</span> {e.subject && e.subject !== c.survivor_code ? <Chip tone="neutral">{e.subject}</Chip> : null}{" "}
                  {e.message}
                  {e.confirmation_source === "OPERATOR" ? <Chip tone="warn">ADMIN — NOT EVIDENCE</Chip> : null}
                </li>
              ))}
            </ul>
          </details>
        </div>
      )}
    </Section>
  );
}

function EvidenceImages({ detections }: { detections: DetectionRecord[] }) {
  const withRef = detections.filter((d) => d.image_reference);
  if (withRef.length === 0) {
    return (
      <div className="noimg">
        <Icon name="camera" size={20} />
        <span>No detection image was reported. Review using the location, sightings and live cameras.</span>
      </div>
    );
  }
  return (
    <div className="imgs">
      {withRef.map((d) => (
        <EvidenceImage key={d.id} detection={d} />
      ))}
    </div>
  );
}

function useEvidenceUrl(ref: string): string | null {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!ref.startsWith("evidence:")) return;
    const ctl = new AbortController();
    let made: string | null = null;
    evidenceObjectUrl(ref, ctl.signal)
      .then((u) => {
        made = u;
        setUrl(u);
      })
      .catch(() => setUrl(null));
    return () => {
      ctl.abort();
      if (made) URL.revokeObjectURL(made);
    };
  }, [ref]);
  return url;
}

function EvidenceImage({ detection }: { detection: DetectionRecord }) {
  const ref = detection.image_reference ?? "";
  const stored = useEvidenceUrl(ref);
  const src = /^https?:\/\//.test(ref) ? ref : stored;
  const viewable = src !== null || ref.startsWith("evidence:");
  const [state, setState] = useState<"loading" | "ok" | "error">("loading");
  const marker =
    detection.pixel_x !== null && detection.pixel_y !== null && detection.image_width && detection.image_height
      ? { left: `${(detection.pixel_x / detection.image_width) * 100}%`, top: `${(detection.pixel_y / detection.image_height) * 100}%` }
      : null;

  return (
    <figure className="evimg">
      {viewable ? (
        <div className="evimg__frame">
          {src ? <img src={src} alt={`Detection ${detection.external_detection_id}`} onLoad={() => setState("ok")} onError={() => setState("error")} /> : null}
          {state === "ok" && marker ? <span className="evimg__px" style={marker} title="Detection pixel reported by the companion computer" /> : null}
          {state !== "ok" ? <div className="evimg__ph">{state === "loading" ? "Loading image…" : "Evidence image not available on the GCS (not uploaded yet, or upload refused)."}</div> : null}
        </div>
      ) : (
        <div className="evimg__frame evimg__frame--none">
          <span>
            Held on the companion computer, not retrievable by the GCS:
            <code>{ref}</code>
          </span>
        </div>
      )}
      <figcaption>
        {detection.drone_id ?? "aircraft not identified"} · {fmtTime(detection.detected_at)} · {Math.round(detection.confidence * 100)}%
      </figcaption>
    </figure>
  );
}

const QUALITY_TONE: Record<LocationQuality, Tone> = {
  VALID: "ok",
  APPROXIMATE: "warn",
  UNCERTAIN: "bad",
  UNAVAILABLE: "bad",
};
const QUALITY_TITLE: Record<LocationQuality, string> = {
  VALID: "Located well enough to fly to",
  APPROXIMATE: "Usable for search; not precise enough for a delivery drop",
  UNCERTAIN: "Position error too large or not known -- operator review",
  UNAVAILABLE: "No ground position",
};

function LocationQualityChip({ quality }: { quality?: LocationQuality }) {
  if (!quality) return null;
  return (
    <Chip tone={QUALITY_TONE[quality]} title={QUALITY_TITLE[quality]}>
      {quality}
    </Chip>
  );
}

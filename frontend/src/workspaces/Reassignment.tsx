/**
 * Scout availability and automatic sector reassignment (Live Ops -> Scouts).
 *
 * Shows what the GCS knows, and how it knows it: each scout's availability
 * with the evidence behind it, the work a lost scout left unfinished (from its
 * last *confirmed* progress), the proposed replacement and every feasibility
 * check. Nothing is shown green unless the backend said PASS / AVAILABLE;
 * missing or stale values are shown as such.
 */
import { Fragment, useState } from "react";
import { api } from "../api/client";
import type { Availability, Mission, ReassignmentCheck, ReassignmentProposal, ScoutAvailability } from "../api/types";
import { Chip, Empty, type Tone } from "../components/primitives";
import { ExecutionButton, ExecutionUnavailableNotice } from "../components/ExecutionControls";
import { Button, ConfirmDialog, ErrorNotice, KV, Notice, fmtTime } from "../components/ui";
import { useAction, useQuery } from "../lib/query";

const AVAILABILITY_TONE: Record<Availability, Tone> = {
  AVAILABLE: "ok",
  DEGRADED: "warn",
  SUSPECTED_FAILURE: "warn",
  UNAVAILABLE: "bad",
  REASSIGNMENT_PENDING: "bad",
  REASSIGNED: "neutral",
  RECOVERED: "info",
};

const CHECK_TONE: Record<ReassignmentCheck["status"], Tone> = { PASS: "ok", WARN: "warn", FAIL: "bad", BLOCKED: "bad" };

const PROPOSAL_TONE: Record<string, Tone> = {
  PROPOSED: "warn",
  BLOCKED: "bad",
  EXECUTING: "info",
  AWAITING_HANDOVER: "info",
  HANDOVER_CONFIRMED: "ok",
  FAILED: "bad",
  REJECTED: "neutral",
  INTERRUPTED: "bad",
  SUPERSEDED: "neutral",
  APPROVED: "info",
};

function age(s: number | null | undefined): string {
  if (s === null || s === undefined) return "never";
  return s < 1 ? "<1 s ago" : `${s.toFixed(0)} s ago`;
}

export function ScoutsPanel({ mission }: { mission: Mission }) {
  const scouts = useQuery((signal) => api.scoutAvailability(signal), [], { intervalMs: 2000 });
  const proposals = useQuery((signal) => api.reassignments(mission.id, signal), [mission.id], { intervalMs: 2000 });
  const refresh = () => {
    scouts.refresh();
    proposals.refresh();
  };
  const open = (proposals.data ?? []).filter((p) => !["HANDOVER_CONFIRMED", "REJECTED", "SUPERSEDED"].includes(p.state));
  const history = (proposals.data ?? []).filter((p) => !open.includes(p));

  return (
    <div className="pad">
      <h4>Scout availability</h4>
      <ErrorNotice error={scouts.error} compact />
      {scouts.data && scouts.data.length === 0 ? <p className="muted small">No scouts configured.</p> : null}
      {(scouts.data ?? []).map((s) => (
        <ScoutCard key={s.drone_id} scout={s} onChange={refresh} />
      ))}

      <h4>Sector reassignment</h4>
      <ErrorNotice error={proposals.error} compact />
      {open.length === 0 ? <p className="muted small">No open reassignment. A scout confirmed unavailable with unfinished search work produces a proposal here.</p> : null}
      {open.map((p) => (
        <ProposalCard key={p.id} proposal={p} onChange={refresh} />
      ))}
      {history.length ? (
        <details>
          <summary className="small">Reassignment history ({history.length})</summary>
          {history.map((p) => (
            <ProposalCard key={p.id} proposal={p} onChange={refresh} />
          ))}
        </details>
      ) : null}
    </div>
  );
}

/** Seconds since the GCS last evaluated this scout, or null if never. */
function evaluatedAgo(scout: ScoutAvailability): number | null {
  return scout.evaluated_at ? (Date.now() - Date.parse(scout.evaluated_at)) / 1000 : null;
}

const STALE_AFTER_S = 5;

function ScoutCard({ scout, onChange }: { scout: ScoutAvailability; onChange: () => void }) {
  const e = scout.evidence;
  const ago = evaluatedAgo(scout);
  const stale = ago === null || ago > STALE_AFTER_S;
  const action = useAction();
  const [marking, setMarking] = useState(false);
  return (
    <div className="card pad" style={{ marginBottom: 8 }}>
      <div className="row" style={{ display: "flex", gap: 8, alignItems: "center" }}>
        <strong className="mono">{scout.drone_id}</strong>
        {stale ? (
          <Chip tone="unknown" title="The availability monitor has not evaluated this scout recently; the state below may be out of date.">
            NOT EVALUATED {ago === null ? "" : `(${ago.toFixed(0)} s)`}
          </Chip>
        ) : (
          <Chip tone={AVAILABILITY_TONE[scout.state]} title={scout.reason}>
            {scout.state.replace(/_/g, " ")}
          </Chip>
        )}
        <span className="muted small">since {fmtTime(scout.since)}</span>
      </div>
      <p className="small">{scout.reason}</p>
      {e ? (
        <KV
          rows={[
            ["Link", e.connected ? (e.degraded_link ? "degraded" : "up") : "down"],
            ["Last telemetry", age(e.contact_age_s)],
            ["Identity", e.identity_verified ? "verified" : "NOT verified"],
            ["In the air", e.in_air === null ? "NO DATA" : e.in_air ? "yes" : "no"],
            ["Mode", e.flight_mode ?? "NO DATA"],
            ["Battery", e.battery_pct === null ? "NO DATA" : `${e.battery_pct.toFixed(0)}%`],
            ["Unfinished search work", e.has_unfinished_work ? "yes" : "none"],
          ]}
        />
      ) : (
        <p className="muted small">No evidence evaluated yet.</p>
      )}
      <ErrorNotice error={action.error} compact />
      <div style={{ display: "flex", gap: 6 }}>
        {scout.state === "RECOVERED" ? (
          <Button size="sm" icon="check" busy={action.busy} onClick={() => void action.run(() => api.acceptScoutRecovery(scout.drone_id)).then(onChange)}>
            Return to service (no sector restored)
          </Button>
        ) : null}
        {["AVAILABLE", "DEGRADED", "SUSPECTED_FAILURE"].includes(scout.state) ? (
          <Button size="sm" variant="warn" onClick={() => setMarking(true)}>
            Mark unavailable
          </Button>
        ) : null}
      </div>
      {marking ? (
        <ConfirmDialog
          title={`Mark ${scout.drone_id} unavailable`}
          body="The GCS will treat this scout as out of service and propose handing its unfinished search work to another scout. Nothing is sent to the aircraft."
          confirmLabel="Mark unavailable"
          variant="warn"
          reasonLabel="Reason (recorded in the audit trail)"
          busy={action.busy}
          error={action.error}
          onConfirm={(reason) => void action.run(() => api.markScoutUnavailable(scout.drone_id, reason)).then(() => {
            setMarking(false);
            onChange();
          })}
          onClose={() => setMarking(false)}
        />
      ) : null}
    </div>
  );
}

function ProposalCard({ proposal: p, onChange }: { proposal: ReassignmentProposal; onChange: () => void }) {
  const action = useAction();
  const [confirm, setConfirm] = useState<"approve" | "reject" | null>(null);
  const takeover = p.sectors.reduce((n, s) => n + s.remaining.length, 0);
  return (
    <div className="card pad" style={{ marginBottom: 8 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <strong>
          {p.failed_drone_id} → {p.replacement_drone_id ?? "no replacement"}
        </strong>
        <Chip tone={PROPOSAL_TONE[p.state] ?? "neutral"}>{p.state.replace(/_/g, " ")}</Chip>
        <span className="muted small mono">{p.id}</span>
      </div>
      <p className="small">
        <strong>Why:</strong> {p.trigger}
      </p>
      {p.detail ? <Notice tone={p.state === "BLOCKED" || p.state === "FAILED" || p.state === "INTERRUPTED" ? "bad" : "info"}>{p.detail}</Notice> : null}

      {/* The Scouts panel is narrow: notes get their own full-width row so the
          uncertain-leg explanation is never cut off, and the table scrolls
          rather than spilling if the panel is narrower still. */}
      <div className="tbl-scroll">
        <table className="tbl tbl--compact small">
          <thead>
            <tr>
              <th>Sector</th>
              <th title="Waypoints confirmed reached, from telemetry">Done</th>
              <th title="The replacement resumes here (the uncertain last leg is searched again)">Resume</th>
              <th>Remaining</th>
            </tr>
          </thead>
          <tbody>
            {p.sectors.map((s) => (
              <Fragment key={s.sector_id}>
                <tr className={s.notes.length ? "tbl__lead" : undefined}>
                  <td className="mono">{s.sector_code}</td>
                  <td>
                    {s.confirmed_waypoints}/{s.total_waypoints}
                    {!s.progress_trusted ? <div className="muted">no telemetry progress</div> : null}
                  </td>
                  <td>wp {s.resume_index + 1}</td>
                  <td>
                    {s.remaining.length} wp
                    <div className="muted">{(s.remaining_length_m / 1000).toFixed(2)} km</div>
                  </td>
                </tr>
                {s.notes.length ? (
                  <tr>
                    <td colSpan={4} className="muted">
                      {s.notes.join("; ")}
                    </td>
                  </tr>
                ) : null}
              </Fragment>
            ))}
          </tbody>
        </table>
      </div>
      <KV
        rows={[
          ["Taken over", `${takeover} waypoints`],
          ["Added distance", p.added_distance_m === null ? "unknown" : `${(p.added_distance_m / 1000).toFixed(2)} km`],
          ["Added time", p.added_time_s === null ? "unknown" : `${Math.round(p.added_time_s / 60)} min`],
          ["Decision", p.decided_by ? `${p.decision} by ${p.decided_by} at ${fmtTime(p.decided_at)}` : "awaiting operator"],
        ]}
      />
      <h5>Safety and feasibility ({p.replacement_drone_id ?? "best candidate"})</h5>
      {p.checks.length === 0 ? (
        <Empty title="No candidate scout was assessed." />
      ) : (
        <ul className="checks checks--stack">
          {p.checks.map((c) => (
            <li key={c.code}>
              <Chip tone={CHECK_TONE[c.status]}>{c.status}</Chip>
              <span className="checks__n">{c.code}</span>
              <span className="checks__r">{c.reason}</span>
            </li>
          ))}
        </ul>
      )}
      <details>
        <summary className="small">Audit trail ({p.audit.length})</summary>
        <ul className="small mono">
          {p.audit.map((a, i) => (
            <li key={i}>
              {fmtTime(a.at)} {a.action}
              {typeof a.reason === "string" ? ` — ${a.reason}` : ""}
            </li>
          ))}
        </ul>
      </details>
      <ErrorNotice error={action.error} compact />
      <div style={{ display: "flex", gap: 6 }}>
        {p.state === "PROPOSED" ? (
          <>
            <ExecutionButton size="sm" variant="primary" icon="check">
              Approve
            </ExecutionButton>
            <Button size="sm" onClick={() => setConfirm("reject")}>
              Reject
            </Button>
          </>
        ) : null}
        {p.state === "BLOCKED" || p.state === "INTERRUPTED" ? (
          <>
            <Button size="sm" icon="refresh" busy={action.busy} onClick={() => void action.run(() => api.reevaluateReassignment(p.id)).then(onChange)}>
              Re-evaluate
            </Button>
            <Button size="sm" onClick={() => setConfirm("reject")}>
              Dismiss
            </Button>
          </>
        ) : null}
      </div>
      {p.state === "PROPOSED" ? <ExecutionUnavailableNotice /> : null}
      {confirm === "approve" ? (
        <ConfirmDialog
          title={`Hand ${p.failed_drone_id}'s unfinished search to ${p.replacement_drone_id}`}
          body={
            <>
              <p>
                Feasibility is re-checked first. Then {p.replacement_drone_id} receives a new plan (its own remaining waypoints followed by {takeover} taken over), read back and started. Ownership changes
                only when its telemetry shows it flying that plan.
              </p>
              <p className="small muted">A real aircraft on a telemetry-only link refuses the mission upload; the proposal then fails without changing anything.</p>
            </>
          }
          confirmLabel="Approve reassignment"
          acknowledgements={["I have reviewed the safety and feasibility checks."]}
          busy={action.busy}
          error={action.error}
          onConfirm={() => void action.run(() => api.approveReassignment(p.id)).then(() => {
            setConfirm(null);
            onChange();
          })}
          onClose={() => setConfirm(null)}
        />
      ) : null}
      {confirm === "reject" ? (
        <ConfirmDialog
          title="Reject reassignment"
          body="The unfinished work stays with the lost scout's sector until an operator decides otherwise."
          confirmLabel="Reject"
          reasonLabel="Reason"
          busy={action.busy}
          error={action.error}
          onConfirm={(reason) => void action.run(() => api.rejectReassignment(p.id, reason)).then(() => {
            setConfirm(null);
            onChange();
          })}
          onClose={() => setConfirm(null)}
        />
      ) : null}
    </div>
  );
}

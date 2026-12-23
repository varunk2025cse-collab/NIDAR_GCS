/**
 * Live operations: run the mission that is flying.
 *
 * Mission controls are offered only in the states the backend's transition
 * table allows, and every result is shown per aircraft as the backend
 * reported it -- an RTL-all where one aircraft did not comply says so.
 *
 * Deliveries advance on evidence. The orchestrator's own deliveries are shown
 * read-only (Stage F6): it flies, releases and decides them. For a manual
 * delivery record the GCS sends no payload command: "Open release window"
 * records that a release is being attempted by the payload mechanism or the
 * pilot, and nothing is DELIVERED until a confirmation is recorded.
 */

import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { CommandOutcome, DeliveryTask, Mission, RegistryEntry, Sector, Survivor, Waypoint, WorkflowResult } from "../api/types";
import { Icon } from "../components/common/Icon";
import { Chip, formatClock } from "../components/primitives";
import { ExecutionButton, ExecutionUnavailableNotice } from "../components/ExecutionControls";
import {
  BlockedReason,
  Button,
  CheckBadge,
  CommandState,
  ConfirmDialog,
  ErrorNotice,
  Field,
  KV,
  Modal,
  MissionStateChip,
  Notice,
  Tabs,
  TabPanel,
  Updated,
  fmtDuration,
  fmtTime,
  humanize,
  parseNumber,
} from "../components/ui";
import { AircraftRow, AlertItem, DeliveryChip, SurvivorChip, sortAlerts } from "../components/widgets";
import { AircraftInstruments } from "../components/Instruments";
import { commandUnavailable, type AircraftCommand } from "../lib/aircraft";
import { STACKED_QUERY, useMediaQuery, usePanelOpen } from "../lib/layout";
import { useAction, useQuery } from "../lib/query";
import { openFor } from "../lib/delivery";
import { DeliveryProgressItem } from "../components/DeliveryProgress";
import { TacticalMap } from "../map/TacticalMap";
import { ACTIVE_STATES, PLANNING_STATES, useConsole } from "../state/console";
import { useGcs } from "../state/store";
import { ScoutsPanel } from "./Reassignment";
import { NoMissionContext } from "../components/NoMissionContext";
import { DecisionLogPanel, MissionModeBar, useMissionSetup } from "../components/MissionSetup";

/** Shown on routine controls while the backend reports the mission in EXECUTION. */
const EXECUTION_MODE_REASON =
  "EXECUTION mode: the mission runs autonomously; only ABORT and RECALL are operator actions.";

type SideTab = "sectors" | "scouts" | "deliveries" | "alerts" | "decisions";

/** Floating panel widths and their margin from the map edge (px). */
const PANE_L = 344;
const PANE_R = 360;
/** On a wide screen the task panel gets room for its five tabs on one row. */
const PANE_R_WIDE = 412;
const WIDE_QUERY = "(min-width: 1560px)";
const EDGE = 12;

/** The stored search route of every routed sector, one list per sector.
 *  Refetched only when the set of sectors or their route lengths change. */
export function useSectorPaths(missionId: string | null, sectors: readonly Sector[]): Waypoint[][] {
  const routed = sectors.filter((s) => s.route_length_m != null);
  const key = routed.map((s) => `${s.id}:${s.route_length_m}`).join("|");
  const [paths, setPaths] = useState<Record<string, Waypoint[]>>({});
  useEffect(() => {
    if (!missionId || routed.length === 0) {
      setPaths({});
      return;
    }
    const controller = new AbortController();
    Promise.all(
      routed.map((s) =>
        api
          .waypoints(missionId, s.id, controller.signal)
          .then((w) => [s.id, w] as const)
          .catch(() => [s.id, [] as Waypoint[]] as const),
      ),
    ).then((entries) => {
      if (!controller.signal.aborted) setPaths(Object.fromEntries(entries));
    });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [missionId, key]);
  return routed.map((s) => paths[s.id] ?? []).filter((w) => w.length > 0);
}

export function LiveOpsWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const mission = ui.focusMission;
  const searchPaths = useSectorPaths(mission?.id ?? null, ui.mission.sectors.data ?? []);
  const [tab, setTab] = useState<SideTab>("sectors");
  const stacked = useMediaQuery(STACKED_QUERY);
  const paneR = useMediaQuery(WIDE_QUERY) ? PANE_R_WIDE : PANE_R;
  const [leftOpen, setLeftOpen] = usePanelOpen("ops.left");
  const [rightOpen, setRightOpen] = usePanelOpen("ops.right");

  if (!mission) {
    return (
      <NoMissionContext
        icon="activity"
        title="No mission is active"
        action={
          <Button variant="primary" icon="edit" onClick={() => ui.navigate("planning", { intent: "create" })} disabledReason={ui.canOperate ? null : ui.roleReason}>
            Go to Planning
          </Button>
        }
      >
        Live Ops shows mission activity reported by the backend: sector progress, aircraft assignments and deliveries.
        Until a mission exists, the aircraft below are monitored on their own; a plan created in Planning will not start aircraft.
      </NoMissionContext>
    );
  }

  const live = ACTIVE_STATES.has(mission.state);
  const activeDeliveries = (ui.mission.deliveries.data ?? []).filter((d) => !["DELIVERED", "FAILED", "CANCELLED"].includes(d.state)).length;
  const selected = gcs.fleet.find((c) => c.drone_id === ui.selectedDrone) ?? null;
  const showLeft = stacked || leftOpen;
  const showRight = stacked || rightOpen;
  // The map runs under the panels; these insets keep its own controls and
  // "fit" framing in the part of the map that is actually visible.
  const insetL = !stacked && leftOpen ? PANE_L + 2 * EDGE : 0;
  const insetR = !stacked && rightOpen ? paneR + 2 * EDGE : 0;
  const critical = gcs.alerts.filter((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY").length;

  return (
    <div
      className={`ops cockpit ${stacked ? "cockpit--stacked" : ""}`}
      style={{ "--map-inset-l": `${insetL}px`, "--map-inset-r": `${insetR}px`, "--pane-l": `${PANE_L}px`, "--pane-r": `${paneR}px` } as React.CSSProperties}
    >
      <div className="cockpit__map ops__map">
        <TacticalMap
          mapData={ui.mission.map.data ?? null}
          fleet={gcs.fleet}
          variant="panel"
          selectedDrone={ui.selectedDrone}
          onSelectDrone={ui.selectDrone}
          selectedSurvivorId={ui.selectedSurvivorId}
          onSelectSurvivor={(id) => {
            ui.selectSurvivor(id);
            setTab("deliveries");
            setRightOpen(true);
          }}
          fitKey={mission.id}
          waypointPaths={searchPaths}
          insetLeft={insetL}
          insetRight={insetR}
          emptyState={
            <div className="mapempty">
              <Icon name="map" size={22} />
              <h2>No mission geometry or live positions</h2>
              <p className="muted">Sectors appear once planned; aircraft appear when they report a position.</p>
            </div>
          }
        />
      </div>

      <div className="cockpit__top">
        <MissionBar mission={mission} />
        {!live ? (
          <Notice tone={PLANNING_STATES.has(mission.state) ? "info" : "unk"} title={PLANNING_STATES.has(mission.state) ? "This mission has not been launched" : `Mission ${mission.state}`}>
            {PLANNING_STATES.has(mission.state)
              ? "Mission controls are inactive until launch. Launch from Planning after a passing preflight."
              : "The mission is closed. Its record is in Events & History."}
          </Notice>
        ) : null}
      </div>

      {showLeft ? (
        <aside className="cockpit__pane cockpit__pane--l" aria-label="Aircraft">
          <header className="pane__h">
            <Icon name="drone" size={14} />
            <h3>Aircraft</h3>
            <span className="pane__sub" title="Aircraft with a CONNECTED link / aircraft enabled this session">
              {gcs.dronesOnline}/{gcs.dronesTotal} linked
            </span>
            {!stacked ? (
              <button type="button" className="iconbtn pane__x" onClick={() => setLeftOpen(false)} aria-label="Hide aircraft panel" title="Hide panel">
                <Icon name="chevron" size={14} className="icon--flip" />
              </button>
            ) : null}
          </header>
          <div className="pane__b">
            <div className="ops__aclist">
              {gcs.fleet.map((card) => (
                <div key={card.drone_id} className="ops__acr">
                  <AircraftRow card={card} selected={ui.selectedDrone === card.drone_id} onSelect={ui.selectDrone} />
                </div>
              ))}
            </div>
            {selected ? <AircraftInstruments card={selected} /> : <p className="muted small">No aircraft configured.</p>}
            {ui.selectedDrone ? <RecoveryCommands droneId={ui.selectedDrone} missionId={mission.id} /> : null}
          </div>
        </aside>
      ) : (
        <button type="button" className="pane__tab pane__tab--l" onClick={() => setLeftOpen(true)} title="Show aircraft and instruments">
          <Icon name="drone" size={14} />
          <span>Aircraft</span>
        </button>
      )}

      {showRight ? (
        <aside className="cockpit__pane cockpit__pane--r" aria-label="Mission tasks">
          <header className="pane__h pane__h--tabs">
            <Tabs<SideTab>
              value={tab}
              onChange={setTab}
              idPrefix="live-ops-tasks"
              ariaLabel="Mission task sections"
              tabs={[
                { id: "sectors", label: "Sectors", count: ui.mission.sectors.data?.length ?? null },
                { id: "scouts", label: "Scouts", count: null },
                { id: "deliveries", label: "Deliveries", count: activeDeliveries },
                { id: "alerts", label: "Alerts", count: gcs.alerts.length },
                { id: "decisions", label: "Decisions", count: null },
              ]}
            />
            {!stacked ? (
              <button type="button" className="iconbtn pane__x" onClick={() => setRightOpen(false)} aria-label="Hide mission tasks panel" title="Hide panel">
                <Icon name="chevron" size={14} />
              </button>
            ) : null}
          </header>
          <TabPanel<SideTab> idPrefix="live-ops-tasks" value={tab} className="pane__b ops__sideb">
            {tab === "sectors" ? <SectorsPanel mission={mission} /> : null}
            {tab === "scouts" ? <ScoutsPanel mission={mission} /> : null}
            {tab === "deliveries" ? <DeliveriesPanel mission={mission} /> : null}
            {tab === "decisions" ? <DecisionLogPanel missionId={mission.id} /> : null}
            {tab === "alerts" ? (
              gcs.alerts.length === 0 ? (
                <p className="muted pad">No active alerts.</p>
              ) : (
                <ul className="alerts">
                  {sortAlerts(gcs.alerts).map((a) => (
                    <AlertItem key={`${a.code}-${a.drone_id}-${a.raised_at}`} alert={a} />
                  ))}
                </ul>
              )
            ) : null}
          </TabPanel>
        </aside>
      ) : (
        <button type="button" className={`pane__tab pane__tab--r ${critical > 0 ? "pane__tab--bad" : ""}`} onClick={() => setRightOpen(true)} title="Show sectors, deliveries and alerts">
          <Icon name="list" size={14} />
          <span>Tasks</span>
          {gcs.alerts.length ? <b>{gcs.alerts.length}</b> : null}
        </button>
      )}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* mission lifecycle                                                          */
/* -------------------------------------------------------------------------- */

function MissionBar({ mission }: { mission: Mission }) {
  const gcs = useGcs();
  const ui = useConsole();
  const action = useAction<WorkflowResult | Mission>();
  const [dialog, setDialog] = useState<"abort" | "rtl" | "complete" | null>(null);
  const [lastLabel, setLastLabel] = useState("");
  const state = mission.state;
  // The backend derives the mode; in EXECUTION only ABORT and RECALL are
  // shown as operator actions, so routine controls are not offered at all.
  const setupQ = useMissionSetup(mission.id);
  const executing = setupQ.data?.mode === "EXECUTION";
  const elapsed =
    gcs.mission?.id === mission.id && gcs.missionElapsedS !== null && gcs.missionClockAt !== null
      ? gcs.missionElapsedS + (performance.now() - gcs.missionClockAt) / 1000
      : null;
  const remaining =
    gcs.mission?.id === mission.id && gcs.missionRemainingS !== null && gcs.missionClockAt !== null
      ? gcs.missionRemainingS - (performance.now() - gcs.missionClockAt) / 1000
      : null;

  const role = ui.canOperate ? null : ui.roleReason;
  const why = (allowed: boolean, verb: string) => role ?? (allowed ? null : `${verb} is not possible while the mission is ${state}.`);

  const runWorkflow = async (label: string, fn: () => Promise<WorkflowResult | Mission>) => {
    setLastLabel(label);
    const r = await action.run(fn);
    if (r) {
      setDialog(null);
      ui.mission.refreshAll();
    }
  };

  const workflow = action.result && "results" in action.result ? action.result : null;

  return (
    <section className="mbar">
      <div className="mbar__id">
        <h1 title={mission.name}>{mission.name}</h1>
        <MissionStateChip state={state} />
      </div>
      <div className="mbar__clock">
        <span>
          T+ <strong className="mono">{formatClock(elapsed)}</strong>
        </span>
        <span className={remaining !== null && remaining < 300 ? "t-warn" : ""}>
          remaining <strong className="mono">{remaining !== null ? formatClock(remaining) : "--:--:--"}</strong>
        </span>
      </div>
      <div className="mbar__act">
        {!executing ? (
          <>
            <ExecutionButton icon="pause" busy={action.busy && lastLabel === "Pause"}>
              Pause
            </ExecutionButton>
            <ExecutionButton icon="play" busy={action.busy && lastLabel === "Resume"}>
              Resume
            </ExecutionButton>
          </>
        ) : null}
        <ExecutionButton icon="home" variant="warn">
          Recall · RTL all
        </ExecutionButton>
        <ExecutionButton icon="abort" variant="danger">
          Abort
        </ExecutionButton>
        <Button icon="flag" disabledReason={why(state === "RTL", "Completing")} title="Close out the mission once every aircraft is down" onClick={() => setDialog("complete")}>
          Complete
        </Button>
      </div>
      <div className="mbar__out">
        <MissionModeBar setup={setupQ} compact />
      </div>
      <div className="mbar__out">
        <ExecutionUnavailableNotice compact />
      </div>

      {action.error && !dialog ? (
        <div className="mbar__out">
          <ErrorNotice error={action.error} />
        </div>
      ) : null}
      {workflow ? (
        <div className="mbar__out">
          <Notice tone={workflow.all_succeeded ? "ok" : "warn"} title={`${lastLabel}: ${workflow.all_succeeded ? "every aircraft complied" : "not every aircraft complied"} · mission now ${workflow.mission_state}`}>
            <table className="tbl tbl--compact">
              <tbody>
                {workflow.results.map((r) => (
                  <tr key={r.drone_id}>
                    <td>{r.drone_id}</td>
                    <td>{r.requested}</td>
                    <td>
                      <CommandState state={r.state} />
                    </td>
                    <td>{r.verified ? "observed in telemetry" : r.acknowledged ? "acknowledged only" : "not acknowledged"}</td>
                    <td className="small">{r.detail ?? ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </Notice>
        </div>
      ) : null}

      {dialog === "abort" ? (
        <ConfirmDialog
          title="Abort mission"
          body="Airborne aircraft are sent home; aircraft on the ground are disarmed. The mission ends ABORTED only if every aircraft complies."
          reasonLabel="Reason for abort"
          confirmLabel="Abort mission"
          variant="danger"
          busy={action.busy}
          error={action.error}
          onClose={() => setDialog(null)}
          onConfirm={(reason) => void runWorkflow("Abort", () => api.abortMission(mission.id, reason))}
        />
      ) : null}
      {dialog === "rtl" ? (
        <ConfirmDialog
          title="Return all aircraft to launch?"
          body="Each autopilot flies its return using its own RTL behaviour. The GCS reports which aircraft entered the mode."
          confirmLabel="RTL all aircraft"
          variant="warn"
          busy={action.busy}
          error={action.error}
          onClose={() => setDialog(null)}
          onConfirm={() => void runWorkflow("RTL all", () => api.rtlAll(mission.id))}
        />
      ) : null}
      {dialog === "complete" ? (
        <ConfirmDialog
          title="Complete mission?"
          body="Closes the mission record. The backend refuses while any aircraft is still airborne."
          confirmLabel="Complete mission"
          busy={action.busy}
          error={action.error}
          onClose={() => setDialog(null)}
          onConfirm={() => void runWorkflow("Complete", () => api.completeMission(mission.id))}
        />
      ) : null}
    </section>
  );
}

/* -------------------------------------------------------------------------- */
/* per-aircraft recovery                                                      */
/* -------------------------------------------------------------------------- */

export function CommandOutcomeView({ outcome }: { outcome: CommandOutcome }) {
  return (
    <div className="outcome">
      <div className="rowx">
        <strong>{outcome.command_type}</strong> → {outcome.drone_id}
        <CommandState state={outcome.state} />
        {outcome.idempotent_replay ? <Chip tone="neutral">REPLAY</Chip> : null}
      </div>
      <p className="small">
        {outcome.success
          ? "Compliance observed in live telemetry."
          : outcome.acknowledged
            ? "The autopilot acknowledged the command. Compliance has NOT been observed; watch the aircraft's mode and position."
            : outcome.detail ?? outcome.result_code}
      </p>
    </div>
  );
}

function RecoveryCommands({ droneId, missionId }: { droneId: string; missionId: string }) {
  const ui = useConsole();
  const action = useAction<CommandOutcome>();
  const [confirm, setConfirm] = useState<"hold" | "rtl" | "land" | null>(null);
  const text = {
    hold: { title: `Hold ${droneId} in position?`, body: "Stops autonomous execution and parks the aircraft so a pilot can take over on the transmitter. This is the console's only manual-control path.", label: "Hold" },
    rtl: { title: `Return ${droneId} to launch?`, body: "The autopilot flies the return using its configured RTL behaviour.", label: "Return to launch" },
    land: { title: `Land ${droneId} where it is?`, body: "The aircraft descends and lands at its current position. Make sure the ground below is clear.", label: "Land now" },
  };
  const gcs = useGcs();
  const card = gcs.fleet.find((d) => d.drone_id === droneId);
  const ctx = { canOperate: ui.canOperate, roleReason: ui.roleReason, environment: gcs.health?.environment ?? null };
  // Same rules as the Fleet workspace: no link, an unverified identity or a
  // busy aircraft disables the button with its reason.
  const why = (c: AircraftCommand) => (card ? commandUnavailable(card, c, ctx) : `${droneId} is not in the fleet.`);
  return (
    <div className="recov">
      <h4>
        Recovery · {droneId}
      </h4>
      <div className="btnrow">
        <ExecutionButton size="sm" icon="pause">
          Hold
        </ExecutionButton>
        <ExecutionButton size="sm" icon="home" variant="warn">
          RTL
        </ExecutionButton>
        <ExecutionButton size="sm" icon="target" variant="warn">
          Land
        </ExecutionButton>
      </div>
      <BlockedReason>{why("hold")}</BlockedReason>
      <p className="muted small">Recovery commands are unavailable until backend execution authorization is implemented. There is no stick control over the network.</p>
      {action.result ? <CommandOutcomeView outcome={action.result} /> : null}
      {action.error && !confirm ? <ErrorNotice error={action.error} /> : null}
      {confirm ? (
        <ConfirmDialog
          title={text[confirm].title}
          body={text[confirm].body}
          confirmLabel={text[confirm].label}
          variant={confirm === "hold" ? "primary" : "warn"}
          busy={action.busy}
          error={action.error}
          onClose={() => setConfirm(null)}
          onConfirm={async () => {
            const r = await action.run(() => api.droneCommand(droneId, confirm, { mission_id: missionId }));
            if (r) setConfirm(null);
          }}
        />
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* sectors                                                                    */
/* -------------------------------------------------------------------------- */

function SectorsPanel({ mission }: { mission: Mission }) {
  const ui = useConsole();
  const registry = useQuery((signal) => api.registry(signal), []);
  const byUuid = useMemo(() => new Map<string, RegistryEntry>((registry.data ?? []).map((r) => [r.id, r])), [registry.data]);
  const sectors = ui.mission.sectors.data ?? [];
  const coverage = ui.mission.coverage.data;
  const sync = useAction();
  const live = ACTIVE_STATES.has(mission.state);
  const blocked = !ui.canOperate
    ? ui.roleReason
    : ui.mission.status.data?.mode === "EXECUTION"
      ? EXECUTION_MODE_REASON
      : !live
        ? "Mission is not in flight."
        : null;

  return (
    <div className="stack">
      <div className="rowx">
        <Updated at={ui.mission.sectors.updatedAt} error={ui.mission.sectors.error} />
        <span className="spacer" />
        <Button size="sm" icon="refresh" busy={sync.busy} disabledReason={blocked} onClick={() => void sync.run(() => api.syncProgress(mission.id)).then(() => ui.mission.refreshAll())}>
          Pull progress
        </Button>
      </div>
      {coverage && coverage.sector_count > 0 ? (
        <KV
          rows={[
            ["Measured coverage", coverage.sector_count - coverage.unmeasured_sectors > 0 ? `${Math.round(coverage.coverage_fraction * 100)}% of measured area` : "nothing measured yet"],
            ["Completed", `${coverage.completed} / ${coverage.sector_count}`],
            ["Unaccounted area", `${(coverage.unmeasured_area_m2 / 1e6).toFixed(3)} km² in ${coverage.unmeasured_sectors} sector(s)`],
          ]}
        />
      ) : null}
      <ErrorNotice error={sync.error} compact />
      {sectors.length === 0 ? (
        <p className="muted">No sectors. They are planned in Planning.</p>
      ) : (
        sectors.map((s) => <SectorRow key={s.id} mission={mission} sector={s} droneId={s.assigned_drone_uuid ? (byUuid.get(s.assigned_drone_uuid)?.drone_id ?? "?") : null} blocked={blocked} />)
      )}
    </div>
  );
}

function SectorRow({ mission, sector, droneId, blocked }: { mission: Mission; sector: Sector; droneId: string | null; blocked: string | null }) {
  const ui = useConsole();
  const start = useAction();
  const release = useAction();
  const [confirmRelease, setConfirmRelease] = useState(false);
  const measured = sector.progress_status === "MEASURED" && sector.progress !== null;
  const pct = measured ? Math.round((sector.progress as number) * ((sector.progress as number) <= 1 ? 100 : 1)) : null;

  return (
    <div className="sector">
      <div className="sector__h">
        <strong className="mono">{sector.sector_code}</strong>
        <Chip tone={sector.state === "COMPLETED" ? "ok" : sector.state === "IN_PROGRESS" ? "info" : sector.state === "BLOCKED" || sector.state === "ABORTED" ? "bad" : "neutral"}>{sector.state}</Chip>
        <span className="muted small">{droneId ?? "unassigned"}</span>
      </div>
      <div className="sector__bar" title={measured ? `${pct}% measured from autopilot mission progress` : sector.progress_status}>
        {measured ? <i style={{ width: `${pct}%` }} /> : null}
        <span>{measured ? `${pct}%` : sector.progress_status === "NOT_STARTED" ? "Not started" : "Progress unknown — no mission-progress telemetry"}</span>
      </div>
      {sector.blocked_reason ? <p className="small t-bad">{sector.blocked_reason}</p> : null}
      <div className="btnrow">
        {sector.state === "ASSIGNED" ? (
          <ExecutionButton size="sm" icon="play" busy={start.busy}>
            Upload & start
          </ExecutionButton>
        ) : null}
        {["ASSIGNED", "IN_PROGRESS", "BLOCKED"].includes(sector.state) ? (
          <Button size="sm" variant="ghost" disabledReason={blocked} onClick={() => setConfirmRelease(true)}>
            Release
          </Button>
        ) : null}
      </div>
      <ErrorNotice error={start.error} compact />
      {confirmRelease ? (
        <ConfirmDialog
          title={`Release sector ${sector.sector_code}?`}
          body="The sector returns to the unassigned pool so another aircraft can take it. Its recorded progress is kept."
          reasonLabel="Reason"
          confirmLabel="Release sector"
          busy={release.busy}
          error={release.error}
          onClose={() => setConfirmRelease(false)}
          onConfirm={async (reason) => {
            const r = await release.run(() => api.releaseSector(mission.id, sector.id, reason));
            if (r) {
              setConfirmRelease(false);
              ui.mission.refreshAll();
            }
          }}
        />
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* deliveries                                                                 */
/* -------------------------------------------------------------------------- */

function DeliveriesPanel({ mission }: { mission: Mission }) {
  const ui = useConsole();
  const calibration = useQuery((signal) => api.calibration(signal), [], { intervalMs: 30000 });
  const deliveries = ui.mission.deliveries.data ?? [];
  const survivors = ui.mission.survivors.data ?? [];
  const progress = useQuery((signal) => api.deliveryProgress(mission.id, signal), [mission.id], { intervalMs: 5000 });
  const orchestrated = progress.data?.deliveries ?? [];
  const kits = progress.data?.kits;
  const orchestratedCodes = new Set(orchestrated.flatMap((d) => d.attempts.map((a) => a.task_code)));
  const [selected, setSelected] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const uncalibrated = calibration.data ? !calibration.data.calibrated : false;
  const eligible = survivors.filter(
    (s) => ["CONFIRMED", "PENDING_DELIVERY"].includes(s.state) && !deliveries.some((d) => d.survivor_id === s.id && !["DELIVERED", "FAILED", "CANCELLED"].includes(d.state)) && !openFor(orchestrated, s.id),
  );
  const codeOf = (id: string) => survivors.find((s) => s.id === id)?.survivor_code ?? "?";

  return (
    <div className="stack">
      <ExecutionUnavailableNotice compact />
      {uncalibrated ? (
        <Notice tone="warn" title="Dispatch also blocked: energy model UNCALIBRATED" icon="package">
          The energy model is not verified. Dispatch remains unavailable independently of execution authorization.
        </Notice>
      ) : null}
      <ErrorNotice error={progress.error} compact />
      {kits ? (
        <p className="small">
          Kits:{" "}
          {kits.aircraft.length
            ? kits.aircraft.map((k) => `${k.drone_id} ${k.kit === "ABOARD" ? "aboard" : "used"}`).join(" · ")
            : "none recorded in the pre-Start checklist — no kit can be delivered in this run"}
          {kits.kit_mass_g ? <span className="muted"> ({kits.kit_mass_g} g each)</span> : null}
        </p>
      ) : null}
      {orchestrated.length ? (
        <>
          <h4>Automatic deliveries</h4>
          {progress.data && !progress.data.orchestrator_live ? (
            <Notice tone="warn" title="The orchestrator is not running">
              These deliveries are as last recorded; nothing advances them now.
            </Notice>
          ) : null}
          {orchestrated.map((d) => (
            <DeliveryProgressItem key={d.task_id} delivery={d} />
          ))}
          <h4>Delivery records</h4>
        </>
      ) : null}
      <div className="rowx">
        <Updated at={ui.mission.deliveries.updatedAt} error={ui.mission.deliveries.error} />
        <span className="spacer" />
        <Button
          size="sm"
          icon="plus"
          onClick={() => setCreating(true)}
          disabledReason={!ui.canOperate ? ui.roleReason : eligible.length === 0 ? "No confirmed survivor is waiting for aid." : null}
        >
          New delivery
        </Button>
      </div>
      {deliveries.length === 0 ? (
        <p className="muted">No deliveries for this mission.</p>
      ) : (
        <ul className="dlist">
          {deliveries.map((d) => (
            <li key={d.id}>
              <button type="button" className={`dlist__i ${selected === d.id ? "dlist__i--on" : ""}`} onClick={() => setSelected(selected === d.id ? null : d.id)}>
                <strong className="mono">{d.task_code}</strong>
                <span>→ {codeOf(d.survivor_id)}</span>
                <DeliveryChip state={d.state} />
              </button>
              {selected === d.id ? <DeliveryDetailView task={d} orchestrated={orchestratedCodes.has(d.task_code)} /> : null}
            </li>
          ))}
        </ul>
      )}
      {creating ? <CreateDelivery mission={mission} eligible={eligible} onClose={() => setCreating(false)} /> : null}
    </div>
  );
}

function CreateDelivery({ eligible, onClose }: { mission: Mission; eligible: Survivor[]; onClose: () => void }) {
  const ui = useConsole();
  const [survivorId, setSurvivorId] = useState(eligible[0]?.id ?? "");
  const [payloadType, setPayloadType] = useState("");
  const [mass, setMass] = useState("");
  const action = useAction<Awaited<ReturnType<typeof api.createDelivery>>>();
  const massN = parseNumber(mass);
  const massError = massN !== null && (Number.isNaN(massN) || massN < 0 || massN > 100000 || !Number.isInteger(massN)) ? "Whole grams, 0–100000" : null;

  return (
    <Modal
      title="New delivery"
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={action.busy}
            disabledReason={!survivorId ? "Choose a survivor." : massError}
            onClick={async () => {
              const r = await action.run(() =>
                api.createDelivery({ survivor_id: survivorId, payload_type: payloadType.trim() || null, payload_mass_g: massN, dispatch_immediately: false }),
              );
              if (r) ui.mission.refreshAll();
            }}
          >
            Create task
          </Button>
        </>
      }
    >
      <div className="stack">
        <Field label="Survivor">
          <select className="in" value={survivorId} onChange={(e) => setSurvivorId(e.target.value)}>
            {eligible.map((s) => (
              <option key={s.id} value={s.id}>
                {s.survivor_code} · ±{s.location_accuracy_m?.toFixed(0) ?? "?"} m
              </option>
            ))}
          </select>
        </Field>
        <div className="form__row">
          <Field label="Payload type">
            <input className="in" maxLength={64} value={payloadType} onChange={(e) => setPayloadType(e.target.value)} placeholder="e.g. first-aid kit" />
          </Field>
          <Field label="Payload mass (g)" error={massError}>
            <input className="in" inputMode="numeric" value={mass} onChange={(e) => setMass(e.target.value)} />
          </Field>
        </div>
        <ExecutionUnavailableNotice />
        <label className="ack">
          <input type="checkbox" disabled checked={false} readOnly />
          <span>Immediate dispatch is unavailable. The task can still be created without dispatch.</span>
        </label>
        <ErrorNotice error={action.error} />
        {action.result ? (
          <Notice tone={action.result.dispatched ? "ok" : "info"} title={`${action.result.task_code}: ${action.result.dispatched ? `dispatched to ${action.result.drone_id}` : "created, not dispatched"}`}>
            {action.result.detail}
          </Notice>
        ) : null}
      </div>
    </Modal>
  );
}

function DeliveryDetailView({ task, orchestrated }: { task: DeliveryTask; orchestrated: boolean }) {
  const ui = useConsole();
  const detail = useQuery((signal) => api.delivery(task.id, signal), [task.id, task.state], { intervalMs: 5000 });
  const [safetyOn, setSafetyOn] = useState(false);
  const safety = useQuery(safetyOn ? (signal) => api.deliverySafety(task.id, signal) : null, [task.id, safetyOn]);
  const dispatch = useAction();
  const release = useAction<Record<string, unknown>>();
  const confirmA = useAction();
  const cancel = useAction();
  const [dialog, setDialog] = useState<"release" | "confirm" | "failed" | "cancel" | null>(null);
  const [timeoutS, setTimeoutS] = useState("120");
  const [observation, setObservation] = useState("");
  const blocked = !ui.canOperate
    ? ui.roleReason
    : ui.mission.status.data?.mode === "EXECUTION"
      ? EXECUTION_MODE_REASON
      : null;
  const state = detail.data?.state ?? task.state;
  // The orchestrator owns its deliveries; the backend refuses manual steps.
  const terminal = orchestrated || ["DELIVERED", "FAILED", "CANCELLED"].includes(state);
  const d = detail.data;
  const timeoutN = parseNumber(timeoutS);

  const refresh = () => {
    detail.refresh();
    ui.mission.refreshAll();
  };

  return (
    <div className="dd">
      <KV
        rows={[
          ["State", <DeliveryChip state={state} />],
          ["Aircraft", d?.drone_id ?? "not assigned"],
          ["Target", d?.target ? `${d.target.latitude.toFixed(6)}, ${d.target.longitude.toFixed(6)}` : "--"],
          ["Planned distance", task.planned_distance_m ? `${Math.round(task.planned_distance_m)} m` : "--"],
          ["Estimated duration", fmtDuration(task.estimated_duration_s)],
          ["Payload", `${task.payload_type ?? "unspecified"}${task.payload_mass_g ? ` · ${task.payload_mass_g} g` : ""}`],
          ["Confirmation", task.confirmation_source ? `${task.confirmation_source}: ${task.confirmation_detail ?? ""}` : "none recorded"],
        ]}
      />
      {task.failure_reason ? <Notice tone="bad" title="Failed">{task.failure_reason}</Notice> : null}

      {!terminal && ["PENDING", "ASSIGNED", "ROUTE_PLANNED"].includes(state) ? (
        <>
          <div className="btnrow">
            <Button size="sm" icon="shield" onClick={() => (safetyOn ? safety.refresh() : setSafetyOn(true))}>
              Check feasibility
            </Button>
            <ExecutionButton
              size="sm"
              variant="primary"
              icon="route"
              busy={dispatch.busy}
            >
              Dispatch
            </ExecutionButton>
          </div>
          <ErrorNotice error={dispatch.error} />
        </>
      ) : null}
      {safetyOn ? (
        safety.error ? (
          <ErrorNotice error={safety.error} />
        ) : safety.data ? (
          <div className="stack">
            <Chip tone={safety.data.safe ? "ok" : "bad"}>{safety.data.safe ? `SAFE for ${safety.data.drone_id}` : `UNSAFE for ${safety.data.drone_id}`}</Chip>
            <ul className="checks">
              {safety.data.checks.map((c, i) => (
                <li key={i}>
                  <CheckBadge status={c.status} />
                  <span className="checks__n">{humanize(String(c.check ?? c.name ?? ""))}</span>
                  <span className="checks__r">{c.reason ?? c.detail ?? ""}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null
      ) : null}

      {state === "EN_ROUTE" ? <p className="small muted">Arrival is declared only when the aircraft's real position is within the arrival radius.</p> : null}

      {state === "AT_TARGET" && !orchestrated ? (
        <>
          <Notice tone="info" title="Aircraft is at the target">
            The GCS has <strong>no payload actuator command</strong>. Release is performed by the payload mechanism or the
            pilot. Opening the release window records that a release is being attempted and waits for confirmation.
          </Notice>
          <div className="form__row form__row--end">
            <Field label="Wait for confirmation (s)" error={timeoutN === null || Number.isNaN(timeoutN) || timeoutN < 1 || timeoutN > 600 ? "1–600 s" : null}>
              <input className="in" inputMode="numeric" value={timeoutS} onChange={(e) => setTimeoutS(e.target.value)} />
            </Field>
            <Button size="sm" variant="primary" disabledReason={blocked} onClick={() => setDialog("release")}>
              Open release window
            </Button>
          </div>
        </>
      ) : null}

      {state === "DELIVERY_INITIATED" && !orchestrated ? (
        <>
          <Notice tone="warn" title="Awaiting confirmation of a physical release">
            Nothing is recorded as delivered until a release is confirmed — by the payload mechanism, an onboard sensor, or an
            operator who observed it (e.g. on the delivery camera).
          </Notice>
          <div className="btnrow">
            <Button size="sm" variant="primary" icon="check" disabledReason={blocked} onClick={() => setDialog("confirm")}>
              Confirm observed release
            </Button>
            <Button size="sm" variant="danger" disabledReason={blocked} onClick={() => setDialog("failed")}>
              Report failed release
            </Button>
            <Button size="sm" variant="ghost" icon="camera" onClick={() => ui.navigate("cameras")}>
              Open cameras
            </Button>
          </div>
        </>
      ) : null}
      {release.busy ? <p className="small muted">Release window open; waiting for a confirmation provider…</p> : null}
      {release.result ? <Notice tone="info" title="Release window result">{String(release.result["detail"] ?? JSON.stringify(release.result))}</Notice> : null}
      <ErrorNotice error={release.error ?? confirmA.error} />

      {!terminal ? (
        <div className="btnrow">
          <Button size="sm" variant="ghost" icon="close" disabledReason={blocked} onClick={() => setDialog("cancel")}>
            Cancel delivery
          </Button>
        </div>
      ) : null}

      {d?.events.length ? (
        <details className="dd__ev">
          <summary>Delivery record ({d.events.length})</summary>
          <ol className="feed">
            {d.events.map((e) => (
              <li key={e.id} className="feed__i">
                <time>{fmtTime(e.occurred_at)}</time>
                <div>
                  <div className="feed__t">
                    {e.from_state ?? "—"} → {e.to_state ?? "—"} {e.automatic ? <small className="muted">auto</small> : null}
                  </div>
                  {e.message ? <div className="feed__m">{e.message}</div> : null}
                </div>
              </li>
            ))}
          </ol>
        </details>
      ) : null}

      {dialog === "release" ? (
        <ConfirmDialog
          title="Open the release window?"
          body={
            <>
              This changes the task to DELIVERY_INITIATED and waits up to {timeoutN ?? "?"} s for a confirmation provider.
              <strong> No command is sent to the aircraft.</strong> Ensure the release is carried out by the payload mechanism or the
              pilot.
            </>
          }
          confirmLabel="Open release window"
          busy={false}
          onClose={() => setDialog(null)}
          onConfirm={() => {
            setDialog(null);
            void release.run(() => api.openReleaseWindow(task.id, timeoutN ?? 120)).then(refresh);
            window.setTimeout(refresh, 1200);
          }}
        />
      ) : null}
      {dialog === "confirm" || dialog === "failed" ? (
        <Modal
          title={dialog === "confirm" ? "Confirm the payload was released" : "Report a failed release"}
          onClose={() => setDialog(null)}
          footer={
            <>
              <Button variant="ghost" onClick={() => setDialog(null)}>
                Cancel
              </Button>
              <Button
                variant={dialog === "confirm" ? "primary" : "danger"}
                busy={confirmA.busy}
                disabledReason={observation.trim().length < 5 ? "Describe what you observed (at least 5 characters)." : null}
                onClick={async () => {
                  const r = await confirmA.run(() => api.confirmDelivery(task.id, dialog === "confirm", observation.trim()));
                  if (r) {
                    setDialog(null);
                    setObservation("");
                    refresh();
                  }
                }}
              >
                {dialog === "confirm" ? "Record release as observed" : "Record failed release"}
              </Button>
            </>
          }
        >
          <div className="stack">
            <p>
              This records an <strong>OPERATOR</strong> confirmation under your name in the audit log.{" "}
              {dialog === "confirm" ? "Only confirm a release you actually observed." : "The delivery will be marked FAILED."}
            </p>
            <Field label="What did you observe?" hint="e.g. 'Payload seen on ground beside survivor on D3 camera at 14:02'">
              <textarea className="in" rows={3} maxLength={255} value={observation} onChange={(e) => setObservation(e.target.value)} />
            </Field>
            <ErrorNotice error={confirmA.error} />
          </div>
        </Modal>
      ) : null}
      {dialog === "cancel" ? (
        <ConfirmDialog
          title={`Cancel ${task.task_code}?`}
          body="The survivor returns to the pending queue. If an aircraft is en route, recover it separately (RTL)."
          reasonLabel="Reason"
          confirmLabel="Cancel delivery"
          variant="danger"
          busy={cancel.busy}
          error={cancel.error}
          onClose={() => setDialog(null)}
          onConfirm={async (reason) => {
            const r = await cancel.run(() => api.cancelDelivery(task.id, reason));
            if (r) {
              setDialog(null);
              refresh();
            }
          }}
        />
      ) : null}
      <BlockedReason>{blocked}</BlockedReason>
    </div>
  );
}

export { SurvivorChip };

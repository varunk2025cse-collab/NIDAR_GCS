/**
 * Fleet command: every aircraft as a roster card, then one aircraft in depth.
 *
 * The selected aircraft opens with a plain-language diagnosis (what is wrong,
 * and what to check), a row of live status checks, then tabs for instruments,
 * link and identity, telemetry streams, health and failsafes, and commands.
 *
 * Every value comes from the backend. Missing data reads NO DATA, old data
 * reads STALE, and a command's acknowledgement is never shown as completion.
 */

import { useState } from "react";
import { api } from "../api/client";
import type { AutopilotConfig, CommandOutcome, ConfigStatus, DroneCard, DroneDetail, SafetyState, TimedField } from "../api/types";
import { Chart } from "../components/Chart";
import { Icon } from "../components/common/Icon";
import { AircraftInstruments } from "../components/Instruments";
import { ExecutionButton, ExecutionUnavailableNotice } from "../components/ExecutionControls";
import { Chip, Empty, NotImplemented, Value, batteryTone, connectionTone, formatAge, toneVar, type Tone } from "../components/primitives";
import {
  BlockedReason,
  Button,
  CommandState,
  ConfirmDialog,
  ErrorNotice,
  Field,
  KV,
  Loading,
  Notice,
  Section,
  Tabs,
  TabPanel,
  Updated,
  fmtTime,
  humanize,
  parseNumber,
} from "../components/ui";
import { AlertItem, IdentityChip, readiness } from "../components/widgets";
import { commandUnavailable, type AircraftCommand } from "../lib/aircraft";
import { useAction, useQuery } from "../lib/query";
import { portLabel, problemPhrase } from "../lib/link";
import { Heartbeat, VehicleBody } from "../components/Frame";
import { InstrumentCluster } from "../components/Gauges";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";
import { CommandOutcomeView } from "./LiveOps";

/** Inline custom property so CSS can colour an element by its state. */
export function toneStyle(tone: Tone): React.CSSProperties {
  return { "--tone": `var(--${toneVar(tone)})` } as React.CSSProperties;
}

const LINKED = new Set(["CONNECTED", "DEGRADED"]);

/* -------------------------------------------------------------------------- */
/* workspace                                                                  */
/* -------------------------------------------------------------------------- */

export function FleetWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const card = gcs.fleet.find((d) => d.drone_id === ui.selectedDrone) ?? gcs.fleet[0] ?? null;
  const fleetInfo = useQuery((signal) => api.fleet(signal), [], { intervalMs: 15000 });
  const notConfigured = fleetInfo.data?.not_configured ?? [];

  return (
    <div className="fleetx">
      <aside className="fleetx__roster" aria-label="Aircraft roster">
        <header className="roster__h">
          <Icon name="drone" size={15} />
          <h2>Fleet</h2>
          <span className="roster__n" title="Aircraft enabled this session / aircraft in the fleet configuration">{gcs.fleet.length} enabled{gcs.safety ? ` · ${gcs.safety.fleet.configured} configured` : ""}</span>
        </header>
        {gcs.fleet.length === 0 ? (
          gcs.backendError ? (
            <Empty icon="drone" title="Fleet unknown">The backend is unreachable, so the aircraft list cannot be read.</Empty>
          ) : !gcs.booted ? (
            <Loading label="Waiting for the backend" />
          ) : (
            <Empty icon="drone" title="No aircraft configured">Aircraft are declared in config/fleet.yaml.</Empty>
          )
        ) : (
          <>
            <FleetSummary fleet={gcs.fleet} alerts={gcs.alerts.length} />
            <div className="roster__list" role="listbox" aria-label="Aircraft">
              {gcs.fleet.map((c) => (
                <RosterCard key={c.drone_id} card={c} selected={card?.drone_id === c.drone_id} onSelect={ui.selectDrone} />
              ))}
              {notConfigured.map((n) => (
                <div key={n.drone_id} className="rc rc--off" title={n.reason} style={toneStyle("unknown")}>
                  <div className="rc__top">
                    <Icon name={n.role === "DELIVERY" ? "delivery" : "scout"} size={15} />
                    <strong>{n.drone_id}</strong>
                    <small>{n.role}</small>
                    <span className="rc__state">DISABLED</span>
                  </div>
                  <div className="rc__why">Not connected this session. {n.reason}</div>
                </div>
              ))}
            </div>
          </>
        )}
      </aside>
      <section className="fleetx__main">{card ? <AircraftDossier key={card.drone_id} card={card} /> : null}</section>
    </div>
  );
}

function FleetSummary({ fleet, alerts }: { fleet: DroneCard[]; alerts: number }) {
  const linked = fleet.filter((c) => LINKED.has(c.connection_state)).length;
  const verified = fleet.filter((c) => c.identity_verified).length;
  const reportingAir = fleet.filter((c) => c.in_air_status !== "NO_DATA" && c.in_air !== null);
  const airborne = reportingAir.filter((c) => c.in_air).length;
  const tiles: { label: string; value: string; tone: Tone; title: string }[] = [
    { label: "Linked", value: `${linked}/${fleet.length}`, tone: linked === fleet.length ? "ok" : linked === 0 ? "bad" : "warn", title: "Aircraft with a CONNECTED or DEGRADED MAVLink link" },
    { label: "Verified", value: `${verified}/${fleet.length}`, tone: verified === fleet.length ? "ok" : "warn", title: "Aircraft whose MAVLink system id has been verified on the wire" },
    {
      label: "Airborne",
      value: reportingAir.length === 0 ? "--" : String(airborne),
      tone: reportingAir.length === 0 ? "unknown" : "info",
      title: reportingAir.length === 0 ? "No aircraft is reporting whether it is in the air" : `${reportingAir.length} aircraft reporting in-air state`,
    },
    { label: "Alerts", value: String(alerts), tone: alerts > 0 ? "warn" : "ok", title: "Active alerts across the fleet" },
  ];
  return (
    <div className="roster__sum">
      {tiles.map((t) => (
        <div key={t.label} className="sumtile" style={toneStyle(t.tone)} title={t.title}>
          <b>{t.value}</b>
          <span>{t.label}</span>
        </div>
      ))}
    </div>
  );
}

/** Why an unlinked aircraft has no telemetry, in words. */
function linkPhrase(state: string, age: number | null): string {
  if (age === null) {
    return state === "DISCONNECTED" ? "Disconnected. No heartbeat ever received." : "Waiting for a first heartbeat. No telemetry yet.";
  }
  if (["DISCOVERING", "CONNECTING", "IDENTIFYING"].includes(state)) return `Reconnecting. Last heard ${formatAge(age)}.`;
  return `Link lost. Last heard ${formatAge(age)}.`;
}

export function RosterCard({ card, selected, onSelect }: { card: DroneCard; selected: boolean; onSelect: (id: string) => void }) {
  const age = useLiveAge(card.drone_id);
  const r = readiness(card);
  const linked = LINKED.has(card.connection_state);
  return (
    <button
      type="button"
      role="option"
      aria-selected={selected}
      className={`rc ${selected ? "rc--sel" : ""}`}
      style={toneStyle(r.tone)}
      onClick={() => onSelect(card.drone_id)}
      title={r.why}
    >
      <div className="rc__top">
        <span className="rc__tile"><Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={15} /></span>
        <strong>{card.drone_id}</strong>
        <small>{card.role}</small>
        <span className="deck-only rc__hb"><Heartbeat card={card} age={age} /></span>
        <span className="rc__state">{r.label}</span>
      </div>
      {linked ? <div className="deck-only"><VehicleBody card={card} /></div> : null}
      {linked ? (
        <div className="rc__meta classic-only">
          <span>
            <em>Battery</em>
            <Value value={card.battery_percent} status={card.battery_status} unit="%" />
          </span>
          <span>
            <em>GPS</em>
            <Value value={card.satellites} status={card.gps_status} unit="sat" />
          </span>
          <span>
            <em>Mode</em>
            <Value value={card.flight_mode} status={card.flight_mode_status} />
          </span>
        </div>
      ) : (
        <div className="rc__why">{problemPhrase(card) ?? linkPhrase(card.connection_state, age)}</div>
      )}
      <div className="rc__foot">
        <span>{age === null ? "never heard" : `last heard ${formatAge(age)}`}</span>
        {card.endpoint ? <span className="mono">{portLabel(card.endpoint)}</span> : null}
        {card.sector_code ? <span>sector {card.sector_code}</span> : null}
        {card.busy_with_command ? <span className="rc__busy">{card.busy_with_command}</span> : null}
      </div>
    </button>
  );
}

/* -------------------------------------------------------------------------- */
/* diagnosis                                                                  */
/* -------------------------------------------------------------------------- */

interface Diagnosis {
  tone: Tone;
  headline: string;
  detail: string;
  action: string | null;
}

/** What is wrong with this aircraft, in words, and what to check first. */
function diagnose(card: DroneCard, d: DroneDetail | null, age: number | null): Diagnosis {
  const endpoint = d?.endpoint ?? "its endpoint";
  if (card.identity_status === "REJECTED") {
    return {
      tone: "bad",
      headline: "A different aircraft is answering on this link",
      detail: card.identity_reason ?? "The MAVLink identity on the wire does not match the configured aircraft.",
      action: `Check SYSID_THISMAV on the airframe and the MAVLink Router endpoint for ${card.drone_id}. Commands stay blocked until it matches.`,
    };
  }
  if (!LINKED.has(card.connection_state) && card.link_problem && card.link_problem !== "IDENTITY_REJECTED") {
    const port = card.endpoint ? portLabel(card.endpoint).split(" ")[0] : "the configured port";
    const actions: Record<string, [string, string]> = {
      PORT_NOT_FOUND: [
        "Port not found",
        `Plug the flight controller in by USB and power it (propellers off). Open Device Manager > Ports (COM & LPT) and check it appears as ${port}. If it has a different number, set DRONE_${card.drone_id}_CONNECTION in .env and restart.`,
      ],
      PORT_BUSY: [
        "Port in use by another program",
        `Close QGroundControl, Mission Planner, MAVProxy or any serial terminal holding ${port}. Only one program can open a serial port. The ground station retries on its own.`,
      ],
      PORT_OPEN_FAILED: ["Port cannot be opened", `Unplug and replug the USB cable, then check Device Manager for errors on ${port}.`],
      NO_HEARTBEAT: [
        "Port open, but no MAVLink",
        `Nothing that looks like an aircraft is talking on ${port}. Check the flight controller has finished booting, the baud rate in DRONE_${card.drone_id}_CONNECTION (USB usually works at 57600 or 115200), and that this is the flight controller's port, not another USB device.`,
      ],
      MAVSDK_BLOCKED: [
        "Windows blocked the MAVLink service",
        "The aircraft answered, but Windows Smart App Control refused to run mavsdk_server.exe because it is not digitally signed. Nothing was connected or sent. See docs/REAL_DRONE_USB_SETUP.md, 'Windows blocked mavsdk_server'.",
      ],
      CONNECT_FAILED: [
        "Heard, but could not attach",
        "The identity probe heard the aircraft but MAVSDK could not connect. This is usually transient; the ground station retries. If it persists, check run\\backend.err.log.",
      ],
    };
    const [headline, action] = actions[card.link_problem] ?? ["Link down", "The ground station keeps retrying."];
    return { tone: "bad", headline, detail: card.last_error ?? d?.connection.last_error ?? "", action };
  }
  if (!LINKED.has(card.connection_state)) {
    if (age === null) {
      return {
        tone: "bad",
        headline: "Never heard from",
        detail: `No MAVLink heartbeat has arrived on ${endpoint} since the ground station started${d ? ` (${d.connection.reconnect_attempts} connection attempts)` : ""}.`,
        action: "Check that the aircraft is powered (propellers off on the bench), its radio or companion computer is up, and MAVLink Router forwards to this port.",
      };
    }
    return {
      tone: "bad",
      headline: "Link lost",
      detail: `Last contact ${formatAge(age)}.${d?.connection.last_error ? ` ${d.connection.last_error}.` : ""} The ground station keeps retrying.`,
      action: "The autopilot runs its own link-loss failsafe. Watch the aircraft and its transmitter; recovery commands work again once the link returns.",
    };
  }
  if (!card.identity_verified) {
    return {
      tone: "warn",
      headline: "Linked, identity not yet verified",
      detail: card.identity_reason ?? "The MAVLink system id on the wire has not been confirmed yet.",
      action: "Every command to this aircraft is refused until its identity is verified.",
    };
  }
  if (card.connection_state === "DEGRADED") {
    return {
      tone: "warn",
      headline: "Link degraded",
      detail: "Telemetry has gone quiet on some streams. Values on screen may be stale.",
      action: "Recovery commands (hold, RTL, land) are still permitted on a degraded link.",
    };
  }
  const missing = [
    card.battery_status === "NO_DATA" ? "battery" : null,
    card.gps_status === "NO_DATA" ? "GPS" : null,
    card.position_status === "NO_DATA" ? "position" : null,
  ].filter((x): x is string => Boolean(x));
  if (missing.length) {
    return {
      tone: "unknown",
      headline: "Linked, but telemetry is missing",
      detail: `No ${listOr(missing)} data has been received.`,
      action: "Check which sensors are fitted and configured on the airframe (e.g. a GPS module, or BATT_MONITOR for a battery monitor on ArduPilot). The GCS requests the streams itself.",
    };
  }
  return { tone: "ok", headline: "Reporting normally", detail: "Link up, identity verified, telemetry arriving.", action: null };
}

interface Gate {
  label: string;
  value: string;
  sub: string;
  tone: Tone;
}

/** Live status checks, each from the aircraft's own reported data. */
/** The backend refuses every command because the link carries telemetry only. */
function telemetryOnly(card: DroneCard): boolean {
  const reasons = Object.values(card.command_blocks ?? {});
  return reasons.length > 0 && reasons.every((r) => r.includes("telemetry-only"));
}

function gates(card: DroneCard, healthChecks: Record<string, unknown> | null, execution: SafetyState["execution"] | null): Gate[] {
  const fresh = (s: string) => (s === "FRESH" ? "fresh" : s === "STALE" ? "stale" : "no data");
  const failed = healthChecks ? Object.values(healthChecks).filter((v) => v === false).length : 0;
  const total = healthChecks ? Object.keys(healthChecks).length : 0;
  return [
    {
      label: "Link",
      value: card.connection_state,
      sub: LINKED.has(card.connection_state) ? "MAVLink up" : "no MAVLink",
      tone: card.connection_state === "CONNECTED" ? "ok" : card.connection_state === "DEGRADED" ? "warn" : "bad",
    },
    {
      label: "Identity",
      value: card.identity_status === "REJECTED" ? "REJECTED" : card.identity_verified ? "VERIFIED" : "UNVERIFIED",
      sub: card.identity_verified ? "system id matches" : "commands refused",
      tone: card.identity_status === "REJECTED" ? "bad" : card.identity_verified ? "ok" : "warn",
    },
    {
      // Execution availability comes from the backend gate (audit UX-05);
      // the link type is secondary context, never a substitute for it.
      label: "Execution",
      value: !execution ? "UNKNOWN" : execution.state,
      sub: `${card.command_scope === "SITL" ? "SITL simulator link" : telemetryOnly(card) ? "telemetry-only link" : "link commands gated"}${
        !execution ? " · gate state not received" : execution.state === "DISABLED" ? " · use the RC transmitter" : " · gate accepts protected commands"}`,
      tone: !execution ? "unknown" : execution.state === "DISABLED" ? "neutral" : "warn",
    },
    {
      label: "Battery",
      value: card.battery_status === "NO_DATA" || card.battery_percent === null ? "NO DATA" : `${Math.round(card.battery_percent)}%`,
      sub: card.battery_status === "NO_DATA" ? "not reported" : `${card.battery_voltage_v !== null ? `${card.battery_voltage_v.toFixed(1)} V · ` : ""}${fresh(card.battery_status)}`,
      tone: card.battery_status === "NO_DATA" ? "unknown" : card.battery_status === "STALE" ? "warn" : batteryTone(card.battery_percent),
    },
    {
      label: "GPS",
      value: card.gps_status === "NO_DATA" || !card.gps_fix ? "NO DATA" : card.gps_fix,
      sub: card.gps_status === "NO_DATA" ? "not reported" : `${card.satellites ?? "?"} satellites · ${fresh(card.gps_status)}`,
      tone: card.gps_status === "NO_DATA" ? "unknown" : card.gps_status === "STALE" ? "warn" : /3D|RTK|DGPS/i.test(card.gps_fix ?? "") ? "ok" : "warn",
    },
    {
      label: "Position",
      value: card.position_status === "NO_DATA" ? "NO DATA" : card.position_status,
      sub: card.position_status === "NO_DATA" ? "not reported" : card.altitude_relative_m !== null ? `${card.altitude_relative_m.toFixed(1)} m rel` : "altitude unknown",
      tone: card.position_status === "FRESH" ? "ok" : card.position_status === "STALE" ? "warn" : "unknown",
    },
    {
      label: "Autopilot health",
      value: !healthChecks || total === 0 ? "NO DATA" : failed === 0 ? "ALL OK" : `${failed} FAILING`,
      sub: !healthChecks || total === 0 ? "not reported" : `${total - failed} of ${total} checks pass`,
      tone: !healthChecks || total === 0 ? "unknown" : failed === 0 ? "ok" : "bad",
    },
  ];
}

/* -------------------------------------------------------------------------- */
/* detail                                                                     */
/* -------------------------------------------------------------------------- */

const CONFIG_TONE: Record<ConfigStatus, Tone> = {
  MISSING: "unknown",
  DISABLED: "bad",
  MISMATCH: "bad",
  NOT_VALIDATED: "warn",
  MATCHES: "ok",
  INFO: "neutral",
};

const CONFIG_LABEL: Record<ConfigStatus, string> = {
  MISSING: "NOT READ",
  DISABLED: "DISABLED",
  MISMATCH: "MISMATCH",
  NOT_VALIDATED: "NOT VALIDATED",
  MATCHES: "MATCHES",
  INFO: "INFO",
};

/** Read-only ArduPilot safety configuration. Nothing here is "healthy". */
function AutopilotConfigPanel({ card, config, onRefreshed }: { card: DroneCard; config: AutopilotConfig | null; onRefreshed: () => void }) {
  const ui = useConsole();
  const refresh = useAction<AutopilotConfig>();
  const linked = LINKED.has(card.connection_state);
  return (
    <Section
      title="ArduPilot safety configuration (read-only)"
      icon="shield"
      actions={
        <Button
          size="sm"
          icon="refresh"
          busy={refresh.busy}
          disabledReason={!ui.canOperate ? ui.roleReason : !linked ? "Aircraft not linked" : null}
          title="Read the parameters again (PARAM_REQUEST_READ only; changes nothing on the aircraft)"
          onClick={() => void refresh.run(() => api.refreshAutopilotConfig(card.drone_id)).then((r) => r && onRefreshed())}
        >
          Re-read
        </Button>
      }
    >
      <ErrorNotice error={refresh.error} compact />
      {!config ? (
        <p className="muted small">
          {linked ? "Not read yet (read automatically a few seconds after connecting)." : "Never read: the aircraft has not been linked in this session."}
        </p>
      ) : (
        <>
          <p className="small">
            Read {fmtTime(config.read_at)}.{" "}
            {config.blocking.length ? (
              <Chip tone="bad">BLOCKS LAUNCH: {config.blocking.length}</Chip>
            ) : (
              <Chip tone="warn">NOTHING BLOCKING · NOT VALIDATED</Chip>
            )}{" "}
            {(Object.entries(config.counts) as [ConfigStatus, number][]).map(([k, n]) => (
              <Chip key={k} tone={CONFIG_TONE[k]}>
                {n} {CONFIG_LABEL[k]}
              </Chip>
            ))}
          </p>
          <div className="tblwrap">
            <table className="tbl tbl--compact">
              <thead>
                <tr>
                  <th>Area</th>
                  <th>Parameter</th>
                  <th>Value</th>
                  <th>Status</th>
                  <th>What it means</th>
                </tr>
              </thead>
              <tbody>
                {config.items.map((r) => (
                  <tr key={r.param}>
                    <td className="small">{r.group}</td>
                    <td className="mono">{r.param}</td>
                    <td className="mono">{r.value === null ? <span className="muted">not returned</span> : r.value}</td>
                    <td>
                      <Chip tone={CONFIG_TONE[r.status]}>{CONFIG_LABEL[r.status]}</Chip>
                    </td>
                    <td className="small">{r.meaning}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="muted small">{config.note}</p>
        </>
      )}
    </Section>
  );
}

function freshTone(status: string): Tone {
  return status === "FRESH" ? "ok" : status === "STALE" ? "warn" : "unknown";
}

function field<T = Record<string, unknown>>(telemetry: Record<string, TimedField> | undefined, key: string): TimedField<T> | null {
  return (telemetry?.[key] as TimedField<T> | undefined) ?? null;
}

function num(obj: unknown, key: string): number | null {
  if (!obj || typeof obj !== "object") return null;
  const v = (obj as Record<string, unknown>)[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

type DossierTab = "overview" | "link" | "telemetry" | "health" | "commands";

function AircraftDossier({ card }: { card: DroneCard }) {
  const ui = useConsole();
  const gcs = useGcs();
  const age = useLiveAge(card.drone_id);
  const [tab, setTab] = useState<DossierTab>("overview");
  const detail = useQuery((signal) => api.drone(card.drone_id, signal), [card.drone_id], { intervalMs: 3000 });
  const health = useQuery((signal) => api.droneHealth(card.drone_id, signal), [card.drone_id], { intervalMs: 3000 });
  const commands = useQuery((signal) => api.droneCommands(card.drone_id, signal), [card.drone_id], { intervalMs: 5000 });
  const history = useQuery((signal) => api.telemetryHistory(card.drone_id, signal), [card.drone_id], { intervalMs: 15000 });

  const d = detail.data ?? null;
  const t = d?.telemetry;
  const battery = field(t, "battery");
  const gps = field(t, "gps");
  const position = field(t, "position");
  const velocity = field(t, "velocity");
  const attitude = field(t, "attitude");
  const healthField = health.data?.health ?? null;
  const healthChecks = healthField?.value && healthField.status !== "NO_DATA" ? (healthField.value as Record<string, unknown>) : null;
  const link = (health.data?.link ?? {}) as Record<string, unknown>;
  const alerts = gcs.alerts.filter((a) => a.drone_id === card.drone_id);
  const rejected = (link["rejected_samples"] ?? {}) as Record<string, number>;
  const rejectedTotal = Object.values(rejected).reduce((n, v) => n + v, 0);
  const lastRejection = (link["last_rejection"] ?? null) as Record<string, unknown> | null;
  const samples = history.data?.samples ?? [];
  const streams = t ? Object.entries(t) : [];
  const freshStreams = streams.filter(([, f]) => f.status === "FRESH").length;
  const diag = diagnose(card, d, age);
  const missionName = card.mission_id ? (ui.missions.data?.find((m) => m.id === card.mission_id)?.name ?? card.mission_id.slice(0, 8)) : null;

  return (
    <div className="dossier">
      <header className="hero" style={toneStyle(diag.tone)}>
        <div className="hero__id">
          <div className="hero__name">
            <Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={22} />
            <h1>{card.drone_id}</h1>
            <div>
              {d?.name && d.name !== card.drone_id ? <strong>{d.name}</strong> : null}
              <span>
                {card.role} · sys id {d?.system_id ?? "?"} · <code>{d?.endpoint ?? "--"}</code>
              </span>
            </div>
          </div>
          <div className="hero__chips">
            <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
            <IdentityChip card={card} />
            <span className="muted small">{age === null ? "never heard" : `last telemetry ${formatAge(age)}`}</span>
          </div>
        </div>
        <div className="hero__diag">
          <span className="hero__status">{diag.headline}</span>
          <p>{diag.detail}</p>
          {diag.action ? (
            <p className="hero__act">
              <Icon name="alert" size={13} />
              <span>{diag.action}</span>
            </p>
          ) : null}
        </div>
        <div className="hero__side">
          <Updated at={detail.updatedAt} error={detail.error} loading={detail.loading} />
          <Button size="sm" icon="activity" onClick={() => setTab("commands")}>
            Commands
          </Button>
        </div>
      </header>
      <ErrorNotice error={detail.error} compact />
      {card.identity_status === "NOT_PROBED" ? (
        <Notice tone="warn" title="Identity not probed">
          {card.identity_reason} This is a bench setting; the backend refuses it in the field.
        </Notice>
      ) : null}

      <div className="gates" role="list" aria-label="Status checks">
        {gates(card, healthChecks, gcs.safety?.execution ?? null).map((g) => (
          <div key={g.label} className="gate" role="listitem" style={toneStyle(g.tone)}>
            <span className="gate__l">{g.label}</span>
            <span className="gate__v">{g.value}</span>
            <span className="gate__s">{g.sub}</span>
          </div>
        ))}
      </div>

      <div className="dossier__tabs">
        <Tabs<DossierTab>
          value={tab}
          onChange={setTab}
          idPrefix="fleet-dossier"
          ariaLabel="Aircraft dossier sections"
          tabs={[
            { id: "overview", label: "Overview" },
            { id: "link", label: "Link & identity" },
            { id: "telemetry", label: "Telemetry", count: streams.length ? freshStreams : null },
            { id: "health", label: "Health & failsafe", count: alerts.length || null },
            { id: "commands", label: "Commands", count: commands.data?.length ?? null },
          ]}
        />
      </div>

      <TabPanel<DossierTab> idPrefix="fleet-dossier" value={tab} className="dossier__panel">
      {tab === "overview" ? (
        <div className="dpane dpane--overview">
          <div className="deck-only dpane__gauges">
            <InstrumentCluster
              v={{
                batteryPercent: card.battery_percent,
                batteryVoltage: card.battery_voltage_v,
                batteryStatus: card.battery_status,
                satellites: card.satellites,
                gpsFix: card.gps_fix,
                gpsStatus: card.gps_status,
                altitude: card.altitude_relative_m,
                positionStatus: card.position_status,
                groundSpeed: card.ground_speed_mps,
                verticalSpeed: card.vertical_speed_mps,
                speedStatus: card.speed_status,
                heading: card.heading_deg,
                headingStatus: card.heading_status,
                roll: num(attitude?.value, "roll_deg"),
                pitch: num(attitude?.value, "pitch_deg"),
                attitudeStatus: attitude?.status ?? "NO_DATA",
              }}
            />
          </div>
          <div className="classic-only">
            <AircraftInstruments card={card} />
          </div>
          <div className="dpane__cols">
            <Section title="Power" icon="battery">
              <KV
                rows={[
                  ["Charge", <Value value={card.battery_percent} status={card.battery_status} unit="%" />],
                  ["Voltage", <Value value={card.battery_voltage_v} status={card.battery_status} unit="V" digits={2} />],
                  ["Current", <Value value={num(battery?.value, "current_a")} status={battery?.status} unit="A" digits={1} />],
                  ["Remaining (reported)", <Value value={num(battery?.value, "remaining_percent")} status={battery?.status} unit="%" />],
                ]}
              />
              <p className="muted small">Current is blank if the autopilot does not measure it.</p>
            </Section>
            <Section title="Position" icon="gps">
              <KV
                rows={[
                  ["Latitude", <Value value={card.latitude} status={card.position_status} digits={6} />],
                  ["Longitude", <Value value={card.longitude} status={card.position_status} digits={6} />],
                  ["Altitude (relative)", <Value value={card.altitude_relative_m} status={card.position_status} unit="m" digits={1} />],
                  ["Altitude (AMSL)", <Value value={num(position?.value, "absolute_altitude_m")} status={position?.status} unit="m" digits={1} />],
                  ["Roll / pitch", <><Value value={num(attitude?.value, "roll_deg")} status={attitude?.status} unit="°" digits={1} /> / <Value value={num(attitude?.value, "pitch_deg")} status={attitude?.status} unit="°" digits={1} /></>],
                ]}
              />
            </Section>
            <Section title="Assignment" icon="flag">
              <KV
                rows={[
                  ["Mission", missionName ?? "none"],
                  ["Sector", card.sector_code ?? "none"],
                  ["Delivery task", card.delivery_task_id ? card.delivery_task_id.slice(0, 8) : "none"],
                  ["Geofence", <Chip tone={card.geofence_status === "INSIDE" ? "ok" : card.geofence_status === "BREACHED" ? "bad" : card.geofence_status === "NEAR_BOUNDARY" ? "warn" : "unknown"}>{card.geofence_status}</Chip>],
                  ["Executing", card.busy_with_command ? <Chip tone="info">{card.busy_with_command}</Chip> : "nothing"],
                ]}
              />
            </Section>
          </div>
        </div>
      ) : null}

      {tab === "link" ? (
        <div className="dpane dpane--two">
          <Section title="Link" icon="link">
            {d ? (
              <KV
                rows={[
                  ["State", <Chip tone={connectionTone(d.connection.state)}>{d.connection.state}</Chip>],
                  ["In this state since", fmtTime(d.connection.since, true)],
                  ["Connected since", fmtTime(d.connection.connected_since, true)],
                  ["Last contact", d.connection.last_contact_at ? `${fmtTime(d.connection.last_contact_at)} (${formatAge(age)})` : "never"],
                  ["Reconnect attempts", d.connection.reconnect_attempts],
                  ["Streams", typeof link["active_streams"] === "number" ? `${String(link["active_streams"])} / ${String(link["expected_streams"])} active` : "--"],
                  // While linked, the stored error is history (e.g. the port
                  // half-enumerated while the USB cable was plugged in), not a
                  // current fault: label it so it is not read as one.
                  LINKED.has(d.connection.state)
                    ? ["Previous error", d.connection.last_error ? <span className="muted">{d.connection.last_error} (before this connection)</span> : "none"]
                    : ["Last error", d.connection.last_error ?? "none"],
                  ["Cause", card.link_problem ? <Chip tone="bad">{card.link_problem.replace(/_/g, " ")}</Chip> : "none"],
                  ["Port", card.endpoint ? <code>{portLabel(card.endpoint)}</code> : "--"],
                  [
                    "Rejected telemetry",
                    rejectedTotal === 0 ? (
                      "none"
                    ) : (
                      <span title={lastRejection ? `last: ${String(lastRejection["stream"])} — ${String(lastRejection["reason"])}` : undefined}>
                        {Object.entries(rejected).map(([k, v]) => `${k} ${v}`).join(", ")}
                      </span>
                    ),
                  ],
                ]}
              />
            ) : (
              <Loading />
            )}
          </Section>
          <Section title="Identity" icon="shield">
            {d ? (
              <KV
                rows={[
                  ["Status", <IdentityChip card={card} />],
                  ["MAVLink system id", `${d.system_id} configured · ${card.observed_system_id ?? "not yet heard"} observed`],
                  ["Component id", d.component_id],
                  ["Endpoint", <code>{d.endpoint}</code>],
                  [
                    "Hardware UID",
                    d.identity?.hardware_uid ? (
                      <span title={`Pin it: DRONE_${card.drone_id}_HARDWARE_UID in .env. A system id alone does not identify the physical board.`}>
                        {d.identity.hardware_uid}
                      </span>
                    ) : (
                      <span className="muted">not reported</span>
                    ),
                  ],
                  ["Autopilot", d.identity?.autopilot ?? "--"],
                  ["Firmware", d.identity?.firmware_version ? `${d.identity.firmware_vendor ?? ""} ${d.identity.firmware_version}` : "--"],
                  ["Product", d.identity?.product_name ?? "--"],
                ]}
              />
            ) : (
              <Loading />
            )}
            {!card.identity_verified ? <p className="note">Until the system id on the wire is verified, every command to this aircraft is refused.</p> : null}
          </Section>
        </div>
      ) : null}

      {tab === "telemetry" ? (
        <div className="dpane">
          <Section title="Telemetry streams" icon="clock" actions={<span className="muted small">{streams.length ? `${freshStreams} of ${streams.length} fresh` : ""}</span>}>
            {t ? (
              <div className="streams">
                {streams.map(([stream, f]) => (
                  <div key={stream} className="stream" style={toneStyle(freshTone(f.status))} title={`${humanize(stream)}: ${f.status.replace(/_/g, " ")}`}>
                    <i />
                    <span className="stream__n" title={humanize(stream)}>{STREAM_LABEL[stream] ?? humanize(stream)}</span>
                    <span className="stream__s">{f.status.replace(/_/g, " ")}</span>
                    <span className="stream__a">{f.age_s !== null ? `${f.status === "NO_DATA" ? "last " : ""}${f.age_s.toFixed(1)}s ago` : "never"}</span>
                  </div>
                ))}
              </div>
            ) : (
              <Loading />
            )}
            <p className="muted small">
              Velocity stream {velocity ? velocity.status.replace(/_/g, " ").toLowerCase() : "unknown"} · GPS stream{" "}
              {gps ? gps.status.replace(/_/g, " ").toLowerCase() : "unknown"}. A stream is STALE when it stops arriving at its expected rate.
            </p>
          </Section>
          <Section title="Recorded altitude and speed" icon="activity" actions={<Updated at={history.updatedAt} error={history.error} />}>
            {samples.length > 1 ? (
              <Chart
                height={150}
                series={[
                  // Rows recorded while a stream had expired are gaps, not values
                  // (older rows may still carry the last value; their freshness says so).
                  { label: "altitude m", color: "var(--cy)", points: samples.map((s) => ({ t: Date.parse(s.sampled_at) / 1000, v: s.freshness?.["position"] === "NO_DATA" ? null : s.relative_altitude_m })) },
                  { label: "speed m/s", color: "var(--ok)", points: samples.map((s) => ({ t: Date.parse(s.sampled_at) / 1000, v: s.freshness?.["velocity"] === "NO_DATA" ? null : s.ground_speed_mps })) },
                ]}
              />
            ) : (
              <p className="muted small">No recorded samples. Telemetry is persisted once the aircraft is connected and reporting; link gaps are left as gaps.</p>
            )}
          </Section>
        </div>
      ) : null}

      {tab === "health" ? (
        <div className="dpane dpane--two">
          <div style={{ gridColumn: "1 / -1" }}>
            <AutopilotConfigPanel card={card} config={d?.autopilot_config ?? null} onRefreshed={detail.refresh} />
          </div>
          <Section title="ArduPilot pre-arm checks" icon="shield">
            {!LINKED.has(card.connection_state) ? (
              <p className="muted small">No link: pre-arm state unknown.</p>
            ) : card.prearm_failures && card.prearm_failures.length ? (
              <>
                <ul className="checks">
                  {card.prearm_failures.map((text) => (
                    <li key={text}>
                      <Chip tone="bad">PREARM</Chip>
                      <span className="checks__n">{text}</span>
                    </li>
                  ))}
                </ul>
                <p className="muted small">
                  Reported by ArduPilot in the last 90 s. ArduPilot refuses to arm while any of these is present.
                </p>
              </>
            ) : (
              <p className="muted small">
                No "PreArm:" message from ArduPilot in the last 90 s. That is not proof the aircraft is ready to arm; only
                ArduPilot decides that.
              </p>
            )}
          </Section>
          <Section title="Flight controller health" icon="cpu">
            {healthField && healthField.value ? (
              <ul className="checks">
                {Object.entries(healthField.value).map(([k, v]) => (
                  <li key={k}>
                    <Chip tone={v === true ? "ok" : v === false ? "bad" : "unknown"}>{v === true ? "OK" : v === false ? "FAIL" : "?"}</Chip>
                    <span className="checks__n">{humanize(k.replace(/^is_/, "").replace(/_ok$/, ""))}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted small">No autopilot health telemetry {healthField ? `(${healthField.status})` : ""}.</p>
            )}
            <ul className="checks">
              <li>
                <NotImplemented why="No airspeed telemetry stream is collected from the autopilot." />
                <span className="checks__n">Airspeed sensor</span>
              </li>
              <li>
                <NotImplemented why="No distance-sensor telemetry is collected from the autopilot." />
                <span className="checks__n">Rangefinder</span>
              </li>
            </ul>
          </Section>
          <Section title="Failsafe and flight state" icon="alert">
            <KV
              rows={[
                ["Flight mode", <Value value={card.flight_mode} status={card.flight_mode_status} />],
                ["Armed", <Value value={card.armed} status={card.armed_status} />],
                ["In air", <Value value={card.in_air} status={card.in_air_status} />],
                ["Landed state", <Value value={card.landed_state} status={card.landed_state_status} />],
                ["Geofence", <Chip tone={card.geofence_status === "INSIDE" ? "ok" : card.geofence_status === "BREACHED" ? "bad" : card.geofence_status === "NEAR_BOUNDARY" ? "warn" : "unknown"}>{card.geofence_status}</Chip>],
              ]}
            />
            <p className="muted small">The autopilot owns battery, link-loss and geofence failsafes. The GCS reports them; it does not override them.</p>
            {alerts.length ? (
              <ul className="alerts">
                {alerts.map((a) => (
                  <AlertItem key={`${a.code}-${a.raised_at}`} alert={a} />
                ))}
              </ul>
            ) : (
              <p className="muted small">No active alerts for {card.drone_id}.</p>
            )}
            {d?.status_texts.length ? (
              <details>
                <summary className="small">Autopilot status messages ({d.status_texts.length})</summary>
                <ul className="plainlist small">
                  {d.status_texts.slice(-15).map((s, i) => (
                    <li key={i}>
                      <span className="mono">{s.at ?? s.received_at ? fmtTime((s.at ?? s.received_at) as string) : ""}</span> {s.severity ? <Chip tone="neutral">{s.severity}</Chip> : null} {s.text}
                    </li>
                  ))}
                </ul>
              </details>
            ) : null}
          </Section>
        </div>
      ) : null}

      {tab === "commands" ? (
        <div className="dpane">
          <CommandsPanel card={card} />
          <Section title="Command history" icon="list" actions={<Updated at={commands.updatedAt} error={commands.error} />} flush>
            {commands.data && commands.data.length === 0 ? (
              <p className="muted pad">No commands have been sent to {card.drone_id}. Refused requests are recorded in the audit log.</p>
            ) : (
              <div className="tblwrap">
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>Requested</th>
                      <th>Command</th>
                      <th>State</th>
                      <th>Acknowledged</th>
                      <th>Completed</th>
                      <th>Verified</th>
                      <th>Failure</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(commands.data ?? []).map((c) => (
                      <tr key={c.id}>
                        <td className="mono small">{fmtTime(c.requested_at, true)}</td>
                        <td>{c.command_type}</td>
                        <td>
                          <CommandState state={c.state} />
                        </td>
                        <td className="mono small">{fmtTime(c.acknowledged_at)}</td>
                        <td className="mono small">{fmtTime(c.completed_at)}</td>
                        <td>{c.verified ? <Chip tone="ok">OBSERVED</Chip> : <span className="muted small">no</span>}</td>
                        <td className="small">{c.failure_reason ?? ""}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Section>
        </div>
      ) : null}
      </TabPanel>
    </div>
  );
}

type Cmd = "arm" | "disarm" | "takeoff" | "land" | "rtl" | "hold" | "goto";

const CMD_TEXT: Record<Cmd, { title: string; body: string; label: string; variant: "primary" | "warn" | "danger" }> = {
  arm: { title: "Arm", body: "Motors will be armed. The backend refuses unless battery, GPS, health and telemetry freshness all pass. Propellers will spin on takeoff.", label: "Arm", variant: "danger" },
  disarm: { title: "Disarm", body: "Refused by the backend while the aircraft reports being airborne.", label: "Disarm", variant: "warn" },
  takeoff: { title: "Take off", body: "The aircraft climbs to the given altitude above home. It must be armed.", label: "Take off", variant: "danger" },
  land: { title: "Land", body: "Descends and lands at the current position. Ensure the ground below is clear.", label: "Land", variant: "warn" },
  rtl: { title: "Return to launch", body: "The autopilot flies the return using its configured RTL behaviour.", label: "Return to launch", variant: "warn" },
  hold: { title: "Hold position", body: "Stops autonomous execution and parks the aircraft so a pilot can take over on the transmitter.", label: "Hold", variant: "primary" },
  goto: { title: "Fly to point", body: "The target is checked against the mission geofence before the command is sent.", label: "Fly to point", variant: "warn" },
};

function CommandsPanel({ card }: { card: DroneCard }) {
  const ui = useConsole();
  const action = useAction<CommandOutcome>();
  const [cmd, setCmd] = useState<Cmd | null>(null);
  const [alt, setAlt] = useState("20");
  const [gotoLat, setGotoLat] = useState("");
  const [gotoLon, setGotoLon] = useState("");
  const [gotoAmsl, setGotoAmsl] = useState("");
  const gcs = useGcs();
  const blocked = ui.canOperate ? null : ui.roleReason;
  const ctx = { canOperate: ui.canOperate, roleReason: ui.roleReason, environment: gcs.health?.environment ?? null };
  const why = (c: AircraftCommand) => commandUnavailable(card, c, ctx);
  const missionId = card.mission_id ?? ui.focusMissionId;

  const altN = parseNumber(alt);
  const altError = altN === null || Number.isNaN(altN) || altN <= 0 || altN > 500 ? "0–500 m" : null;
  const lat = parseNumber(gotoLat);
  const lon = parseNumber(gotoLon);
  const amsl = parseNumber(gotoAmsl);
  const send = async () => {
    if (!cmd) return;
    const r = await action.run(() => {
      if (cmd === "takeoff") return api.takeoff(card.drone_id, altN as number, missionId);
      if (cmd === "goto") return api.goto(card.drone_id, { latitude: lat as number, longitude: lon as number, absolute_altitude_m: amsl as number, mission_id: missionId });
      return api.droneCommand(card.drone_id, cmd, { mission_id: missionId });
    });
    if (r) setCmd(null);
  };

  return (
    <Section title={`Commands · ${card.drone_id}`} icon="activity">
      <ExecutionUnavailableNotice />
      <div className="cmds">
        <div className="cmds__g">
          <h4>Recovery</h4>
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
        </div>
        <div className="cmds__g">
          <h4>Ground and launch</h4>
          <div className="btnrow">
            <ExecutionButton size="sm">
              Arm
            </ExecutionButton>
            <ExecutionButton size="sm">
              Disarm
            </ExecutionButton>
          </div>
          <div className="form__row form__row--end">
            <Field label="Takeoff altitude (m)" error={altError}>
              <input className="in in--sm" inputMode="decimal" value={alt} onChange={(e) => setAlt(e.target.value)} />
            </Field>
            <ExecutionButton size="sm" variant="warn">
              Take off
            </ExecutionButton>
          </div>
        </div>
        <div className="cmds__g">
          <h4>Reposition</h4>
          <div className="form__row">
            <Field label="Latitude">
              <input className="in in--sm mono" value={gotoLat} onChange={(e) => setGotoLat(e.target.value)} />
            </Field>
            <Field label="Longitude">
              <input className="in in--sm mono" value={gotoLon} onChange={(e) => setGotoLon(e.target.value)} />
            </Field>
            <Field label="Altitude AMSL (m)">
              <input className="in in--sm" value={gotoAmsl} onChange={(e) => setGotoAmsl(e.target.value)} />
            </Field>
          </div>
            <ExecutionButton size="sm" variant="warn">
            Fly to point
            </ExecutionButton>
        </div>
      </div>
      <BlockedReason>{why("arm")}</BlockedReason>
      <BlockedReason>{blocked}</BlockedReason>
      <p className="muted small">
        Every command is checked against live telemetry first (link, verified identity, freshness; battery, GPS and health for
        flight commands) and recorded in the audit log, including refusals.
      </p>
      {action.busy ? (
        <Notice tone="info" title={`${cmd ? cmd.toUpperCase() : "Command"} in progress`}>
          Sent to {card.drone_id}. Waiting for the autopilot's acknowledgement, then for telemetry received after sending that shows
          the state change. Acknowledgement alone is not reported as completion.
        </Notice>
      ) : null}
      {!action.busy && card.busy_with_command ? (
        <Notice tone="info" title={`${card.busy_with_command} executing on ${card.drone_id}`}>
          Another operator's command is in progress; one command at a time per aircraft.
        </Notice>
      ) : null}
      {action.result ? <CommandOutcomeView outcome={action.result} /> : null}
      {action.error && !cmd ? <ErrorNotice error={action.error} /> : null}
      {cmd ? (
        <ConfirmDialog
          title={`${CMD_TEXT[cmd].title} · ${card.drone_id}`}
          body={
            <>
              {CMD_TEXT[cmd].body}
              {cmd === "takeoff" ? <p>Target altitude: {altN} m above home.</p> : null}
              {cmd === "goto" ? <p className="mono">{lat}, {lon} at {amsl} m AMSL</p> : null}
            </>
          }
          acknowledgements={cmd === "arm" || cmd === "takeoff" ? ["The area around the aircraft is clear of people.", "A safety pilot is ready on the transmitter."] : []}
          confirmLabel={CMD_TEXT[cmd].label}
          variant={CMD_TEXT[cmd].variant}
          busy={action.busy}
          error={action.error}
          onClose={() => setCmd(null)}
          onConfirm={() => void send()}
        />
      ) : null}
    </Section>
  );
}

/** "battery", "battery or position", "battery, position or GPS". */
function listOr(items: string[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} or ${items[items.length - 1]}`;
}

/** Short tile labels where the humanized name does not fit a stream tile. */
const STREAM_LABEL: Record<string, string> = { mission_progress: "Progress", landed_state: "Landed" };

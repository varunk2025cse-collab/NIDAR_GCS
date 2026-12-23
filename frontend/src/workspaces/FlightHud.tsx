/**
 * Flight data: the live picture of ONE selected aircraft, laid out like a
 * ground-control Flight Data screen (Mission Planner as the workflow
 * reference): primary flight display and annunciators on the left with the
 * message / status / pre-arm / vehicle tabs below, the map and the secondary
 * instruments on the right, the aircraft strip on top.
 *
 * Read-only. No command of any kind is offered here; the execution gate is
 * only displayed, as the backend reports it.
 *
 * Data, all existing backend contracts:
 *  - the WebSocket fleet cards (identity, link, age, SITL scope, pre-arm list),
 *  - the WebSocket backend alerts (filtered to the selected aircraft),
 *  - GET /drones/{id}/telemetry for the selected aircraft, polled (lib/hud.ts).
 */
import { useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { ActiveAlert, DroneCard, DroneDetail } from "../api/types";
import { PrimaryFlightDisplay } from "../components/HudInstruments";
import { HeadingRose } from "../components/Instruments";
import { formatAge } from "../components/primitives";
import { fmtTime } from "../components/ui";
import {
  AIRSPEED_LABEL, HUD_POLL_MS, alertsFor, annunciators, healthChecks, hudModel, hudWarnings, linkState, messageLog, show, sourceOf,
  type BatteryPack, type HudMessage, type HudModel, type Reading,
} from "../lib/hud";
import { useQuery } from "../lib/query";
import { TacticalMap } from "../map/TacticalMap";
import { useConsole } from "../state/console";
import { useGcs, useTick } from "../state/store";

function freshness(r: Reading<unknown>): "FRESH" | "STALE" | "NO_DATA" {
  return r.state === "LIVE" ? "FRESH" : r.state === "STALE" ? "STALE" : "NO_DATA";
}

function posValid(c: DroneCard): boolean {
  return c.latitude !== null && c.longitude !== null && c.position_status !== "NO_DATA";
}

/** Annunciator labels as words; the classic look shows them in capitals (hud.css). */
const TILE_LABEL: Record<string, string> = {
  LINK: "Link", TELEMETRY: "Telemetry", GPS: "GPS", "EKF POSITION": "EKF position", "PRE-ARM": "Pre-arm",
  COMPASS: "Compass", BATTERY: "Battery", GEOFENCE: "Geofence", ALERTS: "Alerts",
};

export function FlightHudWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const droneId = ui.selectedDrone;
  const card = gcs.fleet.find((c) => c.drone_id === droneId) ?? null;
  const telemetry = useQuery(droneId ? (signal) => api.droneTelemetry(droneId, signal) : null, [droneId], { intervalMs: HUD_POLL_MS });
  useTick(500); // ages and the feed check move on even when nothing arrives
  const wsOpen = gcs.link === "OPEN";

  return (
    <div className="hud">
      <AircraftStrip fleet={gcs.fleet} selected={droneId} wsOpen={wsOpen} onSelect={ui.selectDrone} />
      {card ? (
        <Hud
          key={card.drone_id}
          card={card}
          fleet={gcs.fleet}
          detail={telemetry.data && telemetry.data.drone_id === card.drone_id ? telemetry.data : null}
          model={hudModel(
            card,
            telemetry.data,
            telemetry.updatedAt && !telemetry.error ? Date.now() - telemetry.updatedAt.getTime() : telemetry.updatedAt ? Number.POSITIVE_INFINITY : null,
            wsOpen,
          )}
          feedFailed={Boolean(telemetry.error)}
          alerts={alertsFor(gcs.alerts, card.drone_id)}
          executionText={gcs.safety ? gcs.safety.execution.state : "UNKNOWN"}
          executionReason={gcs.safety?.execution.reason_code ?? null}
          onSelect={ui.selectDrone}
        />
      ) : (
        <div className="hud__none">
          <strong>{droneId ? `${droneId} is not in the fleet the backend reports.` : "No aircraft selected"}</strong>
          <span>Pick an aircraft above to see its flight data.</span>
        </div>
      )}
    </div>
  );
}

// -- aircraft strip ---------------------------------------------------------------

function AircraftStrip({ fleet, selected, wsOpen, onSelect }: { fleet: DroneCard[]; selected: string | null; wsOpen: boolean; onSelect: (id: string) => void }) {
  return (
    <nav className="hud__strip" aria-label="Aircraft">
      {fleet.map((c) => {
        const link = linkState(c, wsOpen);
        const src = sourceOf(c);
        const tone = link === "CONNECTED" || link === "SIMULATION" ? "ok" : link === "DISCONNECTED" ? "bad" : link === "STALE" ? "warn" : "unknown";
        return (
          <button key={c.drone_id} type="button" className="hud__ac" aria-pressed={c.drone_id === selected} onClick={() => onSelect(c.drone_id)}
            title={`${c.drone_id}: link ${link}, source ${src}`}>
            <span className="hud__acTop">
              <i className={`hud__dot hud__dot--${tone}`} aria-hidden="true" />
              <b>{c.drone_id}</b>
              <small className="hud__acRole">{c.role}</small>
              <small className={`hud__srcmini hud__srcmini--${src === "ARDUPILOT SITL" ? "sitl" : "unknown"}`}>{src === "ARDUPILOT SITL" ? "SITL" : "SOURCE ?"}</small>
            </span>
            <span className="hud__acBot">
              <span>{link}</span>
              <span>{c.flight_mode_status !== "NO_DATA" && c.flight_mode ? c.flight_mode : "MODE --"}</span>
              <span className={c.armed ? "hud__acArmed" : undefined}>{c.armed_status === "NO_DATA" || c.armed === null ? "ARM --" : c.armed ? "ARMED" : "DISARMED"}</span>
              <span>{c.battery_status === "NO_DATA" ? "BAT --" : c.battery_percent !== null ? `${c.battery_percent.toFixed(0)}%` : c.battery_voltage_v !== null ? `${c.battery_voltage_v.toFixed(1)} V` : "BAT --"}</span>
              <span className="hud__acAge">{c.last_contact_age_s === null ? "never heard" : formatAge(c.last_contact_age_s)}</span>
            </span>
          </button>
        );
      })}
      {fleet.length === 0 ? <span className="hud__muted">No aircraft reported by the backend{wsOpen ? "" : " (live feed not connected)"}.</span> : null}
    </nav>
  );
}

// -- the workspace for one aircraft --------------------------------------------------

type Tab = "messages" | "status" | "health" | "vehicle";

function Hud({ card, fleet, detail, model: m, feedFailed, alerts, executionText, executionReason, onSelect }: {
  card: DroneCard; fleet: DroneCard[]; detail: DroneDetail | null; model: HudModel; feedFailed: boolean;
  alerts: ActiveAlert[]; executionText: string; executionReason: string | null; onSelect: (id: string) => void;
}) {
  const [tab, setTab] = useState<Tab>("messages");
  const log = messageLog(detail, card.drone_id);
  const warnings = hudWarnings(card, m, log, alerts, feedFailed);
  const tiles = annunciators(card, m, alerts, feedFailed);
  const banner = m.link === "DISCONNECTED"
    ? { text: `NO LINK · ${m.last_contact_age_s === null ? "never heard" : `last heard ${formatAge(m.last_contact_age_s)}`}`, tone: "bad" as const }
    : feedFailed ? { text: "TELEMETRY REQUEST FAILING · VALUES FROZEN", tone: "warn" as const }
    : m.link === "STALE" || m.feed === "STALE" ? { text: "TELEMETRY STALE", tone: "warn" as const }
    : m.feed === "NO DATA" ? { text: "WAITING FOR TELEMETRY", tone: "warn" as const }
    : null;
  const mapFleet = fleet.filter(posValid);
  const selectedOnMap = posValid(card);
  const crit = warnings.filter((w) => w.level === "CRITICAL").length;

  return (
    <>
      <IdentityBar card={card} detail={detail} m={m} feedFailed={feedFailed} executionText={executionText} executionReason={executionReason} />

      <div className="hud__left">
        <PrimaryFlightDisplay m={m} headingReference={card.heading_reference ?? "UNKNOWN"} banner={banner} />
        <ul className="hud__ann" aria-label="System status">
          {tiles.map((a) => (
            <li key={a.key} className={`hud__tile hud__tile--${a.tone}`} title={a.title}>
              <small>{TILE_LABEL[a.label] ?? a.label}</small>
              <b>{a.value}</b>
            </li>
          ))}
        </ul>

        <section className="hud__tabs" aria-label="Flight data details">
          <div role="tablist" className="hud__tablist">
            <TabButton id="messages" tab={tab} set={setTab}>
              Messages{warnings.length ? <span className={`hud__count ${crit ? "hud__count--bad" : ""}`}>{warnings.length}</span> : null}
            </TabButton>
            <TabButton id="status" tab={tab} set={setTab}>Status</TabButton>
            <TabButton id="health" tab={tab} set={setTab}>
              Pre-arm &amp; health{m.prearm_failures.length ? <span className="hud__count">{m.prearm_failures.length}</span> : null}
            </TabButton>
            <TabButton id="vehicle" tab={tab} set={setTab}>Vehicle</TabButton>
          </div>
          <div className="hud__tabbody" role="tabpanel">
            {tab === "messages" ? <MessagesTab m={m} warnings={warnings} log={log} /> : null}
            {tab === "status" ? <StatusTab m={m} /> : null}
            {tab === "health" ? <HealthTab m={m} /> : null}
            {tab === "vehicle" ? <VehicleTab card={card} detail={detail} m={m} /> : null}
          </div>
        </section>
      </div>

      <div className="hud__right">
        <section className="hud__map" aria-label="Map">
          {mapFleet.length ? (
            <TacticalMap mapData={null} fleet={mapFleet} variant="panel" selectedDrone={card.drone_id} onSelectDrone={onSelect} fitKey={card.drone_id} />
          ) : null}
          <div className="hud__mapcard">
            <b>{m.drone_id}</b>
            {selectedOnMap && m.latitude.value !== null && m.longitude.value !== null ? (
              <span>{m.latitude.value.toFixed(6)}, {m.longitude.value.toFixed(6)}{m.latitude.state === "STALE" ? " · STALE" : ""}</span>
            ) : (
              <span className="hud__nd">POSITION {m.latitude.state === "UNAVAILABLE" ? "UNAVAILABLE" : "NO DATA"}: not drawn on the map</span>
            )}
          </div>
          {!mapFleet.length ? <p className="hud__mapempty">No aircraft has a valid position to draw.</p> : null}
        </section>

        <div className="hud__inst">
          <Panel title="Heading">
            <HeadingRose value={m.heading.value} status={freshness(m.heading)} reference={card.heading_reference} reason={card.heading_reference_reason} size={132} />
          </Panel>
          <BatteryPanel m={m} />
          <Panel title="GPS">
            <dl className="hud__kv">
              <KV k="Fix" r={m.gps_fix} text={m.gps_fix.value ?? undefined} />
              <KV k="Satellites" r={m.satellites} text={show(m.satellites, 0)} />
              <KV k="HDOP" r={m.hdop_m} text={show(m.hdop_m, 2)} title="GPS_RAW_INT eph / 100 (backend field horizontal_accuracy_m)" />
              <KV k="VDOP" r={m.vdop} text={show(m.vdop, 2)} title="GPS_RAW_INT epv / 100 (backend field vertical_accuracy_m)" />
            </dl>
          </Panel>
          <Panel title="Navigation">
            <dl className="hud__kv">
              <KV k="Alt MSL" r={m.altitude_msl} text={show(m.altitude_msl, 1, "m")} />
              <div className="hud__kvrow" title="Straight line between the reported position and the reported home, computed on this screen">
                <dt>To home</dt>
                <dd className={m.home_distance_m === null ? "hud__nd" : undefined}>{m.home_distance_m === null ? (m.home.value === null ? "HOME NO DATA" : "NO DATA") : <>{m.home_distance_m < 1000 ? `${m.home_distance_m.toFixed(0)} m` : `${(m.home_distance_m / 1000).toFixed(2)} km`}<small> calc</small></>}</dd>
              </div>
              <KV k="Waypoint" r={m.mission} text={m.mission.value ? `${m.mission.value.current} / ${m.mission.value.total}` : undefined} />
              <div className="hud__kvrow"><dt>Geofence</dt><dd className={m.geofence === "UNKNOWN" ? "hud__nd" : m.geofence === "INSIDE" ? undefined : "hud__bad"}>{m.geofence}</dd></div>
            </dl>
          </Panel>
        </div>
      </div>
    </>
  );
}

function TabButton({ id, tab, set, children }: { id: Tab; tab: Tab; set: (t: Tab) => void; children: ReactNode }) {
  return (
    <button type="button" role="tab" aria-selected={tab === id} className="hud__tab" onClick={() => set(id)}>{children}</button>
  );
}

function Panel({ title, children, extra }: { title: string; children: ReactNode; extra?: ReactNode }) {
  return (
    <section className="hud__panel" aria-label={title}>
      <h3>{title}{extra}</h3>
      {children}
    </section>
  );
}

// -- identity -------------------------------------------------------------------

function IdentityBar({ card, detail, m, feedFailed, executionText, executionReason }: { card: DroneCard; detail: DroneDetail | null; m: HudModel; feedFailed: boolean; executionText: string; executionReason: string | null }) {
  const configured = card.configured_system_id ?? detail?.system_id ?? null;
  const observed = card.observed_system_id ?? null;
  const mismatch = configured !== null && observed !== null && configured !== observed;
  const fw = detail?.identity?.firmware_version ?? card.firmware_version ?? null;
  const vt = detail?.identity?.vehicle_type ?? null;
  return (
    <header className="hud__id" aria-label="Aircraft identity and link">
      <div className="hud__idMain">
        <strong className="hud__idName">{m.drone_id}</strong>
        <span className="hud__idRole">{m.role}</span>
        <span className={`hud__src hud__src--${m.source === "ARDUPILOT SITL" ? "sitl" : "unknown"}`}
          title={m.source === "UNKNOWN" ? "The backend does not declare this aircraft real or synthetic" : "The backend verified a simulator (SIM_SPEEDUP)"}>
          {m.source === "UNKNOWN" ? "SOURCE UNKNOWN" : m.source}
        </span>
        <span className="hud__idSub">
          {vt ? vt.replace(/^MAV_TYPE_/, "") : "vehicle type --"} · {fw ? `fw ${fw}` : "firmware --"}
        </span>
      </div>
      <Field k="SysID" v={configured === null ? "--" : String(configured)} tone={mismatch ? "bad" : undefined}
        sub={observed === null ? "not heard" : mismatch ? `heard ${observed}` : "heard"} title="Configured system id; the id heard on the wire is shown below it" />
      <Field k="Link" v={m.link} tone={m.link === "CONNECTED" || m.link === "SIMULATION" ? "ok" : m.link === "DISCONNECTED" ? "bad" : "warn"} sub={card.link_problem ?? undefined} />
      <Field k="Last heard" v={m.last_contact_age_s === null ? "NEVER" : formatAge(m.last_contact_age_s)} tone={m.last_contact_age_s !== null && m.last_contact_age_s > 5 ? "warn" : undefined} />
      <Field k="Telemetry" v={feedFailed ? "REQUEST FAILED" : m.feed} tone={m.feed === "LIVE" && !feedFailed ? "ok" : "warn"} sub={m.feed === "NO DATA" && m.api_answering ? "nothing from the aircraft" : `polled ${HUD_POLL_MS / 1000} s`} />
      <Field k="Execution" v={executionText} sub={`${executionReason ? `${executionReason.toLowerCase().replace(/_/g, " ")} · ` : ""}display only`} title={executionReason ?? undefined} />
      <Field k="Endpoint" v={detail?.endpoint ?? card.endpoint ?? "--"} sub={card.command_scope === "SITL" ? "simulator link" : "telemetry link"} />
      <span className="hud__ro" title="This workspace sends nothing to the aircraft">Read-only</span>
    </header>
  );
}

function Field({ k, v, tone, sub, title }: { k: string; v: string; tone?: "ok" | "warn" | "bad"; sub?: string; title?: string }) {
  return (
    <span className={`hud__f ${tone ? `hud__f--${tone}` : ""}`} title={title}>
      <small>{k}</small>
      <b>{v}</b>
      {sub ? <em>{sub}</em> : null}
    </span>
  );
}

// -- tabs -----------------------------------------------------------------------

function MessagesTab({ m, warnings, log }: { m: HudModel; warnings: ReturnType<typeof hudWarnings>; log: HudMessage[] }) {
  const [filter, setFilter] = useState<"all" | "important">("all");
  const shown = filter === "all" ? log : log.filter((x) => x.priority <= 5);
  return (
    <div className="hud__msgs">
      <div className="hud__warnings">
        <h4>Active warnings <small>link, backend alerts, failsafes, pre-arm, health</small></h4>
        {warnings.length ? (
          <ul>
            {warnings.map((w, i) => (
              <li key={`${w.source}-${w.title}-${i}`} className={`hud__w hud__w--${w.level.toLowerCase()}`}>
                <b className="hud__wlvl">{w.level}</b>
                <span className="hud__wsrc">{w.source}</span>
                <span className="hud__wtitle">{w.title}{w.detail ? <small> {w.detail}</small> : null}</span>
                {w.at ? <time>{fmtTime(w.at)}</time> : null}
              </li>
            ))}
          </ul>
        ) : (
          <p className="hud__muted">No warning raised from the data received. {m.feed === "NO DATA" ? "No telemetry has arrived yet, so this says nothing." : ""}</p>
        )}
      </div>
      <div className="hud__log">
        <h4>
          Vehicle messages <small>STATUSTEXT from {m.drone_id}, newest first</small>
          <span className="hud__seg" role="group" aria-label="Message filter">
            <button type="button" aria-pressed={filter === "all"} onClick={() => setFilter("all")}>All</button>
            <button type="button" aria-pressed={filter === "important"} onClick={() => setFilter("important")}>Important</button>
          </span>
        </h4>
        {shown.length ? (
          <ol>
            {shown.map((x, i) => (
              <li key={`${x.at}-${i}`} className={`hud__msg hud__msg--${x.priority <= 1 ? "bad" : x.priority <= 5 ? "warn" : "info"}`}>
                <time>{x.at ? fmtTime(x.at) : "--:--:--"}</time>
                <b>{x.kind}</b>
                <small>{x.severity}</small>
                <span>{x.text}</span>
              </li>
            ))}
          </ol>
        ) : (
          <p className="hud__muted">No {filter === "important" ? "important " : ""}status text received from {m.drone_id}. This is not a pre-arm pass.</p>
        )}
      </div>
    </div>
  );
}

/** Every reading, with the MAVLink message it comes from and the backend's age. */
function StatusTab({ m }: { m: HudModel }) {
  const rows: [string, string, Reading<unknown>, string | undefined][] = [
    ["Roll", "ATTITUDE", m.roll, show(m.roll, 1, "°")],
    ["Pitch", "ATTITUDE", m.pitch, show(m.pitch, 1, "°")],
    ["Heading", "GLOBAL_POSITION_INT hdg", m.heading, show(m.heading, 0, "°")],
    ["Altitude rel. home", "GLOBAL_POSITION_INT", m.altitude_rel, show(m.altitude_rel, 1, "m")],
    ["Altitude MSL", "GLOBAL_POSITION_INT", m.altitude_msl, show(m.altitude_msl, 1, "m")],
    ["Latitude", "GLOBAL_POSITION_INT", m.latitude, show(m.latitude, 7)],
    ["Longitude", "GLOBAL_POSITION_INT", m.longitude, show(m.longitude, 7)],
    ["Ground speed", "GLOBAL_POSITION_INT vx, vy", m.ground_speed, show(m.ground_speed, 1, "m/s")],
    ["Climb rate", "GLOBAL_POSITION_INT vz", m.vertical_speed, show(m.vertical_speed, 1, "m/s")],
    ["Airspeed", "VFR_HUD + SYS_STATUS sensor bits", m.airspeed, m.airspeed.value !== null && m.airspeed_source ? `${show(m.airspeed, 1, "m/s")} ${AIRSPEED_LABEL[m.airspeed_source].short}` : undefined],
    ["Battery voltage", "SYS_STATUS", m.battery_voltage, show(m.battery_voltage, 2, "V")],
    ["Battery current", "SYS_STATUS", m.battery_current, show(m.battery_current, 1, "A")],
    ["Battery remaining", "SYS_STATUS", m.battery_percent, show(m.battery_percent, 0, "%")],
    ["Pack voltage", "BATTERY_STATUS", m.pack, m.pack.value?.pack_voltage_v != null ? `${m.pack.value.pack_voltage_v.toFixed(2)} V` : "not reported"],
    ["Cells", "BATTERY_STATUS", m.pack, cellText(m.pack.value)],
    ["Consumed", "BATTERY_STATUS", m.pack, consumedText(m.pack.value)],
    ["Time remaining", "BATTERY_STATUS", m.pack, m.pack.value?.time_remaining_s != null ? fmtDuration(m.pack.value.time_remaining_s) : "not reported"],
    ["Charge state", "BATTERY_STATUS", m.pack, m.pack.value?.charge_state ?? "not reported"],
    ["Battery temperature", "BATTERY_STATUS", m.battery_temp_c, show(m.battery_temp_c, 1, "°C")],
    ["GPS fix", "GPS_RAW_INT", m.gps_fix, m.gps_fix.value ?? undefined],
    ["Satellites", "GPS_RAW_INT", m.satellites, show(m.satellites, 0)],
    ["HDOP", "GPS_RAW_INT eph", m.hdop_m, show(m.hdop_m, 2)],
    ["VDOP", "GPS_RAW_INT epv", m.vdop, show(m.vdop, 2)],
    ["Flight mode", "HEARTBEAT", m.flight_mode, m.flight_mode.value ?? undefined],
    ["Armed", "HEARTBEAT", m.armed, m.armed.value === null ? undefined : m.armed.value ? "ARMED" : "DISARMED"],
    ["In air", "EXTENDED_SYS_STATE", m.in_air, m.in_air.value === null ? undefined : m.in_air.value ? "YES" : "NO"],
    ["Landed state", "EXTENDED_SYS_STATE", m.landed_state, m.landed_state.value ?? undefined],
    ["Mission item", "MISSION_CURRENT", m.mission, m.mission.value ? `${m.mission.value.current} / ${m.mission.value.total}` : undefined],
    ["Home", "HOME_POSITION", m.home, m.home.value ? `${m.home.value.latitude.toFixed(6)}, ${m.home.value.longitude.toFixed(6)}` : undefined],
    ["Health checks", "SYS_STATUS + EKF_STATUS_REPORT", m.health, m.health.value ? "reported" : undefined],
  ];
  return (
    <table className="hud__table">
      <thead><tr><th>Reading</th><th>Value</th><th>State</th><th>Age</th><th>From</th></tr></thead>
      <tbody>
        {rows.map(([k, src, r, text]) => (
          <tr key={k} className={`hud__tr--${r.state.replace(" ", "").toLowerCase()}`}>
            <td>{k}</td>
            <td className="hud__num">{r.state === "UNAVAILABLE" ? "UNAVAILABLE" : r.value === null ? "NO DATA" : text ?? String(r.value)}</td>
            <td><span className={`hud__st hud__st--${r.state.replace(" ", "").toLowerCase()}`}>{r.state}</span></td>
            <td className="hud__num">{r.age_s !== null && r.state !== "NO DATA" && r.state !== "UNAVAILABLE" ? `${r.age_s.toFixed(1)} s` : "--"}</td>
            <td className="hud__from">{src}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function HealthTab({ m }: { m: HudModel }) {
  const checks = healthChecks(m);
  return (
    <div className="hud__health">
      <div>
        <h4>Autopilot checks <small>{m.health.state === "LIVE" ? `reported ${m.health.age_s?.toFixed(1)} s ago` : m.health.state}</small></h4>
        <ul className="hud__checks">
          {checks.map((c) => (
            <li key={c.key} className={`hud__check hud__check--${c.ok === null ? "unknown" : c.ok ? "ok" : "bad"}`}>
              <b>{c.ok === null ? "UNKNOWN" : c.ok ? "OK" : "NOT OK"}</b>
              <span>{c.label}</span>
            </li>
          ))}
        </ul>
        <p className="hud__muted small">Unknown is not a pass. Stale readings are shown as reported, with their age.</p>
      </div>
      <div>
        <h4>Pre-arm messages <small>ArduPilot "PreArm:" texts of the last 90 s</small></h4>
        {m.prearm_failures.length ? (
          <ul className="hud__prearm">
            {m.prearm_failures.map((t) => <li key={t}><b>PRE-ARM</b> {t.replace(/^PreArm:\s*/i, "")}</li>)}
          </ul>
        ) : (
          <p className="hud__muted">None received. No pre-arm message is not a pre-arm pass: arming is checked by the autopilot.</p>
        )}
      </div>
    </div>
  );
}

function VehicleTab({ card, detail, m }: { card: DroneCard; detail: DroneDetail | null; m: HudModel }) {
  const id = detail?.identity ?? null;
  const conn = detail?.connection ?? null;
  const rows: [string, string | number | null | undefined][] = [
    ["Aircraft", m.drone_id],
    ["Role", m.role],
    ["Source", m.source],
    ["Configured system id", card.configured_system_id ?? detail?.system_id],
    ["Heard system id", card.observed_system_id],
    ["Component id", id?.component_id ?? detail?.component_id],
    ["Identity", `${card.identity_status}${card.identity_verified ? " · verified" : ""}${card.identity_reason ? ` · ${card.identity_reason}` : ""}`],
    ["Autopilot", id?.autopilot ?? card.autopilot],
    ["Vehicle type", id?.vehicle_type],
    ["Firmware", id?.firmware_version ?? card.firmware_version],
    ["Firmware vendor", id?.firmware_vendor],
    ["Product", id?.product_name],
    ["Hardware UID", id?.hardware_uid ?? card.hardware_uid],
    ["USB serial", card.usb_serial_number],
    ["Endpoint", detail?.endpoint ?? card.endpoint],
    ["Connection", conn ? `${conn.state} since ${fmtTime(conn.since, true)}` : card.connection_state],
    ["Connected since", conn?.connected_since ? fmtTime(conn.connected_since, true) : null],
    ["Reconnect attempts", conn?.reconnect_attempts ?? card.reconnect_attempts],
    ["Last link error", conn?.last_error ?? card.last_error],
    ["Command scope", card.command_scope ?? "none (telemetry only)"],
    ["Mission / sector", card.mission_id ? `${card.mission_id}${card.sector_code ? ` · ${card.sector_code}` : ""}` : null],
    ["Delivery task", card.delivery_task_id],
  ];
  return (
    <dl className="hud__vehicle">
      {rows.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd className={v === null || v === undefined || v === "" ? "hud__nd" : undefined}>{v === null || v === undefined || v === "" ? "not reported" : String(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

// -- secondary instruments ---------------------------------------------------------

function BatteryPanel({ m }: { m: HudModel }) {
  const pct = m.battery_percent.value;
  const stale = m.battery_voltage.state === "STALE" || m.battery_percent.state === "STALE";
  return (
    <Panel title="Battery" extra={stale ? <span className="hud__stale">STALE</span> : null}>
      <div className="hud__batt">
        <div className="hud__battbar" aria-label={pct === null ? "Remaining percent not reported" : `${pct.toFixed(0)} percent remaining`}>
          {pct === null ? <span className="hud__nd">% NOT REPORTED</span> : <i style={{ width: `${Math.max(0, Math.min(100, pct))}%` }} className={stale ? "hud__battfill--stale" : undefined} />}
          {pct === null ? null : <b>{pct.toFixed(0)}%</b>}
        </div>
        <dl className="hud__kv">
          <KV k="Voltage" r={m.battery_voltage} text={show(m.battery_voltage, 2, "V")} />
          <KV k="Current" r={m.battery_current} text={show(m.battery_current, 1, "A")} />
          <KV k="Cells" r={m.pack} text={cellText(m.pack.value)} title="BATTERY_STATUS. Without a cell monitor ArduPilot sends only the pack total, which is never shown as a cell." />
          <KV k="Consumed" r={m.pack} text={consumedText(m.pack.value)} />
          <KV k="Temperature" r={m.battery_temp_c} text={show(m.battery_temp_c, 1, "°C")} />
          {m.pack.value?.charge_state ? <KV k="Autopilot state" r={m.pack} text={m.pack.value.charge_state} /> : null}
        </dl>
        {m.pack_count !== null && m.pack_count > 1 ? <p className="hud__muted small">{m.pack_count} packs report BATTERY_STATUS; pack {m.pack.value?.battery_id ?? "?"} shown.</p> : null}
      </div>
    </Panel>
  );
}

function cellText(p: BatteryPack | null): string {
  if (!p) return "NO DATA";
  const c = p.cell_voltages_v;
  if (!c) return "not reported";
  return `${c.length}S · ${Math.min(...c).toFixed(2)}–${Math.max(...c).toFixed(2)} V`;
}

function consumedText(p: BatteryPack | null): string {
  if (!p) return "NO DATA";
  const parts = [p.consumed_mah !== null ? `${p.consumed_mah.toFixed(0)} mAh` : null, p.consumed_wh !== null ? `${p.consumed_wh.toFixed(1)} Wh` : null].filter(Boolean);
  return parts.length ? parts.join(" · ") : "not reported";
}

function fmtDuration(s: number): string {
  const m = Math.floor(s / 60);
  return `${m} min ${Math.round(s - m * 60).toString().padStart(2, "0")} s`;
}

function KV({ k, r, text, title }: { k: string; r: Reading<unknown>; text?: string; title?: string }) {
  const word = r.state === "UNAVAILABLE" ? "UNAVAILABLE" : r.value === null ? "NO DATA" : text ?? String(r.value);
  return (
    <div className={`hud__kvrow hud__kvrow--${r.state.replace(" ", "").toLowerCase()}`} title={title}>
      <dt>{k}</dt>
      <dd>{word}{r.state === "STALE" ? <span className="hud__stale">STALE</span> : null}</dd>
    </div>
  );
}

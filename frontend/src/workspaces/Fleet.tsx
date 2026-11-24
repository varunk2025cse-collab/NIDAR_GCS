/**
 * Fleet management: every aircraft at a glance, then one in depth.
 *
 * Identity, link, freshness per telemetry stream, power, position, GPS, PX4
 * health checks and failsafe indications -- each value with its own age --
 * then the command surface and the full command history. Commands report the
 * backend's lifecycle state; ACKNOWLEDGED is never shown as done.
 */

import { useState } from "react";
import { api } from "../api/client";
import type { CommandOutcome, DroneCard, TimedField } from "../api/types";
import { Chart } from "../components/Chart";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, Meter, NotImplemented, Value, connectionTone, formatAge, type Tone } from "../components/primitives";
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
  Updated,
  fmtTime,
  humanize,
  parseNumber,
} from "../components/ui";
import { AlertItem, IdentityChip, readiness } from "../components/widgets";
import { commandUnavailable, type AircraftCommand } from "../lib/aircraft";
import { useAction, useQuery } from "../lib/query";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";
import { CommandOutcomeView } from "./LiveOps";

export function FleetWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const card = gcs.fleet.find((d) => d.drone_id === ui.selectedDrone) ?? gcs.fleet[0] ?? null;

  return (
    <div className="fleet">
      <Section
        className="fleet__matrix"
        title="Fleet status"
        icon="drone"
        actions={<span className="muted small">{gcs.dronesOnline} of {gcs.dronesTotal} connected · select a row for detail</span>}
        flush
      >
        {gcs.fleet.length === 0 ? (
          gcs.backendError ? (
            <Empty icon="drone" title="Fleet unknown">The backend is unreachable, so the aircraft list cannot be read.</Empty>
          ) : !gcs.booted ? (
            <Loading label="Waiting for the backend" />
          ) : (
            <Empty icon="drone" title="No aircraft configured">Aircraft are declared in config/fleet.yaml.</Empty>
          )
        ) : (
          <div className="fleet__scroll">
            <table className="tbl tbl--click fm">
              <thead>
                <tr>
                  <th>Aircraft</th>
                  <th>Link</th>
                  <th>Identity</th>
                  <th>Armed</th>
                  <th>Flight state</th>
                  <th>Mode</th>
                  <th>Battery</th>
                  <th>GPS</th>
                  <th>Command</th>
                  <th className="fm__r">Last contact</th>
                </tr>
              </thead>
              <tbody>
                {gcs.fleet.map((c) => (
                  <FleetRow key={c.drone_id} card={c} selected={card?.drone_id === c.drone_id} onSelect={ui.selectDrone} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
      {card ? <AircraftDetail key={card.drone_id} card={card} /> : null}
    </div>
  );
}

/** One aircraft as a matrix row. Every cell is the card's own reported value. */
function FleetRow({ card, selected, onSelect }: { card: DroneCard; selected: boolean; onSelect: (id: string) => void }) {
  const age = useLiveAge(card.drone_id);
  const r = readiness(card);
  const flight =
    card.in_air_status === "NO_DATA" || card.in_air === null
      ? null
      : card.in_air
        ? "AIRBORNE"
        : card.landed_state_status !== "NO_DATA" && card.landed_state
          ? humanize(card.landed_state).toUpperCase()
          : "ON GROUND";
  return (
    <tr
      className={selected ? "tbl__sel" : ""}
      onClick={() => onSelect(card.drone_id)}
      onKeyDown={(e) => (e.key === "Enter" || e.key === " " ? onSelect(card.drone_id) : undefined)}
      tabIndex={0}
      aria-selected={selected}
    >
      <td>
        <div className={`fm__id ac--${card.role}`}>
          <Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={14} />
          <strong>{card.drone_id}</strong>
          <small>{card.role}</small>
        </div>
        <Chip tone={r.tone} title={r.why}>{r.label}</Chip>
      </td>
      <td>
        <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
      </td>
      <td>
        <IdentityChip card={card} short />
      </td>
      <td>
        <Value value={card.armed === null ? null : card.armed ? "ARMED" : "DISARMED"} status={card.armed_status} />
      </td>
      <td>
        <Value value={flight} status={card.in_air_status} />
      </td>
      <td>
        <Value value={card.flight_mode} status={card.flight_mode_status} />
      </td>
      <td>
        <div className="fm__batt">
          <Meter percent={card.battery_percent} status={card.battery_status} />
          <Value value={card.battery_percent} status={card.battery_status} unit="%" />
        </div>
      </td>
      <td>
        <Value value={card.gps_fix} status={card.gps_status} /> <Value value={card.satellites} status={card.gps_status} unit="sat" />
      </td>
      <td>{card.busy_with_command ? <Chip tone="info">{card.busy_with_command}</Chip> : <span className="muted">—</span>}</td>
      <td className={`fm__r mono small ${age !== null && age > 5 ? "t-warn" : ""}`}>{formatAge(age)}</td>
    </tr>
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

function AircraftDetail({ card }: { card: DroneCard }) {
  const ui = useConsole();
  const gcs = useGcs();
  const age = useLiveAge(card.drone_id);
  const detail = useQuery((signal) => api.drone(card.drone_id, signal), [card.drone_id], { intervalMs: 3000 });
  const health = useQuery((signal) => api.droneHealth(card.drone_id, signal), [card.drone_id], { intervalMs: 3000 });
  const commands = useQuery((signal) => api.droneCommands(card.drone_id, signal), [card.drone_id], { intervalMs: 5000 });
  const history = useQuery((signal) => api.telemetryHistory(card.drone_id, signal), [card.drone_id], { intervalMs: 15000 });

  const d = detail.data;
  const t = d?.telemetry;
  const battery = field(t, "battery");
  const gps = field(t, "gps");
  const position = field(t, "position");
  const velocity = field(t, "velocity");
  const attitude = field(t, "attitude");
  const healthField = health.data?.health ?? null;
  const link = (health.data?.link ?? {}) as Record<string, unknown>;
  const failsafeAlerts = gcs.alerts.filter((a) => a.drone_id === card.drone_id);
  const rejected = (link["rejected_samples"] ?? {}) as Record<string, number>;
  const rejectedTotal = Object.values(rejected).reduce((n, v) => n + v, 0);
  const lastRejection = (link["last_rejection"] ?? null) as Record<string, unknown> | null;
  const samples = history.data?.samples ?? [];

  return (
    <div className="fleet__detail">
      <header className="fd__h">
        <div>
          <h1>
            <Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={18} /> {card.drone_id}
            <small>{d?.name ?? ""}</small>
          </h1>
          <div className="rowx">
            <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
            <IdentityChip card={card} />
            <Chip tone="neutral">{card.role}</Chip>
            <span className="muted small">last telemetry {formatAge(age)}</span>
          </div>
        </div>
        <Updated at={detail.updatedAt} error={detail.error} loading={detail.loading} />
      </header>
      <ErrorNotice error={detail.error} compact />
      {card.identity_status === "REJECTED" ? (
        <Notice tone="bad" title="Wrong aircraft on this endpoint — link refused, commands blocked">
          {card.identity_reason} Check the MAV_SYS_ID on the airframe and the MAVLink Router endpoint for {card.drone_id}.
        </Notice>
      ) : card.identity_status === "NOT_PROBED" ? (
        <Notice tone="warn" title="Identity not probed">
          {card.identity_reason} This is a bench setting; the backend refuses it in the field.
        </Notice>
      ) : null}

      <div className="fd__grid">
        <Section title="Identity" icon="shield">
          {d ? (
            <KV
              rows={[
                ["MAVLink system id", `${d.system_id} (configured)`],
                ["Component id", d.component_id],
                ["Endpoint", <code>{d.endpoint}</code>],
                ["Hardware UID", d.identity?.hardware_uid ?? <span className="muted">not reported</span>],
                ["Autopilot", d.identity?.autopilot ?? "--"],
                ["Firmware", d.identity?.firmware_version ? `${d.identity.firmware_vendor ?? ""} ${d.identity.firmware_version}` : "--"],
                ["Product", d.identity?.product_name ?? "--"],
              ]}
            />
          ) : (
            <Loading />
          )}
          {!card.identity_verified ? (
            <p className="note">Until the system id on the wire is verified, every command to this aircraft is refused.</p>
          ) : null}
        </Section>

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
                ["Identity", <IdentityChip card={card} />],
                ["Last error", d.connection.last_error ?? "none"],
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
          ) : null}
        </Section>

        <Section title="Telemetry freshness" icon="clock">
          {t ? (
            <table className="tbl tbl--compact">
              <tbody>
                {Object.entries(t).map(([stream, f]) => (
                  <tr key={stream}>
                    <td>{humanize(stream)}</td>
                    <td>
                      <Chip tone={freshTone(f.status)}>{f.status.replace(/_/g, " ")}</Chip>
                    </td>
                    <td className="mono small">{f.age_s !== null ? `${f.age_s.toFixed(1)}s` : "--"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Loading />
          )}
        </Section>

        <Section title="Power" icon="battery">
          <KV
            rows={[
              ["Charge", <Value value={card.battery_percent} status={card.battery_status} unit="%" />],
              ["Voltage", <Value value={card.battery_voltage_v} status={card.battery_status} unit="V" digits={2} />],
              ["Current", <Value value={num(battery?.value, "current_a")} status={battery?.status} unit="A" digits={1} />],
              ["Remaining (reported)", <Value value={num(battery?.value, "remaining_percent")} status={battery?.status} unit="%" />],
            ]}
          />
          <p className="muted small">Current is blank if the autopilot does not measure it. Energy for delivery is checked per task in Live Ops.</p>
        </Section>

        <Section title="Position and motion" icon="gps">
          <KV
            rows={[
              ["Latitude", <Value value={card.latitude} status={card.position_status} digits={6} />],
              ["Longitude", <Value value={card.longitude} status={card.position_status} digits={6} />],
              ["Altitude (relative)", <Value value={card.altitude_relative_m} status={card.position_status} unit="m" digits={1} />],
              ["Altitude (AMSL)", <Value value={num(position?.value, "absolute_altitude_m")} status={position?.status} unit="m" digits={1} />],
              ["Ground speed", <Value value={card.ground_speed_mps} status={card.speed_status} unit="m/s" digits={1} />],
              ["Vertical speed", <Value value={card.vertical_speed_mps} status={card.speed_status} unit="m/s" digits={1} />],
              ["Heading", <Value value={card.heading_deg} status={card.heading_status} unit="°" />],
              ["Roll / pitch", <><Value value={num(attitude?.value, "roll_deg")} status={attitude?.status} unit="°" digits={1} /> / <Value value={num(attitude?.value, "pitch_deg")} status={attitude?.status} unit="°" digits={1} /></>],
              ["Velocity stream", velocity ? <Chip tone={freshTone(velocity.status)}>{velocity.status}</Chip> : "--"],
            ]}
          />
        </Section>

        <Section title="GPS" icon="gps">
          <KV
            rows={[
              ["Fix", <Value value={card.gps_fix} status={card.gps_status} />],
              ["Satellites", <Value value={card.satellites} status={card.gps_status} />],
              ["Stream", gps ? <Chip tone={freshTone(gps.status)}>{gps.status.replace(/_/g, " ")}</Chip> : "--"],
            ]}
          />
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
            <p className="muted small">No PX4 health telemetry {healthField ? `(${healthField.status})` : ""}.</p>
          )}
          <ul className="checks">
            <li>
              <NotImplemented why="No airspeed telemetry stream is collected from PX4." />
              <span className="checks__n">Airspeed sensor</span>
            </li>
            <li>
              <NotImplemented why="No distance-sensor telemetry is collected from PX4." />
              <span className="checks__n">Rangefinder</span>
            </li>
          </ul>
        </Section>

        <Section title="Failsafe and mission" icon="alert">
          <KV
            rows={[
              ["Flight mode", <Value value={card.flight_mode} status={card.flight_mode_status} />],
              ["Armed", <Value value={card.armed} status={card.armed_status} />],
              ["In air", <Value value={card.in_air} status={card.in_air_status} />],
              ["Landed state", <Value value={card.landed_state} status={card.landed_state_status} />],
              ["Geofence", <Chip tone={card.geofence_status === "INSIDE" ? "ok" : card.geofence_status === "BREACHED" ? "bad" : card.geofence_status === "NEAR_BOUNDARY" ? "warn" : "unknown"}>{card.geofence_status}</Chip>],
              ["Mission", card.mission_id ? (ui.missions.data?.find((m) => m.id === card.mission_id)?.name ?? card.mission_id.slice(0, 8)) : "none"],
              ["Sector", card.sector_code ?? "none"],
              ["Delivery task", card.delivery_task_id ? card.delivery_task_id.slice(0, 8) : "none"],
            ]}
          />
          <p className="muted small">PX4 owns battery, link-loss and geofence failsafes. The GCS reports them; it does not override them.</p>
          {failsafeAlerts.length ? (
            <ul className="alerts">
              {failsafeAlerts.map((a) => (
                <AlertItem key={`${a.code}-${a.raised_at}`} alert={a} />
              ))}
            </ul>
          ) : null}
          {d?.status_texts.length ? (
            <details>
              <summary className="small">PX4 status messages ({d.status_texts.length})</summary>
              <ul className="plainlist small">
                {d.status_texts.slice(-15).map((s, i) => (
                  <li key={i}>
                    <span className="mono">{s.received_at ? fmtTime(s.received_at) : ""}</span> {s.severity ? <Chip tone="neutral">{s.severity}</Chip> : null} {s.text}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
        </Section>

        <Section className="fd__wide" title="Recorded altitude and speed" icon="activity" actions={<Updated at={history.updatedAt} error={history.error} />}>
          {samples.length > 1 ? (
            <Chart
              height={130}
              series={[
                { label: "altitude m", color: "var(--cy)", points: samples.map((s) => ({ t: Date.parse(s.sampled_at) / 1000, v: s.relative_altitude_m })) },
                { label: "speed m/s", color: "var(--ok)", points: samples.map((s) => ({ t: Date.parse(s.sampled_at) / 1000, v: s.ground_speed_mps })) },
              ]}
            />
          ) : (
            <p className="muted small">No recorded samples. Telemetry is persisted once the aircraft is connected and reporting; link gaps are left as gaps.</p>
          )}
        </Section>

        <CommandsPanel card={card} />

        <Section className="fd__wide" title="Command history" icon="list" actions={<Updated at={commands.updatedAt} error={commands.error} />} flush>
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
    </div>
  );
}

type Cmd = "arm" | "disarm" | "takeoff" | "land" | "rtl" | "hold" | "goto";

const CMD_TEXT: Record<Cmd, { title: string; body: string; label: string; variant: "primary" | "warn" | "danger" }> = {
  arm: { title: "Arm", body: "Motors will be armed. The backend refuses unless battery, GPS, health and telemetry freshness all pass. Propellers will spin on takeoff.", label: "Arm", variant: "danger" },
  disarm: { title: "Disarm", body: "Refused by the backend while the aircraft reports being airborne.", label: "Disarm", variant: "warn" },
  takeoff: { title: "Take off", body: "The aircraft climbs to the given altitude above home. It must be armed.", label: "Take off", variant: "danger" },
  land: { title: "Land", body: "Descends and lands at the current position. Ensure the ground below is clear.", label: "Land", variant: "warn" },
  rtl: { title: "Return to launch", body: "PX4 flies the return using its configured RTL behaviour.", label: "Return to launch", variant: "warn" },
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
  const gotoError =
    lat === null || Number.isNaN(lat) || lat < -90 || lat > 90
      ? "Latitude −90 to 90."
      : lon === null || Number.isNaN(lon) || lon < -180 || lon > 180
        ? "Longitude −180 to 180."
        : amsl === null || Number.isNaN(amsl)
          ? "AMSL altitude required (metres above sea level, not above home)."
          : null;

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
    <Section className="fd__wide" title={`Commands · ${card.drone_id}`} icon="activity">
      <div className="cmds">
        <div className="cmds__g">
          <h4>Recovery</h4>
          <div className="btnrow">
            <Button size="sm" icon="pause" disabledReason={why("hold")} onClick={() => setCmd("hold")}>
              Hold
            </Button>
            <Button size="sm" icon="home" variant="warn" disabledReason={why("rtl")} onClick={() => setCmd("rtl")}>
              RTL
            </Button>
            <Button size="sm" icon="target" variant="warn" disabledReason={why("land")} onClick={() => setCmd("land")}>
              Land
            </Button>
          </div>
        </div>
        <div className="cmds__g">
          <h4>Ground and launch</h4>
          <div className="btnrow">
            <Button size="sm" disabledReason={why("arm")} onClick={() => setCmd("arm")}>
              Arm
            </Button>
            <Button size="sm" disabledReason={why("disarm")} onClick={() => setCmd("disarm")}>
              Disarm
            </Button>
          </div>
          <div className="form__row form__row--end">
            <Field label="Takeoff altitude (m)" error={altError}>
              <input className="in in--sm" inputMode="decimal" value={alt} onChange={(e) => setAlt(e.target.value)} />
            </Field>
            <Button size="sm" variant="warn" disabledReason={why("takeoff") ?? altError} onClick={() => setCmd("takeoff")}>
              Take off
            </Button>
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
          <Button size="sm" variant="warn" disabledReason={why("goto") ?? gotoError} onClick={() => setCmd("goto")}>
            Fly to point
          </Button>
        </div>
      </div>
      <BlockedReason>{blocked}</BlockedReason>
      <p className="muted small">
        Every command is checked against live telemetry first (link, verified identity, freshness; battery, GPS and health for
        flight commands) and recorded in the audit log, including refusals.
      </p>
      {action.busy ? (
        <Notice tone="info" title={`${cmd ? cmd.toUpperCase() : "Command"} in progress`}>
          Sent to {card.drone_id}. Waiting for PX4's acknowledgement, then for telemetry received after sending that shows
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

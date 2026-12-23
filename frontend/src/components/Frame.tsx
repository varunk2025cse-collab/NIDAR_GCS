/**
 * The application frame of the clean ("deck") look: a focus band for the
 * selected aircraft under the top bar, and a console bar at the bottom.
 *
 * Both only show what the backend reported. A value the aircraft has not
 * sent is shown as "--" (never 0), a stale one is dimmed and marked, and an
 * aircraft without a link says NO LINK instead of its last mode.
 */
import { useMemo, useState, type ReactNode } from "react";
import type { ActiveAlert, DroneCard, Freshness, MissionEvent } from "../api/types";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";
import { Icon } from "./common/Icon";
import { formatAge } from "./primitives";

/** Same rule as the Fleet workspace: a link that is up, possibly degraded. */
const LINKED = new Set(["CONNECTED", "DEGRADED"]);

/* -------------------------------------------------------------------------- */
/* focus band                                                                 */
/* -------------------------------------------------------------------------- */

function Fact({ k, children, status, title }: { k: string; children: ReactNode; status?: Freshness | null; title?: string }) {
  const cls = status === "NO_DATA" ? "fb__f fb__f--none" : status === "STALE" ? "fb__f fb__f--stale" : "fb__f";
  return (
    <span className={cls} title={title ?? (status === "STALE" ? `${k}: stale` : status === "NO_DATA" ? `${k}: no data from the aircraft` : undefined)}>
      <small>{k}</small>
      <b className="mono">{children}</b>
      {status === "STALE" ? <em>stale</em> : null}
    </span>
  );
}

function num(v: number | null | undefined, status: Freshness | null | undefined, digits: number, unit = ""): string {
  if (v === null || v === undefined || !Number.isFinite(v) || status === "NO_DATA") return "--";
  return `${v.toFixed(digits)}${unit}`;
}

export function armState(card: DroneCard): { label: string; tone: "armed" | "disarmed" | "nolink" | "unknown" } {
  if (!LINKED.has(card.connection_state)) return { label: "NO LINK", tone: "nolink" };
  if (card.armed === null || card.armed_status === "NO_DATA") return { label: "ARM ?", tone: "unknown" };
  return card.armed ? { label: "ARMED", tone: "armed" } : { label: "DISARMED", tone: "disarmed" };
}

export function FocusBand({ children }: { children?: ReactNode }) {
  const gcs = useGcs();
  const ui = useConsole();
  const card = gcs.fleet.find((c) => c.drone_id === ui.selectedDrone) ?? gcs.fleet[0] ?? null;
  return (
    <section className={`fb ${card ? `fb--${armState(card).tone}` : "fb--unknown"}`} aria-label="Selected aircraft">
      {card ? <FocusFacts card={card} /> : <span className="fb__none">No aircraft reported by the backend.</span>}
      <span className="fb__sp" />
      {children}
    </section>
  );
}

function FocusFacts({ card }: { card: DroneCard }) {
  const age = useLiveAge(card.drone_id);
  const arm = armState(card);
  const linked = LINKED.has(card.connection_state);
  const vs = card.vertical_speed_mps;
  const bat =
    card.battery_percent !== null && card.battery_status !== "NO_DATA"
      ? `${Math.round(card.battery_percent)}%`
      : card.battery_voltage_v !== null && card.battery_status !== "NO_DATA"
        ? `${card.battery_voltage_v.toFixed(1)} V`
        : "--";
  return (
    <>
      <span className={`fb__arm fb__arm--${arm.tone}`}>{arm.label}</span>
      <span className="fb__id">
        <Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={16} />
        <strong>{card.drone_id}</strong>
        <small>{card.role.toLowerCase()}</small>
      </span>
      <span className="fb__mode" title={card.flight_mode_status === "STALE" ? "Flight mode: stale" : "Flight mode reported by the autopilot"}>
        {linked && card.flight_mode && card.flight_mode_status !== "NO_DATA" ? card.flight_mode : "--"}
      </span>
      <span className="fb__facts">
        <Fact k="HDG" status={card.heading_status}>{num(card.heading_deg, card.heading_status, 0, "°")}</Fact>
        <Fact k="ALT" status={card.position_status}>{num(card.altitude_relative_m, card.position_status, 1, " m")}</Fact>
        <Fact k="GS" status={card.speed_status}>{num(card.ground_speed_mps, card.speed_status, 1, " m/s")}</Fact>
        <Fact k="V/S" status={card.speed_status}>{vs === null || card.speed_status === "NO_DATA" ? "--" : `${vs >= 0 ? "+" : ""}${vs.toFixed(1)}`}</Fact>
        <Fact k="BAT" status={card.battery_status}>{bat}</Fact>
        <Fact k="SAT" status={card.gps_status}>
          {card.satellites === null || card.gps_status === "NO_DATA" ? "--" : `${card.satellites}${card.gps_fix ? ` · ${card.gps_fix}` : ""}`}
        </Fact>
        <Fact k="LINK" status={age === null ? "NO_DATA" : null} title="Time since the last message from this aircraft">
          {age === null ? "--" : formatAge(age)}
        </Fact>
      </span>
    </>
  );
}

/* -------------------------------------------------------------------------- */
/* vehicle card body                                                          */
/* -------------------------------------------------------------------------- */

/** A heartbeat lamp: green while messages arrive, amber once they pause, grey
 * with no link. It follows the link state and the age of the last message;
 * it never turns green on its own. */
export function Heartbeat({ card, age }: { card: DroneCard; age: number | null }) {
  const linked = LINKED.has(card.connection_state);
  const tone = !linked || age === null ? "off" : age < 3 ? "live" : "slow";
  const title = !linked ? `${card.connection_state}: no link` : age === null ? "No message received yet" : `Last message ${formatAge(age)}`;
  return <span className={`hb hb--${tone}`} title={title} aria-label={title} />;
}

/** Battery as a bar when the autopilot reports a percentage. With only a
 * voltage there is no bar (a voltage is not a charge), and with nothing the
 * bar is empty and says NO DATA. */
export function BatteryBar({ card }: { card: DroneCard }) {
  const none = card.battery_status === "NO_DATA";
  const pct = !none && card.battery_percent !== null && Number.isFinite(card.battery_percent) ? Math.max(0, Math.min(100, card.battery_percent)) : null;
  const volts = !none && card.battery_voltage_v !== null && Number.isFinite(card.battery_voltage_v) ? card.battery_voltage_v : null;
  const tone = pct === null ? "none" : pct < 20 ? "bad" : pct < 35 ? "warn" : "ok";
  const stale = card.battery_status === "STALE";
  return (
    <div className={`bbar bbar--${tone} ${stale ? "bbar--stale" : ""}`} title={stale ? "Battery: stale" : pct === null && volts !== null ? "The autopilot reports a voltage but no charge percentage" : undefined}>
      <span className="bbar__k">BAT</span>
      <span className="bbar__track">{pct !== null ? <i style={{ width: `${pct}%` }} /> : null}</span>
      <b className="mono">
        {pct !== null ? `${Math.round(pct)}%` : volts !== null ? `${volts.toFixed(1)} V` : "NO DATA"}
        {pct !== null && volts !== null ? <small> {volts.toFixed(1)} V</small> : null}
        {stale ? <small> stale</small> : null}
      </b>
    </div>
  );
}

/** The body of a fleet card in the clean look: mode, arm state, battery bar
 * and the flight numbers, all straight from the card. */
export function VehicleBody({ card }: { card: DroneCard }) {
  const linked = LINKED.has(card.connection_state);
  const arm = armState(card);
  const mode = linked && card.flight_mode && card.flight_mode_status !== "NO_DATA" ? card.flight_mode : null;
  return (
    <div className="vb">
      <div className="vb__mode">
        <b className={`mono ${mode ? "" : "vb__mode--none"} ${card.flight_mode_status === "STALE" ? "vb__mode--stale" : ""}`}>{mode ?? "--"}</b>
        <span className={`vb__arm vb__arm--${arm.tone}`}>{arm.label}</span>
      </div>
      <BatteryBar card={card} />
      <div className="vb__facts">
        <Fact k="ALT" status={card.position_status}>{num(card.altitude_relative_m, card.position_status, 1, " m")}</Fact>
        <Fact k="GS" status={card.speed_status}>{num(card.ground_speed_mps, card.speed_status, 1, " m/s")}</Fact>
        <Fact k="SAT" status={card.gps_status}>{card.satellites === null || card.gps_status === "NO_DATA" ? "--" : String(card.satellites)}</Fact>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* console bar                                                                */
/* -------------------------------------------------------------------------- */

interface Entry {
  key: string;
  at: string;
  level: "bad" | "warn" | "info";
  source: string;
  text: string;
}

function levelOf(severity: string | undefined): Entry["level"] {
  const s = (severity ?? "").toUpperCase();
  if (s === "CRITICAL" || s === "EMERGENCY" || s === "ERROR") return "bad";
  if (s === "WARNING" || s === "WARN") return "warn";
  return "info";
}

function humanType(t: string): string {
  return t.replace(/_/g, " ").toLowerCase();
}

export function entriesFrom(events: MissionEvent[], alerts: ActiveAlert[]): Entry[] {
  const out: Entry[] = [];
  for (const a of alerts) {
    if (!a.raised_at || Number.isNaN(new Date(a.raised_at).getTime())) continue;
    out.push({ key: `a:${a.alert_id ?? a.code}:${a.raised_at}`, at: a.raised_at, level: levelOf(a.severity), source: a.drone_id ?? "GCS", text: a.message });
  }
  events.forEach((e, i) => {
    // A message without a readable time cannot be placed in the log.
    if (!e.occurred_at || Number.isNaN(new Date(e.occurred_at).getTime())) return;
    out.push({
      key: `e:${e.id ?? i}:${e.occurred_at}`,
      at: e.occurred_at,
      level: levelOf(e.severity),
      source: e.drone_id ?? "GCS",
      text: e.message ? e.message : humanType(e.event_type),
    });
  });
  return out.sort((a, b) => b.at.localeCompare(a.at));
}

function clock(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "--:--:--" : d.toLocaleTimeString([], { hour12: false });
}

export function ConsoleBar() {
  const gcs = useGcs();
  const ui = useConsole();
  const [open, setOpen] = useState(false);
  const entries = useMemo(() => entriesFrom(gcs.events, gcs.alerts), [gcs.events, gcs.alerts]);
  const last = entries[0] ?? null;
  const critical = gcs.alerts.filter((a) => levelOf(a.severity) === "bad").length;
  return (
    <footer className={`cbar ${open ? "cbar--open" : ""}`} aria-label="Console">
      {open ? (
        <ol className="cbar__log" aria-label="Recent messages">
          {entries.length === 0 ? <li className="cbar__e cbar__e--info"><span>No messages received yet.</span></li> : null}
          {entries.slice(0, 12).map((e) => (
            <li key={e.key} className={`cbar__e cbar__e--${e.level}`}>
              <time className="mono">{clock(e.at)}</time>
              <b>{e.source}</b>
              <span>{e.text}</span>
            </li>
          ))}
        </ol>
      ) : null}
      <div className="cbar__row">
        <button type="button" className="cbar__t" aria-expanded={open} onClick={() => setOpen((o) => !o)} title={open ? "Hide recent messages" : "Show recent messages"}>
          <Icon name="chevron" size={12} className={open ? "cbar__chev cbar__chev--open" : "cbar__chev"} />
          CONSOLE
        </button>
        {last ? (
          <span className={`cbar__last cbar__last--${last.level}`} title={last.text}>
            <time className="mono">{clock(last.at)}</time>
            <b>{last.source}</b>
            <span>{last.text}</span>
          </span>
        ) : (
          <span className="cbar__last cbar__last--info">No messages received yet.</span>
        )}
        <span className="fb__sp" />
        <span className="cbar__n">{entries.length} entries</span>
        <button type="button" className={`cbar__n cbar__alerts ${critical ? "cbar__alerts--bad" : ""}`} onClick={() => ui.navigate("history", { intent: "alerts" })}>
          {gcs.alerts.length} alert{gcs.alerts.length === 1 ? "" : "s"}
          {critical ? ` · ${critical} critical` : ""}
        </button>
        <span className={`cbar__link cbar__link--${gcs.link === "OPEN" ? "ok" : "bad"}`} title="Ground-station backend websocket">
          <i /> {gcs.link === "OPEN" ? "backend live" : "backend down"}
        </span>
      </div>
    </footer>
  );
}

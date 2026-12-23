/**
 * Vehicle Setup & Pre-arm Diagnostics: why one aircraft is or is not ready,
 * with the evidence, source and age behind every check (lib/diagnostics.ts).
 *
 * Read-only. Nothing on this screen sends anything to an aircraft: no
 * parameter read or write, calibration, arming or command. The parameter
 * re-read lives on the Fleet page.
 *
 * Data (existing contracts): the WebSocket fleet card and alerts,
 * GET /drones/{id}/telemetry and GET /drones/{id}/health, both polled for the
 * selected aircraft only.
 *
 * Layout: page header (title, one plain line about the aircraft, aircraft
 * picker), a facts bar, tabs, a one-sentence explanation per tab, then
 * panels of simple rows: state, check and why, reported value, age. The
 * source and evidence open under each row.
 */
import { useMemo, useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { DroneCard } from "../api/types";
import { Icon, type IconName } from "../components/common/Icon";
import { formatAge } from "../components/primitives";
import { fmtTime } from "../components/ui";
import { CONFIG_WORD, configCheck, diagnostics, type Check, type CheckState, type Diagnostics, type PrearmMessage } from "../lib/diagnostics";
import { linkState } from "../lib/hud";
import { useQuery } from "../lib/query";
import { useConsole } from "../state/console";
import { useGcs, useTick } from "../state/store";

const TELEMETRY_POLL_MS = 1000;
const HEALTH_POLL_MS = 2000;

type SectionId = "overview" | "identity" | "sensors" | "gps" | "compass" | "battery" | "prearm" | "failsafe" | "params";
const SECTIONS: { id: SectionId; label: string; icon: IconName; intro: string }[] = [
  { id: "overview", label: "Readiness", icon: "check", intro: "Can this aircraft be armed? It shows Ready only when every required check has live proof. Anything unknown counts against it." },
  { id: "identity", label: "Identity & link", icon: "link", intro: "Is the ground station talking to the right aircraft? Checks the link, the airframe identity and the data streams." },
  { id: "sensors", label: "Sensors", icon: "cpu", intro: "Are the flight sensors there and healthy? This is what the autopilot says about itself. It does not tell you whether they are calibrated." },
  { id: "gps", label: "GPS & EKF", icon: "gps", intro: "Does the aircraft know where it is? GPS fix and satellites, and whether the autopilot's position estimate (EKF) trusts them. HDOP has no unit: lower is better." },
  { id: "compass", label: "Compass", icon: "target", intro: "Can the aircraft trust its heading? A healthy compass is not the same as a calibrated one." },
  { id: "battery", label: "Battery", icon: "battery", intro: "Is the battery data there and believable? Voltage and percent come from the autopilot's battery monitor; per-pack detail is added when the aircraft sends it." },
  { id: "prearm", label: "Pre-arm", icon: "shield", intro: "What is stopping the aircraft from arming? These are the autopilot's own PreArm messages. No messages is not the same as a pass." },
  { id: "failsafe", label: "Failsafes", icon: "flag", intro: "What will the aircraft do if something goes wrong? Shows what is configured on the aircraft. Configured does not mean tested." },
  { id: "params", label: "Parameters", icon: "list", intro: "Safety parameters read from the aircraft. Read-only: nothing here changes them." },
];

const STATE_WORD: Record<CheckState, string> = {
  PASS: "Pass",
  FAIL: "Fail",
  ATTENTION: "Attention",
  STALE: "Stale",
  UNKNOWN: "Unknown",
  UNAVAILABLE: "Not available",
  INFO: "Info",
};

const STATE_TITLE: Record<CheckState, string> = {
  PASS: "Verified with live evidence",
  FAIL: "Verified failure",
  ATTENTION: "Reported, needs attention",
  STALE: "Last evidence is too old",
  UNKNOWN: "Not enough evidence: not a pass",
  UNAVAILABLE: "The backend does not provide this",
  INFO: "Information only; not part of readiness",
};

const READINESS_WORD: Record<string, string> = {
  READY: "Ready",
  "NOT READY": "Not ready",
  "CHECK REQUIRED": "Check required",
  STALE: "Data is stale",
  UNKNOWN: "Unknown",
};

/** Worst state of a list, for the summary tiles. INFO and UNAVAILABLE never decide it. */
function worst(list: Check[]): CheckState | null {
  for (const s of ["FAIL", "STALE", "ATTENTION", "UNKNOWN", "PASS"] as CheckState[]) {
    if (list.some((c) => c.state === s)) return s;
  }
  return null;
}

export function VehicleSetupWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const droneId = ui.selectedDrone;
  const card = gcs.fleet.find((c) => c.drone_id === droneId) ?? null;
  const telemetry = useQuery(droneId ? (signal) => api.droneTelemetry(droneId, signal) : null, [droneId], { intervalMs: TELEMETRY_POLL_MS });
  const health = useQuery(droneId ? (signal) => api.droneHealth(droneId, signal) : null, [droneId], { intervalMs: HEALTH_POLL_MS });
  useTick(1000);
  const wsOpen = gcs.link === "OPEN";

  const picker = (
    <nav className="vs__pick" aria-label="Aircraft">
      {gcs.fleet.map((c) => {
        const link = linkState(c, wsOpen);
        const tone = link === "CONNECTED" || link === "SIMULATION" ? "ok" : link === "DISCONNECTED" ? "bad" : link === "STALE" ? "warn" : "unknown";
        return (
          <button key={c.drone_id} type="button" aria-pressed={c.drone_id === droneId} onClick={() => ui.selectDrone(c.drone_id)} title={`${c.drone_id} (${c.role}): ${link}`}>
            <i className={`vs__dot vs__dot--${tone}`} aria-hidden="true" />
            <b>{c.drone_id}</b>
            <small>{c.role.toLowerCase()}</small>
            {c.prearm_failures?.length ? <span className="vs__badge" title="PreArm messages in the last 90 s">{c.prearm_failures.length}</span> : null}
          </button>
        );
      })}
      {gcs.fleet.length === 0 ? <span className="vs__muted">No aircraft reported by the backend.</span> : null}
    </nav>
  );

  return (
    <div className="vs">
      {card ? (
        <Setup
          key={card.drone_id}
          card={card}
          picker={picker}
          d={diagnostics(
            card,
            telemetry.data,
            health.data,
            gcs.alerts,
            telemetry.updatedAt && !telemetry.error ? Date.now() - telemetry.updatedAt.getTime() : telemetry.updatedAt ? Number.POSITIVE_INFINITY : null,
            wsOpen,
            Boolean(telemetry.error),
          )}
          updatedAt={telemetry.updatedAt}
          healthLoaded={Boolean(health.data && health.data.drone_id === card.drone_id)}
          execution={gcs.safety ? { state: gcs.safety.execution.state, reason: gcs.safety.execution.reason_code ?? null } : { state: "UNKNOWN", reason: null }}
          openFleet={() => ui.navigate("fleet")}
        />
      ) : (
        <>
          <PageHead title="Setup & pre-arm" sub="Read-only vehicle diagnostics" picker={picker} />
          <p className="vs__none">{droneId ? `${droneId} is not in the fleet the backend reports.` : "Select an aircraft above."}</p>
        </>
      )}
    </div>
  );
}

function PageHead({ title, sub, picker }: { title: string; sub: ReactNode; picker: ReactNode }) {
  return (
    <header className="vs__head">
      <span className="vs__headicon" aria-hidden="true"><Icon name="shield" size={22} /></span>
      <div className="vs__headtext">
        <h1>{title}</h1>
        <p>{sub}</p>
      </div>
      <div className="vs__headright">
        {picker}
        <span className="vs__ro" title="This page sends nothing to any aircraft"><Icon name="eye" size={13} /> Read-only</span>
      </div>
    </header>
  );
}

function Setup({ card, picker, d, updatedAt, healthLoaded, execution, openFleet }: {
  card: DroneCard; picker: ReactNode; d: Diagnostics; updatedAt: Date | null; healthLoaded: boolean; execution: { state: string; reason: string | null }; openFleet: () => void;
}) {
  const [section, setSection] = useState<SectionId>("overview");
  const m = d.model;
  const lists: Record<SectionId, Check[]> = {
    overview: d.required, identity: d.identity, sensors: d.sensors, gps: [...d.gps, ...d.ekf], compass: d.compass,
    battery: d.battery, prearm: [], failsafe: d.failsafe, params: d.config ? d.config.items.map((i) => configCheck(d.config, i)) : [],
  };
  const current = d.prearm.filter((p) => p.when === "CURRENT").length;
  const configured = card.configured_system_id ?? null;
  const heard = card.observed_system_id ?? null;
  const info = SECTIONS.find((s) => s.id === section) ?? SECTIONS[0]!;
  const sub = [
    card.drone_id,
    card.role.toLowerCase(),
    d.vehicleType ? d.vehicleType.toLowerCase() : "vehicle type not reported",
    card.firmware_version ? `firmware ${card.firmware_version}` : "firmware not reported",
  ].join(" · ");
  return (
    <>
      <PageHead
        title="Setup & pre-arm"
        sub={
          <>
            {sub}
            <span className={`vs__src vs__src--${d.source === "ARDUPILOT SITL" ? "sitl" : "unknown"}`} title={d.source === "UNKNOWN" ? "The backend does not declare this aircraft real or synthetic" : "The backend verified a simulator"}>
              {d.source === "UNKNOWN" ? "Source unknown" : "ArduPilot SITL"}
            </span>
          </>
        }
        picker={picker}
      />

      <dl className="vs__facts" aria-label="Aircraft identity and link">
        <Fact k="Link" v={sentence(d.link)} tone={d.link === "CONNECTED" || d.link === "SIMULATION" ? "ok" : d.link === "DISCONNECTED" ? "bad" : "warn"} />
        <Fact k="Telemetry" v={d.feedFailed ? "Request failed" : sentence(m.feed)} tone={m.feed === "LIVE" && !d.feedFailed ? "ok" : "warn"} sub={m.feed === "NO DATA" && m.api_answering ? "nothing from the aircraft" : updatedAt ? formatAge((Date.now() - updatedAt.getTime()) / 1000) : "no answer yet"} />
        <Fact mono k="SysID" v={`${configured ?? "?"} / ${heard ?? "not heard"}`} tone={configured !== null && heard !== null && configured !== heard ? "bad" : undefined} title="Configured / heard on the wire" />
        <Fact k="Mode" v={m.flight_mode.value ?? (m.flight_mode.state === "UNAVAILABLE" ? "not provided" : "no data")} tone={m.flight_mode.state === "STALE" ? "warn" : undefined} />
        <Fact k="Armed" v={m.armed.value === null ? "No data" : m.armed.value ? "Armed" : "Disarmed"} tone={m.armed.value ? "bad" : undefined} />
        <Fact k="Execution" v={sentence(execution.state)} sub={`${execution.reason ? `${execution.reason.toLowerCase().replace(/_/g, " ")} · ` : ""}display only`} title={execution.reason ?? undefined} />
      </dl>

      <nav className="vs__tabs" aria-label="Diagnostic sections">
        {SECTIONS.map((s) => {
          const list = lists[s.id];
          const bad = s.id === "prearm" ? current : list.filter((c) => c.state === "FAIL").length;
          const warn = s.id === "prearm" ? 0 : list.filter((c) => c.state === "ATTENTION" || c.state === "STALE").length;
          const unk = s.id === "prearm" ? 0 : list.filter((c) => c.state === "UNKNOWN").length;
          return (
            <button key={s.id} type="button" aria-current={section === s.id ? "page" : undefined} onClick={() => setSection(s.id)}>
              <Icon name={s.icon} size={15} />
              <span>{s.label}</span>
              {bad ? <i className="vs__n vs__n--bad" title={`${bad} failed`}>{bad}</i> : warn ? <i className="vs__n vs__n--warn" title={`${warn} need attention or are stale`}>{warn}</i> : unk ? <i className="vs__n vs__n--unk" title={`${unk} unknown`}>{unk}</i> : null}
            </button>
          );
        })}
      </nav>

      <main className="vs__main">
        <p className="vs__intro"><i className="vs__info" aria-hidden="true">i</i><span><b>{info.label}.</b> {info.intro}</span></p>
        {section === "overview" ? <Overview d={d} lists={lists} go={setSection} /> : null}
        {section === "identity" ? <Panel title="Identity & link"><Checks list={d.identity} /><IdentityFacts card={card} d={d} /></Panel> : null}
        {section === "sensors" ? <Panel title="Sensors"><Checks list={d.sensors} /></Panel> : null}
        {section === "gps" ? (
          <div className="vs__cols">
            <Panel title="GPS receiver"><Checks list={d.gps} /></Panel>
            <Panel title="Position estimate (EKF)"><Checks list={d.ekf} /></Panel>
          </div>
        ) : null}
        {section === "compass" ? <Panel title="Compass"><Checks list={d.compass} /></Panel> : null}
        {section === "battery" ? <Panel title="Battery"><Checks list={d.battery} /></Panel> : null}
        {section === "prearm" ? <Prearm d={d} card={card} /> : null}
        {section === "failsafe" ? (
          <Panel title="Failsafes & geofence" action={<button type="button" className="vs__btn" onClick={openFleet}><Icon name="refresh" size={13} /> Re-read on the Fleet page</button>}>
            <Checks list={d.failsafe} />
          </Panel>
        ) : null}
        {section === "params" ? <Params d={d} /> : null}
        <p className="vs__foot">Updates every {TELEMETRY_POLL_MS / 1000} s (telemetry) and {HEALTH_POLL_MS / 1000} s (link health{healthLoaded ? "" : ", not loaded yet"}).</p>
      </main>
    </>
  );
}

/** "NO DATA" -> "No data": state words read as words, not codes. */
function sentence(s: string): string {
  const t = s.toLowerCase().replace(/_/g, " ");
  return t.charAt(0).toUpperCase() + t.slice(1);
}

function Fact({ k, v, tone, sub, title, mono }: { k: string; v: string; tone?: "ok" | "warn" | "bad"; sub?: string; title?: string; mono?: boolean }) {
  return (
    <div className={`vs__fact ${tone ? `vs__fact--${tone}` : ""} ${mono ? "vs__fact--mono" : ""}`} title={title}>
      <dt>{k}</dt>
      <dd>{v}{sub ? <small>{sub}</small> : null}</dd>
    </div>
  );
}

function Panel({ title, action, children }: { title: string; action?: ReactNode; children: ReactNode }) {
  return (
    <section className="vs__panel" aria-label={title}>
      <h2><span>{title}</span>{action ? <span className="vs__panelaction">{action}</span> : null}</h2>
      {children}
    </section>
  );
}

function StateChip({ s }: { s: CheckState }) {
  return <span className={`vs__st vs__st--${s.toLowerCase()}`} title={STATE_TITLE[s]}><i aria-hidden="true" />{STATE_WORD[s]}</span>;
}

/** One row per check; the row opens to show source and evidence. */
export function Checks({ list }: { list: Check[] }) {
  if (list.length === 0) return <p className="vs__muted vs__pad">Nothing reported.</p>;
  return (
    <div className="vs__checks" role="list">
      {list.map((c) => {
        const explain = c.state !== "PASS" && c.state !== "INFO";
        return (
          <details key={c.id} className={`vs__check vs__check--${c.state.toLowerCase()}`} role="listitem">
            <summary className="vs__row">
              <StateChip s={c.state} />
              <span className="vs__label">
                <b>{c.label}{c.required ? <i className="vs__req" title="Part of the readiness verdict">required</i> : null}</b>
                {explain ? <small>{c.why}</small> : null}
              </span>
              <span className="vs__val">{c.value}</span>
              <span className="vs__age">{c.age_s === null ? "" : `${c.age_s.toFixed(1)} s`}</span>
              <Icon name="chevron" size={14} />
            </summary>
            <dl className="vs__ev">
              <div><dt>Source</dt><dd>{c.source}</dd></div>
              <div><dt>Why</dt><dd>{c.why}</dd></div>
              <div><dt>State</dt><dd>{STATE_TITLE[c.state]}</dd></div>
              {(c.evidence ?? []).map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}
            </dl>
          </details>
        );
      })}
    </div>
  );
}

function Overview({ d, lists, go }: { d: Diagnostics; lists: Record<SectionId, Check[]>; go: (s: SectionId) => void }) {
  const unavailable = [...d.sensors, ...d.gps, ...d.ekf, ...d.compass, ...d.battery].filter((c) => c.state === "UNAVAILABLE");
  const current = d.prearm.filter((p) => p.when === "CURRENT").length;
  const tiles = SECTIONS.filter((s) => s.id !== "overview" && s.id !== "params");
  return (
    <>
      <section className={`vs__verdict vs__verdict--${d.readiness.replace(" ", "").toLowerCase()}`} aria-label="Readiness">
        <div className="vs__verdictmain">
          <small>Vehicle readiness</small>
          <strong>{READINESS_WORD[d.readiness] ?? d.readiness}</strong>
          <p>{d.readinessWhy}</p>
        </div>
        <ul className="vs__counts" aria-label="Required checks by state">
          {(["PASS", "FAIL", "ATTENTION", "STALE", "UNKNOWN"] as CheckState[]).map((s) => (
            <li key={s} className={d.counts[s] ? `vs__count vs__count--${s.toLowerCase()}` : "vs__count vs__zero"}>
              <b>{d.counts[s]}</b><span>{STATE_WORD[s]}</span>
            </li>
          ))}
        </ul>
        <p className="vs__scope">Aircraft-level evidence only. This is not the mission preflight (Planning) and not launch authorisation.</p>
      </section>

      <div className="vs__tiles">
        {tiles.map((s) => {
          const list = lists[s.id];
          const w: CheckState | null = s.id === "prearm" ? (current ? "FAIL" : worst(d.required.filter((c) => c.id.startsWith("prearm")))) : worst(list);
          const pass = list.filter((c) => c.state === "PASS").length;
          const counted = list.filter((c) => c.state !== "INFO" && c.state !== "UNAVAILABLE").length;
          const line = s.id === "prearm" ? (current ? `${current} current message${current > 1 ? "s" : ""}` : `${d.prearm.length} in history`) : counted ? `${pass} of ${counted} pass` : "information only";
          return (
            <button key={s.id} type="button" className={`vs__tile vs__tile--${(w ?? "info").toLowerCase()}`} onClick={() => go(s.id)}>
              <span className="vs__tilehead"><Icon name={s.icon} size={16} />{s.label}</span>
              <strong>{w ? STATE_WORD[w] : "Info"}</strong>
              <small>{line}</small>
            </button>
          );
        })}
      </div>

      <Panel title="Required checks"><Checks list={d.required} /></Panel>
      <Panel title="Not provided by the backend">
        <p className="vs__muted vs__pad">Shown as “Not available” wherever they appear. Never assumed to be fine.</p>
        <ul className="vs__unav">{unavailable.map((c) => <li key={c.id}><b>{c.label}</b><span>{c.source}</span></li>)}</ul>
      </Panel>
    </>
  );
}

function IdentityFacts({ card, d }: { card: DroneCard; d: Diagnostics }) {
  const rows: [string, string | null | undefined][] = [
    ["Autopilot", card.autopilot], ["Firmware", card.firmware_version], ["Hardware UID", card.hardware_uid], ["USB serial", card.usb_serial_number],
    ["Endpoint", card.endpoint], ["Command scope", card.command_scope ?? "none (telemetry only)"], ["Source", d.source],
  ];
  return (
    <dl className="vs__kvlist">
      {rows.map(([k, v]) => <div key={k}><dt>{k}</dt><dd className={v ? undefined : "vs__nd"}>{v || "not reported"}</dd></div>)}
    </dl>
  );
}

function Prearm({ d, card }: { d: Diagnostics; card: DroneCard }) {
  const [when, setWhen] = useState<"CURRENT" | "HISTORY" | "ALL">("ALL");
  const [sub, setSub] = useState<string>("ALL");
  const [sev, setSev] = useState<"ALL" | "WARN">("WARN");
  const subsystems = useMemo(() => ["ALL", ...Array.from(new Set(d.prearm.map((p) => p.subsystem))).sort()], [d.prearm]);
  const shown = d.prearm.filter((p) => (when === "ALL" || p.when === when) && (sub === "ALL" || p.subsystem === sub));
  const order = (p: PrearmMessage) => (p.when === "CURRENT" ? 0 : 1);
  const sorted = [...shown].sort((a, b) => order(a) - order(b));
  const armingRows = [d.required.find((c) => c.id === "prearm-bit"), d.required.find((c) => c.id === "prearm-texts")].filter((c): c is Check => Boolean(c));
  const armingCheck = d.config?.items.find((i) => i.param === "ARMING_CHECK" || i.param === "ARMING_SKIPCHK");
  return (
    <>
      <Panel title="Arming checks">
        <Checks list={[...armingRows, ...(armingCheck ? [configCheck(d.config, armingCheck)] : [])]} />
      </Panel>
      <Panel
        title="PreArm messages"
        action={
          <span className="vs__filters">
            <Seg value={when} set={setWhen} options={[["ALL", "All"], ["CURRENT", "Current"], ["HISTORY", "History"]]} label="When" />
            <label className="vs__select">Subsystem
              <select value={sub} onChange={(e) => setSub(e.target.value)}>{subsystems.map((s) => <option key={s} value={s}>{s === "ALL" ? "All" : s}</option>)}</select>
            </label>
          </span>
        }
      >
        <p className="vs__muted vs__pad">From {card.drone_id}. “Current” means the backend saw it in the last 90 seconds.</p>
        {sorted.length ? (
          <ul className="vs__msgs">
            {sorted.map((p, i) => (
              <li key={`${p.text}-${p.at}-${i}`} className={`vs__msg vs__msg--${p.when.toLowerCase()}`}>
                <span className="vs__msgwhen">{p.when === "CURRENT" ? "Current" : "History"}</span>
                <span className="vs__msgtext">{p.text}<small>{p.subsystem.toLowerCase()} · {p.severity.toLowerCase()}</small></span>
                <span className="vs__msgtime">{p.at ? fmtTime(p.at) : ""}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="vs__empty">
            {d.prearm.length ? "No message matches the filter." : `No PreArm message received from ${card.drone_id}${d.model.feed === "NO DATA" ? " (no telemetry yet)" : ""}. This is not a pass.`}
          </p>
        )}
      </Panel>
      <VehicleLog d={d} card={card} sev={sev} setSev={setSev} />
    </>
  );
}

function VehicleLog({ d, card, sev, setSev }: { d: Diagnostics; card: DroneCard; sev: "ALL" | "WARN"; setSev: (v: "ALL" | "WARN") => void }) {
  const texts = d.logTexts;
  const shown = sev === "ALL" ? texts : texts.filter((x) => x.priority <= 5);
  return (
    <Panel title="Flight-controller messages" action={<Seg value={sev} set={setSev} options={[["WARN", "Important"], ["ALL", "All"]]} label="Severity" />}>
      <p className="vs__muted vs__pad">Every message from {card.drone_id}, newest first.</p>
      {shown.length ? (
        <ul className="vs__msgs">
          {shown.map((x, i) => (
            <li key={`${x.at}-${i}`} className={`vs__msg vs__msg--p${Math.min(x.priority, 6)}`}>
              <span className="vs__msgwhen">{x.severity.toLowerCase()}</span>
              <span className="vs__msgtext">{x.text}<small>{x.kind.toLowerCase()}</small></span>
              <span className="vs__msgtime">{x.at ? fmtTime(x.at) : ""}</span>
            </li>
          ))}
        </ul>
      ) : <p className="vs__empty">No {sev === "WARN" ? "important " : ""}message received.</p>}
    </Panel>
  );
}

function Seg<T extends string>({ value, set, options, label }: { value: T; set: (v: T) => void; options: [T, string][]; label: string }) {
  return (
    <span className="vs__seg" role="group" aria-label={label}>
      {options.map(([v, t]) => <button key={v} type="button" aria-pressed={value === v} onClick={() => set(v)}>{t}</button>)}
    </span>
  );
}

function Params({ d }: { d: Diagnostics }) {
  const [filter, setFilter] = useState<"ALL" | "ISSUES">("ALL");
  if (!d.config) {
    return <Panel title="ArduPilot parameters"><p className="vs__empty">Not read on this link. The Fleet page can re-read them (a read request; it changes nothing).</p></Panel>;
  }
  const items = d.config.items.filter((i) => filter === "ALL" || i.status === "MISSING" || i.status === "DISABLED" || i.status === "MISMATCH" || d.config?.blocking.includes(i.param));
  const groups = Array.from(new Set(items.map((i) => i.group)));
  return (
    <>
      <div className="vs__toolbar">
        <span>Read {fmtTime(d.config.read_at)} · {d.config.blocking.length} blocking</span>
        <Seg value={filter} set={setFilter} options={[["ALL", "All"], ["ISSUES", "Issues only"]]} label="Filter" />
      </div>
      {groups.map((g) => (
        <Panel key={g} title={g}>
          <Checks list={items.filter((i) => i.group === g).map((i) => configCheck(d.config, i))} />
        </Panel>
      ))}
      {groups.length === 0 ? <p className="vs__empty">No parameter matches the filter.</p> : null}
      <p className="vs__foot">{d.config.note} Status words: {Object.values(CONFIG_WORD).join(" · ")}.</p>
    </>
  );
}

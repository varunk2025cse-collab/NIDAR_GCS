/**
 * Events and mission history: what happened, in the backend's own record.
 *
 * Alerts are acknowledged here (acknowledging records that an operator saw an
 * alert; it does not clear it -- an alert clears when its condition does).
 * Commands are shown with their real lifecycle state, including refusals.
 */

import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { AlertRecord, RegistryEntry } from "../api/types";
import { Chip, Empty, severityTone } from "../components/primitives";
import { Button, CommandState, ErrorNotice, Field, KV, Loading, MissionStateChip, Section, Tabs, TabPanel, Updated, fmtDuration, fmtTime, humanize } from "../components/ui";
import { sortAlerts } from "../components/widgets";
import { useAction, useQuery } from "../lib/query";
import { useConsole } from "../state/console";
import { useGcs } from "../state/store";

type Tab = "alerts" | "alertlog" | "timeline" | "commands" | "missions" | "audit";

export function HistoryWorkspace() {
  const ui = useConsole();
  const gcs = useGcs();
  const [tab, setTab] = useState<Tab>("alerts");
  useEffect(() => {
    if (ui.intent && ["alerts", "timeline", "missions"].includes(ui.intent)) {
      setTab(ui.intent as Tab);
      ui.consumeIntent();
    }
  }, [ui]);
  const registry = useQuery((signal) => api.registry(signal), []);
  const byUuid = useMemo(() => new Map<string, RegistryEntry>((registry.data ?? []).map((r) => [r.id, r])), [registry.data]);
  const droneOf = (uuid: string | null) => (uuid ? (byUuid.get(uuid)?.drone_id ?? "?") : "—");

  return (
    <div className="hist">
      <Tabs<Tab>
        value={tab}
        onChange={setTab}
        idPrefix="history"
        ariaLabel="History sections"
        tabs={[
          { id: "alerts", label: "Active alerts", count: gcs.alerts.length },
          { id: "alertlog", label: "Alert history" },
          { id: "timeline", label: "Event timeline" },
          { id: "commands", label: "Command history" },
          { id: "missions", label: "Missions", count: ui.missions.data?.length ?? null },
          { id: "audit", label: "Audit log" },
        ]}
      />
      <TabPanel<Tab> idPrefix="history" value={tab} className="hist__b">
        {tab === "alerts" ? <ActiveAlerts droneOf={droneOf} /> : null}
        {tab === "alertlog" ? <AlertLog droneOf={droneOf} /> : null}
        {tab === "timeline" ? <Timeline droneOf={droneOf} /> : null}
        {tab === "commands" ? <Commands /> : null}
        {tab === "missions" ? <Missions /> : null}
        {tab === "audit" ? <Audit droneOf={droneOf} /> : null}
      </TabPanel>
    </div>
  );
}

function ActiveAlerts({ droneOf }: { droneOf: (u: string | null) => string }) {
  const ui = useConsole();
  const q = useQuery((signal) => api.alerts("active_only=true&limit=500", signal), [], { intervalMs: 4000 });
  const ack = useAction();
  const [acking, setAcking] = useState<string | null>(null);
  const [ackAnnouncement, setAckAnnouncement] = useState("");
  const alerts = sortAlerts(q.data ?? []);
  const unacked = alerts.filter((a) => !a.acknowledged_at).length;

  return (
    <Section
      title={`Active alerts · ${unacked} unacknowledged`}
      icon="bell"
      actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />}
      flush
    >
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">{ackAnnouncement}</span>
      <ErrorNotice error={q.error ?? ack.error} compact />
      {q.loading && !q.data ? <Loading /> : null}
      {q.data && alerts.length === 0 ? <p className="muted pad">No alert is active. Alerts clear themselves when their condition resolves.</p> : null}
      <ul className="alerts alerts--big">
        {alerts.map((a) => (
          <li key={a.id} className={`al al--${severityTone(a.severity)} ${a.acknowledged_at ? "al--acked" : ""}`}>
            <span className="al__sev">{a.severity}</span>
            <div className="al__b">
              <div className="al__m">{a.message}</div>
              <div className="al__meta">
                <strong>{droneOf(a.drone_uuid)}</strong>
                <span>{humanize(a.category)}</span>
                <span>{humanize(a.code)}</span>
                <span>raised {fmtTime(a.raised_at, true)}</span>
                {a.acknowledged_at ? <span>acknowledged {fmtTime(a.acknowledged_at)}</span> : null}
              </div>
            </div>
            <div className="al__a">
              {a.acknowledged_at ? (
                <Chip tone="neutral">ACKNOWLEDGED</Chip>
              ) : (
                <Button
                  size="sm"
                  busy={ack.busy && acking === a.id}
                  disabledReason={ui.canOperate ? null : ui.roleReason}
                  onClick={async () => {
                    setAcking(a.id);
                    const acknowledged = await ack.run(() => api.acknowledgeAlert(a.id));
                    if (acknowledged) setAckAnnouncement(`Alert ${a.code} acknowledged. It remains active until its condition resolves.`);
                    q.refresh();
                  }}
                >
                  Acknowledge
                </Button>
              )}
            </div>
          </li>
        ))}
      </ul>
    </Section>
  );
}

function AlertLog({ droneOf }: { droneOf: (u: string | null) => string }) {
  const [severity, setSeverity] = useState("");
  const [text, setText] = useState("");
  const q = useQuery((signal) => api.alerts(`limit=500${severity ? `&severity=${severity}` : ""}`, signal), [severity]);
  const rows = (q.data ?? []).filter((a: AlertRecord) => !text || `${a.code} ${a.message}`.toLowerCase().includes(text.toLowerCase()));
  return (
    <Section title="Alert history" icon="history" actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />} flush>
      <div className="filters2">
        <Field label="Severity" inline>
          <select className="in in--sm" value={severity} onChange={(e) => setSeverity(e.target.value)}>
            <option value="">All</option>
            <option>EMERGENCY</option>
            <option>CRITICAL</option>
            <option>WARNING</option>
            <option>INFO</option>
          </select>
        </Field>
        <Field label="Search" inline>
          <input className="in in--sm" value={text} onChange={(e) => setText(e.target.value)} placeholder="code or message" />
        </Field>
        <span className="muted small">{rows.length} shown</span>
      </div>
      <ErrorNotice error={q.error} compact />
      <div className="tblwrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>Raised</th>
              <th>Severity</th>
              <th>Aircraft</th>
              <th>Code</th>
              <th>Message</th>
              <th>Cleared</th>
              <th>Acknowledged</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <tr key={a.id}>
                <td className="mono small">{fmtTime(a.raised_at, true)}</td>
                <td>
                  <Chip tone={severityTone(a.severity)}>{a.severity}</Chip>
                </td>
                <td>{droneOf(a.drone_uuid)}</td>
                <td className="small">{a.code}</td>
                <td>{a.message}</td>
                <td className="mono small">{a.active ? <Chip tone="warn">ACTIVE</Chip> : fmtTime(a.cleared_at)}</td>
                <td className="mono small">{fmtTime(a.acknowledged_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {q.data && rows.length === 0 ? <p className="muted pad">No alerts match.</p> : null}
      </div>
    </Section>
  );
}

function Timeline({ droneOf }: { droneOf: (u: string | null) => string }) {
  const ui = useConsole();
  const [missionId, setMissionId] = useState<string>(ui.focusMissionId ?? "");
  const [minSeverity, setMinSeverity] = useState("");
  const [text, setText] = useState("");
  const query = `limit=1000${missionId ? `&mission_id=${missionId}` : ""}${minSeverity ? `&min_severity=${minSeverity}` : ""}`;
  const q = useQuery((signal) => api.events(query, signal), [query], { intervalMs: 10000 });
  const rows = (q.data ?? []).filter((e) => !text || `${e.event_type} ${e.message}`.toLowerCase().includes(text.toLowerCase()));

  return (
    <Section title="Event timeline" icon="history" actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />} flush>
      <div className="filters2">
        <Field label="Mission" inline>
          <select className="in in--sm" value={missionId} onChange={(e) => setMissionId(e.target.value)}>
            <option value="">All missions</option>
            {(ui.missions.data ?? []).map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label="At least" inline>
          <select className="in in--sm" value={minSeverity} onChange={(e) => setMinSeverity(e.target.value)}>
            <option value="">Any severity</option>
            <option value="WARNING">Warning</option>
            <option value="CRITICAL">Critical</option>
            <option value="EMERGENCY">Emergency</option>
          </select>
        </Field>
        <Field label="Search" inline>
          <input className="in in--sm" value={text} onChange={(e) => setText(e.target.value)} placeholder="type or message" />
        </Field>
        <span className="muted small">{rows.length} events</span>
      </div>
      <ErrorNotice error={q.error} compact />
      <ol className="tline">
        {rows.map((e) => (
          <li key={e.id} className={`tline__i tline__i--${severityTone(e.severity)}`}>
            <time>{fmtTime(e.occurred_at, true)}</time>
            <Chip tone={severityTone(e.severity)}>{e.severity}</Chip>
            <div>
              <div className="tline__t">
                {humanize(e.event_type)} {e.drone_uuid ? <strong>· {droneOf(e.drone_uuid)}</strong> : null}
              </div>
              <div className="tline__m">{e.message}</div>
            </div>
          </li>
        ))}
      </ol>
      {q.data && rows.length === 0 ? <p className="muted pad">No events match.</p> : null}
    </Section>
  );
}

function Commands() {
  const gcs = useGcs();
  const ui = useConsole();
  const [drone, setDrone] = useState(ui.selectedDrone ?? gcs.fleet[0]?.drone_id ?? "");
  const [state, setState] = useState("");
  const q = useQuery(drone ? (signal) => api.droneCommands(drone, signal) : null, [drone], { intervalMs: 5000 });
  const rows = (q.data ?? []).filter((c) => !state || c.state === state);
  return (
    <Section title="Command history" icon="list" actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />} flush>
      <div className="filters2">
        <Field label="Aircraft" inline>
          <select className="in in--sm" value={drone} onChange={(e) => setDrone(e.target.value)}>
            {gcs.fleet.map((d) => (
              <option key={d.drone_id}>{d.drone_id}</option>
            ))}
          </select>
        </Field>
        <Field label="State" inline>
          <select className="in in--sm" value={state} onChange={(e) => setState(e.target.value)}>
            <option value="">Any</option>
            {["COMPLETED", "ACKNOWLEDGED", "UNKNOWN", "REJECTED", "FAILED", "TIMEOUT", "SENT_TO_AUTOPILOT"].map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </Field>
        <span className="muted small">ACKNOWLEDGED means the autopilot accepted it; only COMPLETED means compliance was observed.</span>
      </div>
      <ErrorNotice error={q.error} compact />
      <div className="tblwrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>Requested</th>
              <th>Command</th>
              <th>State</th>
              <th>Sent</th>
              <th>Acknowledged</th>
              <th>Completed</th>
              <th>Failure</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((c) => (
              <tr key={c.id}>
                <td className="mono small">{fmtTime(c.requested_at, true)}</td>
                <td>{c.command_type}</td>
                <td>
                  <CommandState state={c.state} />
                </td>
                <td className="mono small">{fmtTime(c.sent_at)}</td>
                <td className="mono small">{fmtTime(c.acknowledged_at)}</td>
                <td className="mono small">{fmtTime(c.completed_at)}</td>
                <td className="small">{c.failure_reason ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {q.data && rows.length === 0 ? (
          <p className="muted pad">No commands recorded for {drone}. Commands refused by preconditions are in the audit log.</p>
        ) : null}
      </div>
    </Section>
  );
}

function Missions() {
  const ui = useConsole();
  const list = [...(ui.missions.data ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at));
  const [selected, setSelected] = useState<string | null>(ui.focusMissionId);
  const mission = list.find((m) => m.id === selected) ?? null;
  const timeline = useQuery(selected ? (signal) => api.missionTimeline(selected, signal) : null, [selected]);

  return (
    <div className="hist__missions">
      <Section title="Missions" icon="target" actions={<Updated at={ui.missions.updatedAt} error={ui.missions.error} />} flush>
        {list.length === 0 ? (
          <Empty icon="target" title="No missions yet" />
        ) : (
          <div className="tblwrap">
            <table className="tbl tbl--click">
              <thead>
                <tr>
                  <th>Mission</th>
                  <th>State</th>
                  <th>Created</th>
                  <th>Started</th>
                  <th>Duration</th>
                </tr>
              </thead>
              <tbody>
                {list.map((m) => (
                  <tr key={m.id} className={selected === m.id ? "tbl__sel" : ""}>
                    <td>
                      <button
                        type="button"
                        className="hist__mission-select"
                        aria-pressed={selected === m.id}
                        aria-label={`Select mission ${m.name}, status ${m.state}`}
                        onClick={() => setSelected(m.id)}
                      >
                        {m.name}
                      </button>
                    </td>
                    <td>
                      <MissionStateChip state={m.state} />
                    </td>
                    <td className="mono small">{fmtTime(m.created_at, true)}</td>
                    <td className="mono small">{fmtTime(m.started_at, true)}</td>
                    <td className="small">{m.started_at ? fmtDuration(((m.ended_at ? Date.parse(m.ended_at) : Date.now()) - Date.parse(m.started_at)) / 1000) : "--"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
      <Section title={mission ? mission.name : "Mission record"} icon="history" flush>
        {mission ? (
          <div className="stack pad">
            <KV
              rows={[
                ["State", <MissionStateChip state={mission.state} />],
                ["Search altitude", mission.search_altitude_m ? `${mission.search_altitude_m} m` : "--"],
                ["Ended", fmtTime(mission.ended_at, true)],
                ["Abort reason", mission.abort_reason ?? "—"],
                ["Failure reason", mission.failure_reason ?? "—"],
              ]}
            />
            <div className="btnrow">
              <Button size="sm" icon="eye" onClick={() => ui.navigate(["DRAFT", "READY"].includes(mission.state) ? "planning" : "ops", { missionId: mission.id })}>
                Open mission
              </Button>
            </div>
            <ErrorNotice error={timeline.error} compact />
            {timeline.loading && !timeline.data ? <Loading /> : null}
            <ol className="tline">
              {(timeline.data?.events ?? []).map((e, i) => (
                <li key={i} className={`tline__i tline__i--${severityTone(e.severity)}`}>
                  <time>{fmtTime(e.occurred_at, true)}</time>
                  <Chip tone={severityTone(e.severity)}>{e.severity}</Chip>
                  <div>
                    <div className="tline__t">{humanize(e.event_type)}</div>
                    <div className="tline__m">{e.message}</div>
                  </div>
                </li>
              ))}
            </ol>
          </div>
        ) : (
          <p className="muted pad">Select a mission to see its timeline.</p>
        )}
      </Section>
    </div>
  );
}

function Audit({ droneOf }: { droneOf: (u: string | null) => string }) {
  const ui = useConsole();
  const [action, setAction] = useState("");
  const q = useQuery(ui.isAdmin ? (signal) => api.audit(`limit=500${action ? `&action=${encodeURIComponent(action)}` : ""}`, signal) : null, [action, ui.isAdmin]);
  if (!ui.isAdmin) {
    return (
      <Section title="Audit log" icon="shield">
        <Empty icon="shield" title="Administrators only">
          The audit log records every control action, including refused ones. Your role ({ui.operator?.role ?? "unknown"}) cannot
          view it.
        </Empty>
      </Section>
    );
  }
  return (
    <Section title="Audit log" icon="shield" actions={<Updated at={q.updatedAt} error={q.error} loading={q.loading} />} flush>
      <div className="filters2">
        <Field label="Action" inline>
          <input className="in in--sm" value={action} onChange={(e) => setAction(e.target.value.toUpperCase())} placeholder="e.g. HOLD_COMMAND" />
        </Field>
      </div>
      <ErrorNotice error={q.error} compact />
      <div className="tblwrap">
        <table className="tbl">
          <thead>
            <tr>
              <th>Time</th>
              <th>Operator</th>
              <th>Action</th>
              <th>Aircraft</th>
              <th>Result</th>
              <th>Reason</th>
            </tr>
          </thead>
          <tbody>
            {(q.data ?? []).map((a) => (
              <tr key={a.id}>
                <td className="mono small">{fmtTime(a.occurred_at, true)}</td>
                <td>
                  {a.operator_username ?? "—"} <span className="muted small">{a.operator_role ?? ""}</span>
                </td>
                <td className="small">{a.action}</td>
                <td>{droneOf(a.drone_uuid)}</td>
                <td>
                  <Chip tone={a.result === "SUCCESS" || a.result === "ACCEPTED" ? "ok" : a.result === "REJECTED" || a.result === "FAILED" ? "bad" : "neutral"}>{a.result}</Chip>
                </td>
                <td className="small">{a.failure_reason ?? a.acknowledgement ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {q.data && q.data.length === 0 ? <p className="muted pad">No audit entries match.</p> : null}
      </div>
    </Section>
  );
}

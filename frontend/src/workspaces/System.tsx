/**
 * Ground station health, accounts and settings.
 *
 * Every health row is a real measurement from GET /system/health. Rows the
 * blueprint asks for but nothing measures are listed as NOT IMPLEMENTED, never
 * rendered as OK.
 */

import { useState } from "react";
import { api } from "../api/client";
import type { OperatorRecord, OperatorRole } from "../api/types";
import { Chip, NotImplemented, statusTone } from "../components/primitives";
import { ExecutionUnavailableNotice } from "../components/ExecutionControls";
import { Button, ErrorNotice, Field, KV, Loading, Notice, Section, Updated, fmtDuration, fmtTime, humanize } from "../components/ui";
import { useAction, useQuery } from "../lib/query";
import { useConsole } from "../state/console";
import { toneStyle } from "./Fleet";


/** Failures first, then what we cannot tell, then healthy. */
const STATUS_ORDER = ["FAILED", "CRITICAL", "DEGRADED", "WARNING", "UNKNOWN", "OK"];

function countBy(values: string[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const v of values) out[v] = (out[v] ?? 0) + 1;
  return out;
}

/** Proper names for the backend's health component ids. */
const COMPONENT_LABEL: Record<string, string> = {
  autopilot: "Autopilots (ArduPilot)",
  // Health history recorded before 2026-11-25 uses the old id.
  px4: "Autopilots",
  mavlink: "MAVLink",
  drone_connections: "Aircraft links",
  websocket: "Console websocket",
  network_local: "Local radio network",
  storage: "Storage",
  event_bus: "Event bus",
  safety_engine: "Safety engine",
  database: "Database",
};

export function SystemWorkspace({ theme, onTheme, look, onLook }: { theme: string; onTheme: () => void; look: "deck" | "classic"; onLook: () => void }) {
  const ui = useConsole();
  const health = useQuery((signal) => api.systemHealth(signal), [], { intervalMs: 5000 });
  const calibration = useQuery((signal) => api.calibration(signal), [], { intervalMs: 30000 });
  const video = useQuery((signal) => api.videoSummary(signal), [], { intervalMs: 15000 });
  const h = health.data;

  return (
    <div className="sys">
      <Section
        className="sys__health"
        title="Ground station health"
        icon="activity"
        actions={
          <>
            {h ? <Chip tone={statusTone(h.status)}>{h.status}</Chip> : null}
            <Updated at={health.updatedAt} error={health.error} loading={health.loading} />
          </>
        }
        flush
      >
        <ErrorNotice error={health.error} compact />
        {!h ? (
          <Loading />
        ) : (
          <>
            <div className="syshead">
              <div className="syshead__main" style={toneStyle(statusTone(h.status))}>
                <span>Overall</span>
                <strong>{h.status}</strong>
              </div>
              <div className="syshead__kv">
                <span>Environment</span>
                <strong>{h.environment}</strong>
              </div>
              <div className="syshead__kv">
                <span>Uptime</span>
                <strong>{fmtDuration(h.uptime_s)}</strong>
              </div>
              <div className="syshead__kv">
                <span>Checked</span>
                <strong>{fmtTime(h.checked_at)}</strong>
              </div>
              <div className="syshead__counts">
                {Object.entries(countBy(h.components.map((c) => c.status))).map(([status, n]) => (
                  <Chip key={status} tone={statusTone(status as never)}>
                    {n} {status.replace(/_/g, " ")}
                  </Chip>
                ))}
                <Chip tone="neutral">2 NOT IMPLEMENTED</Chip>
              </div>
            </div>
            <div className="comps">
              {[...h.components]
                .sort((a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status))
                .map((c) => (
                  <div key={c.component} className="comp" style={toneStyle(statusTone(c.status))}>
                    <div className="comp__h">
                      <i />
                      <strong>{COMPONENT_LABEL[c.component] ?? humanize(c.component)}</strong>
                      <span className="comp__s">{c.status.replace(/_/g, " ")}</span>
                    </div>
                    <p>{c.detail ?? (c.status === "OK" ? "Healthy." : "No detail reported.")}</p>
                    {c.latency_ms !== null ? <span className="comp__lat mono">{c.latency_ms.toFixed(0)} ms</span> : null}
                  </div>
                ))}
              <div className="comp comp--ni">
                <div className="comp__h">
                  <i />
                  <strong>ROS 2 bridge</strong>
                  <NotImplemented why="There is no ROS 2 in this architecture; companions talk HTTP to the backend and MAVLink to the autopilot." />
                </div>
                <p>Not part of this system.</p>
              </div>
              <div className="comp comp--ni">
                <div className="comp__h">
                  <i />
                  <strong>Ground power / UPS</strong>
                  <NotImplemented why="No UPS or ground-station power telemetry is collected." />
                </div>
                <p>Needs a UPS monitor on the ground station.</p>
              </div>
            </div>
            <p className="muted small pad">A component that cannot be measured reports UNKNOWN, never OK. FAILED with no aircraft connected is expected.</p>
          </>
        )}
      </Section>

      <div className="sys__col">
        <Section title="Delivery energy model" icon="package" actions={<Updated at={calibration.updatedAt} error={calibration.error} />}>
          <ErrorNotice error={calibration.error} compact />
          <ExecutionUnavailableNotice />
          {calibration.data ? (
            calibration.data.calibrated ? (
              <KV
                rows={[
                  ["Status", <Chip tone="ok">CALIBRATED</Chip>],
                  ["Airframe", String(calibration.data.state.airframe ?? "--")],
                  ["Calibrated", `${calibration.data.state.calibrated_on ?? "--"} by ${calibration.data.state.calibrated_by ?? "--"}`],
                  ["Measured flights", String(calibration.data.state.sample_count ?? "--")],
                ]}
              />
            ) : (
              <Notice tone="warn" title="Calibration is not verified">
                Aircraft execution is currently unavailable. Calibration must follow a separately approved engineering and validation procedure. Do not initiate aircraft flight based on this notice.
              </Notice>
            )
          ) : (
            <Loading />
          )}
        </Section>

        <Section title="Video inventory" icon="camera" actions={<Updated at={video.updatedAt} error={video.error} />}>
          {video.data ? (
            <KV
              rows={[
                ["Configured", video.data.total],
                ["Enabled", video.data.enabled],
                ["Source reachable", `${video.data.reachable} / ${video.data.checked} probed`],
                ["Unreachable", video.data.unreachable.join(", ") || "none"],
              ]}
            />
          ) : (
            <ErrorNotice error={video.error} compact />
          )}
        </Section>

        <Section title="This session" icon="settings">
          <KV
            rows={[
              ["Operator", ui.operator?.username ?? "--"],
              ["Role", ui.operator?.role ?? "--"],
              ["Look", <Button size="sm" onClick={onLook}>{look === "deck" ? "Clean · switch to classic" : "Classic · switch to clean"}</Button>],
              // The clean look is always light; dark is offered only where it applies.
              ["Theme", look === "deck" ? "Light (the clean look has no dark theme)" : <Button size="sm" onClick={onTheme}>{theme === "dark" ? "Switch to light" : "Switch to dark"}</Button>],
              ["Workspace keys", "1–9 switch workspaces (outside text fields)"],
            ]}
          />
          <ChangePassword />
        </Section>
      </div>

      <Accounts />
    </div>
  );
}

function ChangePassword() {
  const [open, setOpen] = useState(false);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [repeat, setRepeat] = useState("");
  const action = useAction();
  const error = next && next.length < 12 ? "At least 12 characters." : repeat && next !== repeat ? "Passwords do not match." : null;
  if (!open) {
    return (
      <Button size="sm" variant="ghost" onClick={() => setOpen(true)}>
        Change my password
      </Button>
    );
  }
  return (
    <div className="stack">
      <Field label="Current password">
        <input className="in" type="password" autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} />
      </Field>
      <Field label="New password" error={error}>
        <input className="in" type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />
      </Field>
      <Field label="Repeat new password">
        <input className="in" type="password" autoComplete="new-password" value={repeat} onChange={(e) => setRepeat(e.target.value)} />
      </Field>
      <ErrorNotice error={action.error} />
      {action.result ? <Notice tone="ok" title="Password changed" /> : null}
      <div className="btnrow">
        <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>
          Close
        </Button>
        <Button
          size="sm"
          variant="primary"
          busy={action.busy}
          disabledReason={!current || !next || !repeat ? "Fill in all three fields." : error}
          onClick={() => void action.run(() => api.changePassword(current, next))}
        >
          Change password
        </Button>
      </div>
    </div>
  );
}

function Accounts() {
  const ui = useConsole();
  const q = useQuery(ui.isAdmin ? (signal) => api.operators(signal) : null, [ui.isAdmin]);
  const update = useAction<OperatorRecord>();
  const create = useAction<OperatorRecord>();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [fullName, setFullName] = useState("");
  const [role, setRole] = useState<OperatorRole>("VIEWER");
  const usernameError = username && !/^[A-Za-z0-9._-]{3,64}$/.test(username) ? "3–64 letters, digits, . _ -" : null;
  const passwordError = password && password.length < 12 ? "At least 12 characters." : null;

  if (!ui.isAdmin) {
    return (
      <Section className="sys__accounts" title="Operator accounts" icon="users">
        <p className="muted">Account management is restricted to administrators.</p>
      </Section>
    );
  }

  return (
    <Section className="sys__accounts" title="Operator accounts" icon="users" actions={<Updated at={q.updatedAt} error={q.error} />} flush>
      <ErrorNotice error={q.error ?? update.error} compact />
      <table className="tbl">
        <thead>
          <tr>
            <th>User</th>
            <th>Role</th>
            <th>Status</th>
            <th>Last sign-in</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {(q.data ?? []).map((o) => {
            const self = o.id === ui.operator?.id;
            return (
              <tr key={o.id}>
                <td>
                  <strong>{o.username}</strong> <span className="muted small">{o.full_name ?? ""}</span>
                </td>
                <td>
                  <select
                    className="in in--sm"
                    value={o.role}
                    disabled={self || update.busy}
                    title={self ? "You cannot change your own role" : undefined}
                    onChange={async (e) => {
                      await update.run(() => api.updateOperator(o.id, { role: e.target.value as OperatorRole }));
                      q.refresh();
                    }}
                  >
                    <option>ADMIN</option>
                    <option>OPERATOR</option>
                    <option>VIEWER</option>
                  </select>
                </td>
                <td>{o.is_active ? <Chip tone="ok">ACTIVE</Chip> : <Chip tone="unknown">DISABLED</Chip>}</td>
                <td className="mono small">{fmtTime(o.last_login_at ?? null, true)}</td>
                <td>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabledReason={self ? "You cannot disable your own account." : null}
                    onClick={async () => {
                      await update.run(() => api.updateOperator(o.id, { is_active: !o.is_active }));
                      q.refresh();
                    }}
                  >
                    {o.is_active ? "Disable" : "Enable"}
                  </Button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <div className="pad stack">
        <h4>Add an operator</h4>
        <div className="form__row">
          <Field label="Username" error={usernameError}>
            <input className="in" value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="off" />
          </Field>
          <Field label="Full name">
            <input className="in" value={fullName} onChange={(e) => setFullName(e.target.value)} />
          </Field>
        </div>
        <div className="form__row">
          <Field label="Initial password" error={passwordError}>
            <input className="in" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" />
          </Field>
          <Field label="Role">
            <select className="in" value={role} onChange={(e) => setRole(e.target.value as OperatorRole)}>
              <option value="VIEWER">VIEWER — read only</option>
              <option value="OPERATOR">OPERATOR — plan and review; execution unavailable</option>
              <option value="ADMIN">ADMIN — account and audit management; no execution authorization</option>
            </select>
          </Field>
        </div>
        <ErrorNotice error={create.error} />
        {create.result ? <Notice tone="ok" title={`Created ${create.result.username}`} /> : null}
        <div className="btnrow">
          <Button
            variant="primary"
            size="sm"
            icon="plus"
            busy={create.busy}
            disabledReason={!username || !password ? "Username and password are required." : usernameError ?? passwordError}
            onClick={async () => {
              const r = await create.run(() => api.createOperator({ username, password, full_name: fullName.trim() || null, role }));
              if (r) {
                setUsername("");
                setPassword("");
                setFullName("");
                q.refresh();
              }
            }}
          >
            Create account
          </Button>
        </div>
      </div>
    </Section>
  );
}

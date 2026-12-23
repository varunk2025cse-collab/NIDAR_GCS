/**
 * Overview: the mission picture an operator glances at between tasks.
 *
 * What is running, whether it is ready, which aircraft can fly, who needs
 * help, and what needs attention now. Each part links to the workspace where
 * the work is done; this page is not the control surface.
 *
 * The status tiles are a snapshot of what the console can see. Preflight in
 * Planning remains the authoritative launch check, and the backend re-runs it.
 */

import { api, type ApiError } from "../api/client";
import type { DeliveryCalibration, DroneCard, MapResponse, Sector } from "../api/types";
import { Heartbeat, VehicleBody } from "../components/Frame";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, Value, connectionTone, formatAge, formatClock, type Tone } from "../components/primitives";
import { Button, ErrorNotice, Loading, MissionStateChip, Section, Updated, fmtTime } from "../components/ui";
import { AlertItem, EventFeed, IdentityChip, sortAlerts } from "../components/widgets";
import { addAlertAcknowledgements, deliveryOverviewStatus, fleetOverview, sectorMetrics, survivorMetrics } from "../lib/overview";
import { attentionConditions } from "../lib/attention";
import { missionResponseLabel, telemetryLabel } from "../lib/operatorStatus";
import { problemPhrase } from "../lib/link";
import { useQuery } from "../lib/query";
import { TacticalMap } from "../map/TacticalMap";
import { ACTIVE_STATES, PLANNING_STATES, useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";
import { toneStyle } from "./Fleet";

interface Tile {
  label: string;
  value: string;
  sub: string;
  tone: Tone;
  onClick?: () => void;
  /** Clean look only: one pip per counted thing, coloured by its state. */
  pips?: { tone: Tone; title: string }[];
}

export function OverviewWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const mission = ui.focusMission;
  const calibration = useQuery((signal) => api.calibration(signal), [], { intervalMs: 30000 });
  // The fleet websocket carries alert creation/clear, but acknowledgement is
  // persisted separately and is not broadcast; this small read-only poll
  // refreshes acknowledgement timestamps while the command dashboard is open.
  const activeAlerts = useQuery((signal) => api.activeAlerts(signal), [], { intervalMs: 15000 });

  const survivorCounts = survivorMetrics(ui.mission.survivorSummary.data);
  const deliveries = ui.mission.deliveries.data ?? [];
  const activeDeliveries = deliveries.filter((d) => !["DELIVERED", "FAILED", "CANCELLED"].includes(d.state)).length;

  const live = mission ? ACTIVE_STATES.has(mission.state) : false;
  const planning = mission ? PLANNING_STATES.has(mission.state) : false;
  const elapsed =
    live && gcs.mission?.id === mission?.id && gcs.missionElapsedS !== null && gcs.missionClockAt !== null
      ? gcs.missionElapsedS + (performance.now() - gcs.missionClockAt) / 1000
      : null;
  const remaining =
    live && gcs.mission?.id === mission?.id && gcs.missionRemainingS !== null && gcs.missionClockAt !== null
      ? gcs.missionRemainingS - (performance.now() - gcs.missionClockAt) / 1000
      : null;

  const alerts = sortAlerts(addAlertAcknowledgements(gcs.alerts, activeAlerts.data));
  const urgent = alerts.filter((a) => a.severity !== "INFO");
  const critical = alerts.filter((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY").length;
  // Fleet and link conditions count as needing attention even before the
  // backend raises an alert for them (audit UX-03).
  const conditions = attentionConditions(gcs.fleet, gcs.safety, gcs.link === "OPEN");
  const map = ui.mission.map.data;
  const hasArea = Boolean(map?.search_area) || (map?.sectors.features.length ?? 0) > 0;

  // ---- status tiles: each from data the console holds ------------------------
  const fleet = fleetOverview(gcs.fleet);
  const deliveryAircraft = gcs.fleet.filter((c) => c.role === "DELIVERY");
  const coverage = sectorMetrics(ui.mission.sectors.data, ui.mission.coverage.data);
  const planParts = map
    ? [Boolean(map.search_area), map.sectors.features.length > 0, map.geofences.features.length > 0, map.launch_point?.geometry?.type === "Point"]
    : null;
  const planDone = planParts ? planParts.filter(Boolean).length : 0;
  const planMissing = planParts
    ? ["area", "sectors", "fence", "launch"].filter((_, i) => !planParts[i]).join(" · ")
    : "";
  const missionDataLabel = missionResponseLabel(ui.missions.updatedAt, Boolean(ui.missions.data), Boolean(ui.missions.error));
  const tiles: Tile[] = [
    {
      label: "Mission",
      value: mission ? mission.state : "NONE",
      sub: !mission ? "nothing planned" : live ? `T+ ${formatClock(elapsed)}` : planning ? "not launched" : "closed",
      tone: !mission ? "unknown" : live ? "info" : planning ? "neutral" : "unknown",
      onClick: () => ui.navigate(live ? "ops" : "planning"),
    },
    {
      label: "Plan",
      value: !mission || !planParts ? "--" : `${planDone}/4`,
      sub: !mission ? "no mission" : ui.mission.map.error && map ? "cached plan · refresh failed" : !planParts ? "loading" : planDone === 4 ? "area · sectors · fence · launch" : `missing: ${planMissing}`,
      tone: !mission || !planParts ? "unknown" : planDone === 4 ? "ok" : "warn",
      onClick: mission ? () => ui.navigate("planning", { missionId: mission.id }) : undefined,
      pips: mission && planParts ? ["Search area", "Sectors", "Geofence", "Launch point"].map((name, i) => ({ tone: planParts[i] ? "ok" : "warn", title: `${name}: ${planParts[i] ? "done" : "missing"}` })) : undefined,
    },
    {
      label: "Aircraft",
      value: `${fleet.connected}/${gcs.fleet.length}`,
      sub: `${fleet.degraded} degraded · ${fleet.identityUnverified} identity unverified · ${fleet.staleTelemetry} stale`,
      tone: gcs.fleet.length === 0 ? "unknown" : fleet.connected === gcs.fleet.length && fleet.identityUnverified === 0 && fleet.staleTelemetry === 0 && fleet.noTelemetry === 0 ? "ok" : fleet.connected === 0 ? "bad" : "warn",
      onClick: () => ui.navigate("fleet"),
      pips: gcs.fleet.map((c) => ({
        tone: c.connection_state === "CONNECTED" ? "ok" : c.connection_state === "DEGRADED" ? "warn" : "bad",
        title: `${c.drone_id}: ${c.connection_state}`,
      })),
    },
    {
      label: "Delivery",
      value: deliveryOverviewStatus(deliveryAircraft.length),
      sub: !calibration.data
        ? "dispatch prerequisites unknown"
        : !calibration.data.calibrated
          ? "energy model uncalibrated"
          : `${deliveryAircraft.length} configured · aircraft readiness not verified`,
      tone: deliveryAircraft.length === 0 ? "unknown" : !calibration.data?.calibrated ? "warn" : "unknown",
      onClick: () => ui.navigate("fleet"),
    },
    {
      label: "Alerts",
      value: String(gcs.alerts.length),
      sub: critical > 0
        ? `${critical} critical`
        : urgent.length > 0
          ? `${urgent.length} warning`
          : conditions.length > 0
            ? `none raised · ${conditions.length} condition${conditions.length === 1 ? "" : "s"} below`
            : "none urgent",
      // Zero alerts is only "ok" when nothing else needs attention.
      tone: critical > 0 ? "bad" : urgent.length > 0 ? "warn" : conditions.length > 0 ? "neutral" : "ok",
      onClick: () => ui.navigate("history", { intent: "alerts" }),
    },
    {
      label: "Survivors",
      value: mission && survivorCounts ? String(survivorCounts.found) : "--",
      sub: !mission ? "no mission" : !survivorCounts ? "summary unavailable" : `${survivorCounts.pendingConfirmation} pending review`,
      tone: !mission || !survivorCounts ? "unknown" : survivorCounts.pendingConfirmation > 0 ? "warn" : survivorCounts.found > 0 ? "ok" : "neutral",
      onClick: () => ui.navigate("survivors"),
    },
  ];

  return (
    <div className="ovx">
      {/* ---- mission ---------------------------------------------------- */}
      <header className={`ovx__hero ${live ? "ovx__hero--live" : ""}`}>
        {mission ? (
          <>
            <div className="ovx__title">
              <span className="eyebrow">{live ? "Active mission" : planning ? "Mission in planning" : "Last mission"}</span>
              <span className="ovx__mission-id mono">Mission {mission.id}</span>
              <div className="ovx__name">
                <h1>{mission.name}</h1>
                <MissionStateChip state={mission.state} />
              </div>
              {mission.description ? <p className="ovx__desc">{mission.description}</p> : null}
            </div>
            <div className="ovx__clock">
              <div>
                <span>Elapsed</span>
                <strong className="mono">{live ? formatClock(elapsed) : "--:--:--"}</strong>
              </div>
              <div>
                <span>Remaining</span>
                <strong className={`mono ${remaining !== null && remaining < 300 ? "t-warn" : ""}`}>{live && remaining !== null ? formatClock(remaining) : "--:--:--"}</strong>
              </div>
              <div>
                <span>{mission.started_at ? "Started" : "Start time"}</span>
                <strong>{mission.started_at ? fmtTime(mission.started_at, true) : "Not recorded"}</strong>
              </div>
            </div>
            <div className="ovx__act">
              {live ? (
                <Button variant="primary" icon="activity" onClick={() => ui.navigate("ops")}>
                  Open Live Operations
                </Button>
              ) : planning ? (
                <Button variant="primary" icon="edit" onClick={() => ui.navigate("planning", { missionId: mission.id })}>
                  Continue planning
                </Button>
              ) : (
                <Button icon="history" onClick={() => ui.navigate("history", { missionId: mission.id, intent: "missions" })}>
                  Review mission
                </Button>
              )}
              <Button icon="map" onClick={() => ui.navigate("map")}>
                Tactical map
              </Button>
              {!live && !planning ? (
                <Button icon="plus" onClick={() => ui.navigate("planning", { missionId: null, intent: "create" })} disabledReason={ui.canOperate ? null : ui.roleReason}>
                  New mission
                </Button>
              ) : null}
            </div>
            {live ? <MissionTimeBar elapsed={elapsed} remaining={remaining} /> : null}
          </>
        ) : ui.missions.loading && !ui.missions.data ? (
          <Loading label="Loading missions" />
        ) : (
          <div className="ov__nomission">
            <Icon name="target" size={30} />
            <div>
              <h1>No mission planned</h1>
              <p className="muted">Create a mission to define the search area, sectors and geofence. Aircraft status below is live whether or not a mission exists.</p>
              <ErrorNotice error={ui.missions.error} />
            </div>
            <Button variant="primary" icon="plus" onClick={() => ui.navigate("planning", { missionId: null, intent: "create" })} disabledReason={ui.canOperate ? null : ui.roleReason}>
              Create mission
            </Button>
          </div>
        )}
      </header>

      <div className="ovx__connection" role="group" aria-label="Backend, aircraft, and mission data status">
        {/* Backend and aircraft link state live in the permanent safety strip. */}
        <Chip tone={ui.missions.error ? "warn" : ui.missions.data ? "info" : "unknown"}>MISSION DATA · {missionDataLabel}</Chip>
        {gcs.backendError ? <span>REST dashboard snapshot failed; previously received fleet data may be cached.</span> : null}
      </div>

      <div className="gates ovx__tiles" role="list" aria-label="Status snapshot">
        {tiles.map((t) => {
          const body = (
            <>
              <span className="gate__l">{t.label}</span>
              <span className="gate__v">{t.value}</span>
              <span className="gate__s" title={typeof t.sub === "string" ? t.sub : undefined}>{t.sub}</span>
              {t.pips && t.pips.length > 0 ? (
                <span className="deck-only gate__pips" aria-hidden="true">
                  {t.pips.map((p, i) => (
                    <i key={i} style={toneStyle(p.tone)} title={p.title} />
                  ))}
                </span>
              ) : null}
            </>
          );
          return t.onClick ? (
            <button key={t.label} type="button" role="listitem" className="gate gate--btn" style={toneStyle(t.tone)} onClick={t.onClick}>
              {body}
            </button>
          ) : (
            <div key={t.label} role="listitem" className="gate" style={toneStyle(t.tone)}>
              {body}
            </div>
          );
        })}
      </div>

      <div className={`ovx__main ${mission ? "" : "ovx__main--nomap"}`}>
        {/* ---- map: omitted with no mission (the hero above already says so)
             so an empty box does not take half the first screen ---------- */}
        {mission ? (<Section
          className="ovx__map"
          title="Mission area"
          icon="map"
          actions={
            hasArea ? (
              <Button size="sm" variant="ghost" onClick={() => ui.navigate("map")}>
                Open tactical map
              </Button>
            ) : null
          }
          flush
        >
          {hasArea ? (
            <TacticalMap mapData={map ?? null} fleet={gcs.fleet} variant="preview" fitKey={mission?.id} />
          ) : (
            <PlanStatus map={map ?? null} loading={ui.mission.map.loading && !map} onPlan={() => ui.navigate("planning", { missionId: mission.id })} />
          )}
        </Section>) : null}

        <div className="ovx__side">
          {/* ---- aircraft ---------------------------------------------- */}
          <Section
            className="ovx__fleet"
            title="Aircraft"
            icon="drone"
            actions={
              <Button size="sm" variant="ghost" onClick={() => ui.navigate("fleet")}>
                Fleet
              </Button>
            }
          >
            {gcs.fleet.length === 0 ? (
              <FleetUnavailable />
            ) : (
              <>
                <div className="ovx__ac classic-only">
                  {gcs.fleet.map((card) => (
                    <OverviewAircraft key={card.drone_id} card={card} onSelect={(id) => ui.navigate("fleet", { droneId: id })} />
                  ))}
                </div>
                <div className="ovx__vc deck-only">
                  {gcs.fleet.map((card) => (
                    <OverviewVehicle key={card.drone_id} card={card} onSelect={(id) => ui.navigate("fleet", { droneId: id })} />
                  ))}
                </div>
              </>
            )}
          </Section>

          {/* ---- alerts ------------------------------------------------ */}
          <Section
            className="ovx__alerts"
            title="Needs attention"
            icon="alert"
            actions={
              <Button size="sm" variant="ghost" onClick={() => ui.navigate("history", { intent: "alerts" })}>
                All alerts
              </Button>
            }
            flush
          >
            {urgent.length === 0 && conditions.length === 0 ? (
              <div className="calm">
                <Icon name="check" size={16} />
                <span>No alerts are active and every enabled aircraft is linked with a verified identity.</span>
              </div>
            ) : (
              <ul className="alerts">
                {urgent.slice(0, 5).map((a) => (
                <AlertItem key={a.alert_id ?? `${a.code}-${a.drone_id}-${a.raised_at}`} alert={a} />
                ))}
                {conditions.map((c) => (
                  <li key={c.id} className={`al al--${c.severity === "CRITICAL" ? "bad" : "warn"}`}>
                    <span className="al__sev">{c.severity}</span>
                    <div className="al__b">
                      <div className="al__m">{c.title}</div>
                      <div className="al__meta">
                        {c.droneId ? <strong>{c.droneId}</strong> : null}
                        <span>{c.detail}</span>
                        <span>console condition · not a backend alert</span>
                      </div>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Section>
        </div>
      </div>

      <div className="ovx__bottom">
        <Section className="ovx__coverage" title="Search coverage" icon="target" actions={<Updated at={ui.mission.coverage.updatedAt} error={ui.mission.coverage.error} />}>
          {!mission ? <p className="muted">No mission selected.</p> : ui.mission.sectors.loading && !ui.mission.sectors.data ? <Loading label="Loading sector status" /> : !coverage ? <ErrorNotice error={ui.mission.sectors.error ?? ui.mission.coverage.error} /> : coverage.total === 0 ? <Empty icon="target" title="No sectors planned">Sector progress will appear after sectors are created.</Empty> : (
            <>
              <SectorBar sectors={ui.mission.sectors.data ?? []} />
              <div className="ovx__coverage-head">
                <strong>{coverage.hasMeasuredCoverage ? `${coverage.coveragePercent}%` : "UNKNOWN"}</strong>
                <span>{coverage.hasMeasuredCoverage ? "Measured area coverage" : "Sector status"}</span>
              </div>
              <ul className="ovx__facts">
                <li><span>Sectors</span><strong>{coverage.total}</strong></li>
                <li><span>Assigned</span><strong>{coverage.assigned}</strong></li>
                <li><span>In progress</span><strong>{coverage.inProgress}</strong></li>
                <li><span>Completed</span><strong>{coverage.completed}</strong></li>
                <li><span>Unassigned</span><strong>{coverage.unassigned}</strong></li>
                <li><span>Unknown / not started</span><strong>{coverage.unknown}</strong></li>
              </ul>
              {ui.mission.coverage.data ? <p className="muted small">{ui.mission.coverage.data.unmeasured_area_m2.toLocaleString()} m² unmeasured of {ui.mission.coverage.data.total_area_m2.toLocaleString()} m². Sector and mission-item progress do not by themselves verify ground search.</p> : <p className="muted small">Coverage measurement unavailable; no zero percentage is implied.</p>}
            </>
          )}
        </Section>

        {/* ---- survivors and aid ------------------------------------------- */}
        <Section className="ovx__surv" title="Survivor records" icon="survivor" actions={<><Updated at={ui.mission.survivorSummary.updatedAt} error={ui.mission.survivorSummary.error} /><Button size="sm" variant="ghost" onClick={() => ui.navigate("survivors")}>Review</Button></>}>
          {!mission ? (
            <p className="muted">No mission, so no survivor records.</p>
          ) : !survivorCounts ? (
            ui.mission.survivorSummary.loading ? <Loading label="Loading survivor summary" /> : <ErrorNotice error={ui.mission.survivorSummary.error} />
          ) : (
            <>
              <ul className="board">
                <BoardRow label="Found records" hint="Distinct survivor records" value={survivorCounts.found} tone="info" onClick={() => ui.navigate("survivors")} />
                <BoardRow label="Pending confirmation" hint="Detected or validating" value={survivorCounts.pendingConfirmation} tone="warn" />
                <BoardRow label="Confirmed" hint="State exactly CONFIRMED" value={survivorCounts.confirmed} tone="info" />
                <BoardRow label="Pending delivery" hint="Pending or assigned" value={survivorCounts.pendingDelivery} tone="warn" />
                <BoardRow label="Delivered" hint="Survivor state DELIVERED" value={survivorCounts.delivered} tone="ok" />
                <BoardRow label="Duplicates" hint="Duplicate survivor records" value={survivorCounts.duplicates} tone="neutral" />
                <BoardRow label="Rejected" hint="Rejected survivor records" value={survivorCounts.rejected} tone="neutral" />
              </ul>
              <p className="muted small">Counts are survivor records, not raw camera detections. {activeDeliveries} active delivery task{activeDeliveries === 1 ? "" : "s"}.</p>
            </>
          )}
          <ErrorNotice error={ui.mission.survivors.error} compact />
        </Section>

        <DeliveryReadiness aircraft={deliveryAircraft} calibration={calibration.data} loading={calibration.loading} error={calibration.error} />

        {/* ---- events ------------------------------------------------------ */}
        <Section
          className="ovx__events"
          title="Recent events"
          icon="history"
          actions={
            <Button size="sm" variant="ghost" onClick={() => ui.navigate("history", { intent: "timeline" })}>
              Timeline
            </Button>
          }
          flush
        >
          {/* Alerts have their own panel; repeating them here pushed the
              mission's own events out of view. */}
          <EventFeed
            events={gcs.events.filter((e) => !e.event_type.startsWith("ALERT_"))}
            importantOnly
            limit={10}
            emptyText="No mission events yet. Alerts are listed under Needs attention."
          />
        </Section>
      </div>
    </div>
  );
}

/** Why there are no aircraft rows: not loaded, unreachable, or truly none. */
function FleetUnavailable() {
  const gcs = useGcs();
  if (gcs.backendError) {
    return (
      <Empty icon="drone" title="Fleet unknown">
        The backend is unreachable, so the aircraft list cannot be read.
      </Empty>
    );
  }
  if (!gcs.booted) return <Loading label="Waiting for the backend" />;
  return (
    <Empty icon="drone" title="No aircraft configured">
      Aircraft come from <code>config/fleet.yaml</code>.
    </Empty>
  );
}

function BoardRow({
  label,
  hint,
  value,
  tone,
  onClick,
}: {
  label: string;
  hint: string;
  value: number;
  tone: Tone;
  onClick?: () => void;
}) {
  const body = (
    <>
      <span className="board__l">
        {label}
        <small>{hint}</small>
      </span>
      <strong className="board__v">{value}</strong>
    </>
  );
  return (
    <li className={`board__r ${value > 0 ? `board__r--${tone}` : ""}`}>
      {onClick ? (
        <button type="button" className="board__b" onClick={onClick}>
          {body}
        </button>
      ) : (
        <div className="board__b">{body}</div>
      )}
    </li>
  );
}

function OverviewAircraft({ card, onSelect }: { card: DroneCard; onSelect: (id: string) => void }) {
  const gcs = useGcs();
  const age = useLiveAge(card.drone_id);
  const statuses = [card.position_status, card.battery_status, card.gps_status, card.flight_mode_status, card.armed_status];
  const telemetryState = telemetryLabel(statuses, gcs.link === "OPEN");
  const assignment = card.sector_code ?? (card.delivery_task_id ? `Delivery task ${card.delivery_task_id.slice(0, 8)}` : "No sector/task reported");
  const hasPosition = card.latitude !== null && card.longitude !== null && card.position_status !== "NO_DATA";

  return (
    <button type="button" className="ovx__aircraft" onClick={() => onSelect(card.drone_id)} aria-label={`Open ${card.drone_id} fleet details`}>
      <div className="ovx__aircraft-head">
        <strong>{card.drone_id}</strong>
        <span>{card.role}</span>
        <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
        <IdentityChip card={card} short />
        <Chip tone={telemetryState === "TELEMETRY STALE" ? "warn" : telemetryState === "NO TELEMETRY" ? "unknown" : telemetryState === "TELEMETRY FRESH" ? "ok" : "info"}>{telemetryState}</Chip>
      </div>
      <div className="ovx__aircraft-data">
        <span>Battery <Value value={card.battery_percent} status={card.battery_status} unit="%" /> / <Value value={card.battery_voltage_v} status={card.battery_status} unit="V" digits={1} /></span>
        <span>Mode <Value value={card.flight_mode} status={card.flight_mode_status} /></span>
        <span>Armed <Value value={card.armed} status={card.armed_status} /></span>
        <span>GPS <Value value={card.gps_fix} status={card.gps_status} /> · <Value value={card.satellites} status={card.gps_status} unit="sat" /></span>
        <span>Position {hasPosition ? <><Value value={card.latitude} status={card.position_status} digits={5} />, <Value value={card.longitude} status={card.position_status} digits={5} /></> : <Value value={null} status={card.position_status} />}</span>
        <span>Assignment {assignment}</span>
        <span>Last contact {formatAge(age)}</span>
      </div>
      {card.link_problem || card.last_error || card.prearm_failures?.length ? <p className="ovx__aircraft-warning">{card.link_problem ?? card.last_error ?? card.prearm_failures?.[0]}</p> : null}
    </button>
  );
}

/** Elapsed against the mission time limit, from the backend's mission clock.
 * Without both numbers there is no bar: the limit is never guessed. */
function MissionTimeBar({ elapsed, remaining }: { elapsed: number | null; remaining: number | null }) {
  if (elapsed === null || remaining === null) {
    return <div className="deck-only ovx__tl ovx__tl--none">Mission clock not reported by the backend; no time bar is drawn.</div>;
  }
  const total = elapsed + Math.max(0, remaining);
  const pct = total > 0 ? Math.min(100, (elapsed / total) * 100) : 0;
  const tone = remaining <= 0 ? "bad" : remaining < 300 ? "warn" : "info";
  return (
    <div className={`deck-only ovx__tl ovx__tl--${tone}`} title="Elapsed time against the mission time limit reported by the backend">
      <span className="ovx__tl-k">T+ {formatClock(elapsed)}</span>
      <span className="ovx__tl-track">
        <i style={{ width: `${pct}%` }} />
      </span>
      <span className="ovx__tl-k">{remaining <= 0 ? "TIME LIMIT REACHED" : `limit ${formatClock(total)} · ${Math.round(pct)}% used`}</span>
    </div>
  );
}

/** Sectors by state as one stacked bar. Counts come straight from the sector
 * list; a state with no sectors takes no width. */
function SectorBar({ sectors }: { sectors: Sector[] }) {
  if (sectors.length === 0) return null;
  const parts: { key: string; label: string; n: number; tone: Tone }[] = [
    { key: "c", label: "Completed", n: sectors.filter((s) => s.state === "COMPLETED").length, tone: "ok" },
    { key: "p", label: "In progress", n: sectors.filter((s) => s.state === "IN_PROGRESS").length, tone: "info" },
    { key: "a", label: "Assigned", n: sectors.filter((s) => s.state === "ASSIGNED").length, tone: "neutral" },
    { key: "u", label: "Unassigned", n: sectors.filter((s) => s.state === "UNASSIGNED").length, tone: "warn" },
    { key: "b", label: "Blocked / aborted", n: sectors.filter((s) => s.state === "BLOCKED" || s.state === "ABORTED").length, tone: "bad" },
  ];
  // A state this console does not know still counts, so no sector goes missing.
  const known = parts.reduce((sum, p) => sum + p.n, 0);
  if (known < sectors.length) parts.push({ key: "o", label: "Other state", n: sectors.length - known, tone: "unknown" });
  return (
    <div className="deck-only secbar">
      <div className="secbar__track" role="img" aria-label={parts.filter((p) => p.n > 0).map((p) => `${p.n} ${p.label.toLowerCase()}`).join(", ")}>
        {parts.filter((p) => p.n > 0).map((p) => (
          <i key={p.key} style={{ ...toneStyle(p.tone), flexGrow: p.n }} title={`${p.label}: ${p.n}`} />
        ))}
      </div>
      <ul className="secbar__key">
        {parts.filter((p) => p.n > 0).map((p) => (
          <li key={p.key} style={toneStyle(p.tone)}>
            <i />
            {p.label} <b className="mono">{p.n}</b>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Clean look: a compact vehicle card, the same body as the Fleet roster. */
function OverviewVehicle({ card, onSelect }: { card: DroneCard; onSelect: (id: string) => void }) {
  const age = useLiveAge(card.drone_id);
  const linked = card.connection_state === "CONNECTED" || card.connection_state === "DEGRADED";
  const assignment = card.sector_code ? `Sector ${card.sector_code}` : card.delivery_task_id ? `Delivery ${card.delivery_task_id.slice(0, 8)}` : "No sector or task";
  const warning = problemPhrase(card) ?? card.last_error ?? card.prearm_failures?.[0] ?? null;
  return (
    <button type="button" className="ovc" style={toneStyle(connectionTone(card.connection_state))} onClick={() => onSelect(card.drone_id)} aria-label={`Open ${card.drone_id} fleet details`}>
      <div className="ovc__h">
        <span className="rc__tile"><Icon name={card.role === "DELIVERY" ? "delivery" : "scout"} size={15} /></span>
        <strong>{card.drone_id}</strong>
        <small>{card.role.toLowerCase()}</small>
        <Heartbeat card={card} age={age} />
        <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
      </div>
      {linked ? <VehicleBody card={card} /> : <p className="ovc__why">{warning ?? "No link to this aircraft."}</p>}
      <div className="ovc__f">
        <span>{assignment}</span>
        <span>{age === null ? "never heard" : formatAge(age)}</span>
      </div>
      {linked && warning ? <p className="ovc__warn">{warning}</p> : null}
    </button>
  );
}

function DeliveryReadiness({ aircraft, calibration, loading, error }: { aircraft: DroneCard[]; calibration: DeliveryCalibration | null; loading: boolean; error: ApiError | null }) {
  const ui = useConsole();
  return (
    <Section className="ovx__delivery" title="Delivery aircraft" icon="package">
      {aircraft.length === 0 ? <Empty icon="drone" title="No delivery aircraft record">No delivery-role fleet record is available from the backend.</Empty> : (
        <>
          <div className="classic-only">
            {aircraft.map((card) => (
              <DeliveryAircraftFacts key={card.drone_id} card={card} />
            ))}
          </div>
          <div className="deck-only ovx__vc">
            {aircraft.map((card) => (
              <OverviewVehicle key={card.drone_id} card={card} onSelect={(id) => ui.navigate("fleet", { droneId: id })} />
            ))}
          </div>
        </>
      )}
      <ul className="ovx__facts ovx__delivery-facts">
        <li><span>Energy model</span><strong>{loading ? "LOADING" : !calibration ? "UNKNOWN" : calibration.calibrated ? "CALIBRATED" : "UNCALIBRATED"}</strong></li>
        <li><span>Dispatch energy gate</span><strong>{calibration ? calibration.delivery_dispatch_enabled ? "ENABLED" : "BLOCKED" : "UNKNOWN"}</strong></li>
        <li><span>Payload mechanism</span><strong>NOT REPORTED</strong></li>
        <li><span>Flight readiness</span><strong>NOT VERIFIED</strong></li>
      </ul>
      <ErrorNotice error={error} compact />
    </Section>
  );
}

function DeliveryAircraftFacts({ card }: { card: DroneCard }) {
  const age = useLiveAge(card.drone_id);
  return (
    <div className="ovx__delivery-aircraft">
      <div><strong>{card.drone_id}</strong><Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip><IdentityChip card={card} short /></div>
      <ul className="ovx__facts">
        <li><span>Telemetry age</span><strong>{formatAge(age)}</strong></li>
        <li><span>Battery</span><strong><Value value={card.battery_percent} status={card.battery_status} unit="%" /> · <Value value={card.battery_voltage_v} status={card.battery_status} unit="V" digits={1} /></strong></li>
        <li><span>Flight mode / armed</span><strong><Value value={card.flight_mode} status={card.flight_mode_status} /> · <Value value={card.armed} status={card.armed_status} /></strong></li>
      </ul>
    </div>
  );
}

/** What the plan has so far, read from the mission map. Nothing is assumed. */
function PlanStatus({ map, loading, onPlan }: { map: MapResponse | null; loading: boolean; onPlan: () => void }) {
  if (loading) return <Loading label="Loading mission plan" />;
  const sectors = map?.sectors.features.length ?? 0;
  const fences = map?.geofences.features.length ?? 0;
  const launch = map?.launch_point?.geometry?.type === "Point" ? (map.launch_point.geometry.coordinates as number[]) : null;
  const rows: { label: string; done: boolean; value: string }[] = [
    { label: "Search area", done: Boolean(map?.search_area), value: map?.search_area ? "drawn" : "not drawn" },
    { label: "Search sectors", done: sectors > 0, value: sectors > 0 ? String(sectors) : "none" },
    { label: "Geofence", done: fences > 0, value: fences > 0 ? `${fences} attached` : "none" },
    {
      label: "Launch point",
      done: launch !== null,
      // Latitude first, as operators read and enter it.
      value: launch && launch.length >= 2 ? `${launch[1]!.toFixed(5)}, ${launch[0]!.toFixed(5)}` : "not set",
    },
  ];
  return (
    <div className="planstat">
      <ul className="planstat__l">
        {rows.map((r) => (
          <li key={r.label} className={r.done ? "planstat__r--done" : ""}>
            <Icon name={r.done ? "check" : "close"} size={13} />
            <span>{r.label}</span>
            <strong className={r.label === "Launch point" ? "mono" : ""}>{r.value}</strong>
          </li>
        ))}
      </ul>
      <p className="muted small">The map preview appears here once the search area is drawn.</p>
      <Button size="sm" icon="edit" onClick={onPlan}>
        Open in Planning
      </Button>
    </div>
  );
}

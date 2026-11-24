/**
 * Overview: the summary an operator glances at between tasks.
 *
 * What is running, which aircraft can fly, who needs help, and what needs
 * attention now. It deliberately does not try to be the control surface --
 * each section links to the workspace where the work is done.
 */

import { api } from "../api/client";
import type { MapResponse } from "../api/types";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, formatClock, type Tone } from "../components/primitives";
import { Button, ErrorNotice, Loading, MissionStateChip, Notice, Section, Updated, fmtTime } from "../components/ui";
import { AircraftRow, AlertItem, EventFeed, readiness, sortAlerts, survivorTone } from "../components/widgets";
import { useQuery } from "../lib/query";
import { TacticalMap } from "../map/TacticalMap";
import { ACTIVE_STATES, PLANNING_STATES, useConsole } from "../state/console";
import { useGcs } from "../state/store";

export function OverviewWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const mission = ui.focusMission;
  const calibration = useQuery((signal) => api.calibration(signal), [], { intervalMs: 30000 });

  const survivors = ui.mission.survivors.data ?? [];
  const deliveries = ui.mission.deliveries.data ?? [];
  const counted = survivors.filter((s) => !["DUPLICATE", "REJECTED", "CANCELLED"].includes(s.state));
  const unverified = counted.filter((s) => s.state === "DETECTED" || s.state === "VALIDATING").length;
  const awaiting = counted.filter((s) => ["CONFIRMED", "PENDING_DELIVERY", "ASSIGNED"].includes(s.state)).length;
  const enRoute = counted.filter((s) => s.state === "DELIVERY_IN_PROGRESS").length;
  const delivered = counted.filter((s) => s.state === "DELIVERED").length;
  const activeDeliveries = deliveries.filter((d) => !["DELIVERED", "FAILED", "CANCELLED"].includes(d.state)).length;

  const live = mission ? ACTIVE_STATES.has(mission.state) : false;
  const planning = mission ? PLANNING_STATES.has(mission.state) : false;
  const elapsed =
    live && gcs.mission?.id === mission?.id && gcs.missionElapsedS !== null && gcs.missionClockAt !== null
      ? gcs.missionElapsedS + (performance.now() - gcs.missionClockAt) / 1000
      : null;
  const remaining =
    live && gcs.missionRemainingS !== null && gcs.missionClockAt !== null
      ? gcs.missionRemainingS - (performance.now() - gcs.missionClockAt) / 1000
      : null;

  const alerts = sortAlerts(gcs.alerts);
  const urgent = alerts.filter((a) => a.severity !== "INFO");
  const map = ui.mission.map.data;
  const hasArea = Boolean(map?.search_area) || (map?.sectors.features.length ?? 0) > 0;

  return (
    <div className="ov">
      {/* ---- mission ---------------------------------------------------- */}
      <section className={`ov__mission ${live ? "ov__mission--live" : ""}`}>
        {mission ? (
          <>
            <div className="ov__mtitle">
              <span className="eyebrow">{live ? "Active mission" : planning ? "Mission in planning" : "Last mission"}</span>
              <h1>{mission.name}</h1>
              {mission.description ? <p className="muted">{mission.description}</p> : null}
            </div>
            <div className="ov__mstats">
              <div className="bigstat">
                <span>State</span>
                <MissionStateChip state={mission.state} />
              </div>
              <div className="bigstat">
                <span>Elapsed</span>
                <strong className="mono">{live ? formatClock(elapsed) : "—"}</strong>
              </div>
              <div className="bigstat">
                <span>Remaining</span>
                <strong className={`mono ${remaining !== null && remaining < 300 ? "t-warn" : ""}`}>
                  {live && remaining !== null ? formatClock(remaining) : "—"}
                </strong>
              </div>
              <div className="bigstat">
                <span>Created</span>
                <strong>{fmtTime(mission.created_at, true)}</strong>
              </div>
            </div>
            <div className="ov__mact">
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
                <Button
                  icon="plus"
                  onClick={() => ui.navigate("planning", { missionId: null, intent: "create" })}
                  disabledReason={ui.canOperate ? null : ui.roleReason}
                >
                  New mission
                </Button>
              ) : null}
            </div>
          </>
        ) : ui.missions.loading && !ui.missions.data ? (
          <Loading label="Loading missions" />
        ) : (
          <div className="ov__nomission">
            <Icon name="target" size={30} />
            <div>
              <h1>No mission planned</h1>
              <p className="muted">
                Create a mission to define the search area, sectors and geofence. Aircraft status is shown below
                and is live whether or not a mission exists.
              </p>
              <ErrorNotice error={ui.missions.error} />
            </div>
            <Button
              variant="primary"
              icon="plus"
              onClick={() => ui.navigate("planning", { missionId: null, intent: "create" })}
              disabledReason={ui.canOperate ? null : ui.roleReason}
            >
              Create mission
            </Button>
          </div>
        )}
      </section>

      {/* ---- aircraft ---------------------------------------------------- */}
      <Section
        className="ov__fleet"
        title="Aircraft readiness"
        icon="drone"
        actions={
          <Button size="sm" variant="ghost" onClick={() => ui.navigate("fleet")}>
            Fleet
          </Button>
        }
        flush
      >
        {gcs.fleet.length === 0 ? (
          <FleetUnavailable />
        ) : (
          <div className="ov__ac">
            {gcs.fleet.map((card) => {
              const r = readiness(card);
              return (
                <div key={card.drone_id} className="ov__acr">
                  <AircraftRow card={card} dense onSelect={(id) => ui.navigate("fleet", { droneId: id })} />
                  <Chip tone={r.tone} title={r.why}>{r.label}</Chip>
                </div>
              );
            })}
          </div>
        )}
      </Section>

      {/* ---- survivors and aid ------------------------------------------- */}
      <Section
        className="ov__surv"
        title="Survivors and aid"
        icon="survivor"
        actions={<Updated at={ui.mission.survivors.updatedAt} error={ui.mission.survivors.error} />}
      >
        {!mission ? (
          <p className="muted">No mission — no survivor records.</p>
        ) : (
          <>
            <ul className="board">
              <BoardRow label="Need review" hint="Unverified detections" value={unverified} tone="warn" onClick={() => ui.navigate("survivors")} />
              <BoardRow label="Awaiting aid" hint="Confirmed, no aid on the way" value={awaiting} tone={survivorTone("CONFIRMED")} />
              <BoardRow label="Aid en route" hint="Delivery in progress" value={enRoute} tone="info" />
              <BoardRow label="Delivered" hint="Confirmed by the operator" value={delivered} tone="ok" />
            </ul>
            <p className="muted small">
              {counted.length} distinct survivor{counted.length === 1 ? "" : "s"} located · {activeDeliveries} active
              deliver{activeDeliveries === 1 ? "y" : "ies"}. Duplicates and rejected detections are excluded.
            </p>
          </>
        )}
        {calibration.data && !calibration.data.calibrated ? (
          <Notice tone="warn" title="Delivery dispatch blocked" icon="package">
            The delivery energy model is UNCALIBRATED, so the backend refuses every dispatch. Fly the calibration
            profile and run <code>scripts/calibrate_energy.py</code>.
          </Notice>
        ) : null}
        <ErrorNotice error={ui.mission.survivors.error} compact />
      </Section>

      {/* ---- alerts ---------------------------------------------------- */}
      <Section
        className="ov__alerts"
        title="Needs attention"
        icon="alert"
        actions={
          <Button size="sm" variant="ghost" onClick={() => ui.navigate("history", { intent: "alerts" })}>
            All alerts
          </Button>
        }
        flush
      >
        {urgent.length === 0 ? (
          <div className="calm">
            <Icon name="check" size={16} />
            <span>No warning or critical alerts are active.</span>
          </div>
        ) : (
          <ul className="alerts">
            {urgent.slice(0, 6).map((a) => (
              <AlertItem key={`${a.code}-${a.drone_id}-${a.raised_at}`} alert={a} />
            ))}
          </ul>
        )}
      </Section>

      {/* ---- map preview ------------------------------------------------- */}
      <Section
        className="ov__map"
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
        ) : mission ? (
          <PlanStatus
            map={map ?? null}
            loading={ui.mission.map.loading && !map}
            onPlan={() => ui.navigate("planning", { missionId: mission.id })}
          />
        ) : (
          <Empty icon="map" title="No mission area">
            A map preview appears once a mission has a search area.
          </Empty>
        )}
      </Section>

      {/* ---- events ------------------------------------------------------ */}
      <Section
        className="ov__events"
        title="Recent events"
        icon="history"
        actions={
          <Button size="sm" variant="ghost" onClick={() => ui.navigate("history", { intent: "timeline" })}>
            Timeline
          </Button>
        }
        flush
      >
        {/* Alerts have their own panel beside this one; repeating them here
            pushed the mission's own events out of view. */}
        <EventFeed
          events={gcs.events.filter((e) => !e.event_type.startsWith("ALERT_"))}
          importantOnly
          limit={14}
          emptyText="No mission events yet. Alerts are listed under Needs attention."
        />
      </Section>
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

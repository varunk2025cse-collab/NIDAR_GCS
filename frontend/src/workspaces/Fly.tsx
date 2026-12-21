/**
 * Fly: the whole flight on one screen (docs/UI_BLUEPRINT.html).
 *
 * One sentence, the map, the aircraft, the survivors, and what the system
 * decided and why. Read-only except for the choice of what is selected.
 * Recall and Abort are shown where they will always be, and stay locked while
 * the backend has no execution authorisation (components/ExecutionControls).
 */
import { api } from "../api/client";
import type { DeliveryProgress, DroneCard, Survivor } from "../api/types";
import { Icon } from "../components/common/Icon";
import { ExecutionButton } from "../components/ExecutionControls";
import { NoMissionContext } from "../components/NoMissionContext";
import { Value, formatAge, formatClock } from "../components/primitives";
import { Button, MissionStateChip, fmtTime } from "../components/ui";
import { stageView } from "../lib/delivery";
import { SURVIVOR_STEPS, aircraftTask, headline, latestDecisions, plainReason, searchedPercent, survivorStep } from "../lib/fly";
import { useQuery } from "../lib/query";
import { TacticalMap } from "../map/TacticalMap";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";
import { useSectorPaths } from "./LiveOps";

export function FlyWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const mission = ui.focusMission;
  const missionId = mission?.id ?? null;
  const paths = useSectorPaths(missionId, ui.mission.sectors.data ?? []);
  const kits = useQuery(missionId ? (signal) => api.deliveryProgress(missionId, signal) : null, [missionId], { intervalMs: 3000 });
  const log = useQuery(missionId ? (signal) => api.missionDecisions(missionId, signal) : null, [missionId], { intervalMs: 5000 });

  if (!mission) {
    return (
      <NoMissionContext
        icon="activity"
        title="No mission is open"
        action={
          <Button variant="primary" icon="edit" onClick={() => ui.navigate("planning", { intent: "create" })} disabledReason={ui.canOperate ? null : ui.roleReason}>
            Go to Planning
          </Button>
        }
      >
        The flight appears here once a mission exists: the map, the aircraft, the survivors and every decision.
      </NoMissionContext>
    );
  }

  // After a failed refresh the last answer is old: not shown as current.
  const deliveries = kits.error ? null : (kits.data?.deliveries ?? null);
  const say = headline({
    mission, fleet: gcs.fleet, safety: gcs.safety, linkOpen: gcs.link === "OPEN", alerts: gcs.alerts, deliveries,
  });
  const survivors = ui.mission.survivors.data;
  const pursued = (survivors ?? [])
    .filter((s) => survivorStep(s.state) !== null)
    .sort((a, b) => a.survivor_code.localeCompare(b.survivor_code));
  const searched = searchedPercent(ui.mission.coverage.data ?? null);
  const decisions = latestDecisions(log.data?.decisions ?? []);
  const elapsed =
    gcs.mission?.id === mission.id && gcs.missionElapsedS !== null && gcs.missionClockAt !== null
      ? gcs.missionElapsedS + (performance.now() - gcs.missionClockAt) / 1000
      : null;

  return (
    <div className="fly">
      <header className={`fly__say fly--${say.tone}`}>
        <i className="fly__dot" aria-hidden="true" />
        <div className="fly__text" role="status" aria-live="polite">
          <h1>{say.title}</h1>
          <p>
            {plainReason(say.next)}
            {say.more ? <strong> {say.more} more {say.more === 1 ? "problem" : "problems"}.</strong> : null}
          </p>
        </div>
        <div className="fly__orders">
          <ExecutionButton icon="home" variant="warn">Recall</ExecutionButton>
          <ExecutionButton icon="abort" variant="danger">Abort</ExecutionButton>
          <small>Locked: flight commands are not enabled in this version.</small>
        </div>
      </header>

      <aside className="fly__col" aria-label="Aircraft">
        <h2>Aircraft</h2>
        {gcs.fleet.map((card) => (
          <AircraftCard key={card.drone_id} card={card} deliveries={deliveries} selected={ui.selectedDrone === card.drone_id} />
        ))}
        {gcs.fleet.length === 0 ? <p className="muted">No aircraft is reporting.</p> : null}
      </aside>

      <div className="fly__map">
        <TacticalMap
          mapData={ui.mission.map.data ?? null}
          fleet={gcs.fleet}
          variant="panel"
          selectedDrone={ui.selectedDrone}
          onSelectDrone={ui.selectDrone}
          selectedSurvivorId={ui.selectedSurvivorId}
          onSelectSurvivor={ui.selectSurvivor}
          fitKey={mission.id}
          waypointPaths={paths}
          emptyState={
            <div className="mapempty">
              <Icon name="map" size={22} />
              <h2>No sectors or aircraft on the map yet</h2>
              <p className="muted">Sectors appear once planned, aircraft when they report a position.</p>
            </div>
          }
        />
      </div>

      <aside className="fly__col" aria-label="Survivors">
        <h2>Survivors</h2>
        {pursued.map((s) => (
          <SurvivorCard key={s.id} survivor={s} delivery={(deliveries ?? []).find((d) => d.survivor_id === s.id) ?? null} />
        ))}
        {pursued.length === 0 ? <p className="muted">{survivors === null ? "Not known yet." : "None found so far."}</p> : null}
        <div className="fly__card">
          <div className="fly__row">
            <span>Area searched</span>
            <strong>{searched === null ? "Not measured" : `${searched}%`}</strong>
          </div>
          {searched !== null ? <div className="fly__bar"><i style={{ width: `${Math.min(100, searched)}%` }} /></div> : null}
        </div>
        <div className="fly__card">
          <div className="fly__row"><span>Mission</span><MissionStateChip state={mission.state} /></div>
          <div className="fly__row"><span>Time flying</span><strong>{elapsed === null ? "Not known" : formatClock(elapsed)}</strong></div>
        </div>
      </aside>

      <section className="fly__log" aria-label="Decisions">
        <h2>What the system decided, and why</h2>
        {log.error ? <p className="t-warn">The decisions could not be refreshed.</p> : null}
        <ol>
          {decisions.map((d) => (
            <li key={d.event_id}>
              <time>{fmtTime(d.occurred_at)}</time>
              <span>
                {d.outcome === "APPLIED" ? null : <strong>{d.outcome.replace(/_/g, " ").toLowerCase()}: </strong>}
                {plainReason(d.reason)}
              </span>
            </li>
          ))}
        </ol>
        {log.data && decisions.length === 0 ? <p className="muted">No decision has been recorded for this mission.</p> : null}
      </section>
    </div>
  );
}

function AircraftCard({ card, deliveries, selected }: { card: DroneCard; deliveries: DeliveryProgress[] | null; selected: boolean }) {
  const ui = useConsole();
  const gcs = useGcs();
  const age = useLiveAge(card.drone_id);
  const task = aircraftTask(card, deliveries, gcs.link === "OPEN");
  return (
    <div className={`fly__card fly--${task.tone} ${selected ? "fly__card--sel" : ""}`}>
      <button type="button" className="fly__pick" aria-pressed={selected} onClick={() => ui.selectDrone(card.drone_id)}>
        <span className="fly__row">
          <strong>{card.drone_id} <small>{card.role === "DELIVERY" ? "Delivery" : "Scout"}</small></strong>
          <Value value={card.battery_percent} status={card.battery_status} unit="%" />
        </span>
        <span className="fly__state">{task.text}</span>
      </button>
      {selected ? (
        <div className="fly__more">
          <div className="fly__row"><span>Last heard</span><span>{formatAge(age)}</span></div>
          <div className="fly__row"><span>Height</span><Value value={card.altitude_relative_m} status={card.position_status} unit="m" digits={1} /></div>
          <div className="fly__row"><span>Speed</span><Value value={card.ground_speed_mps} status={card.speed_status} unit="m/s" digits={1} /></div>
          <div className="fly__row"><span>Mode</span><Value value={card.flight_mode} status={card.flight_mode_status} /></div>
          <div className="fly__row"><span>GPS</span><Value value={card.gps_fix} status={card.gps_status} /></div>
          <div className="btnrow">
            <Button size="sm" onClick={() => ui.navigate("fleet", { droneId: card.drone_id })}>All data</Button>
            <Button size="sm" icon="camera" onClick={() => ui.navigate("cameras", { droneId: card.drone_id })}>Cameras</Button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function SurvivorCard({ survivor: s, delivery }: { survivor: Survivor; delivery: DeliveryProgress | null }) {
  const ui = useConsole();
  const step = survivorStep(s.state) ?? 0;
  const stage = delivery && s.state !== "DELIVERED" ? stageView(delivery.stage) : null;
  return (
    <div className={`fly__card fly--${stage?.tone === "bad" ? "warn" : "neutral"} ${ui.selectedSurvivorId === s.id ? "fly__card--sel" : ""}`}>
      <button type="button" className="fly__pick" aria-pressed={ui.selectedSurvivorId === s.id} onClick={() => ui.selectSurvivor(s.id)}>
        <span className="fly__row">
          <strong>{s.survivor_code}</strong>
          <span>{SURVIVOR_STEPS[step]}</span>
        </span>
        <span className="fly__steps" role="img" aria-label={`Step ${step + 1} of ${SURVIVOR_STEPS.length}: ${SURVIVOR_STEPS[step]}`}>
          {SURVIVOR_STEPS.map((name, i) => <i key={name} className={i <= step ? "on" : ""} title={name} />)}
        </span>
        {step === 0 ? <span className="fly__sub">Not confirmed yet</span> : null}
        {stage ? <span className="fly__state">{delivery?.drone_id ? `${delivery.drone_id}: ` : ""}{stage.label.toLowerCase()}</span> : null}
        <span className="fly__sub">
          {s.location_accuracy_m === null ? "Position accuracy unknown" : `Position within about ${Math.round(s.location_accuracy_m)} m`}
        </span>
      </button>
      {ui.selectedSurvivorId === s.id ? (
        <div className="fly__more">
          <Button size="sm" onClick={() => ui.navigate("survivors", { survivorId: s.id })}>Show the evidence</Button>
        </div>
      ) : null}
    </div>
  );
}

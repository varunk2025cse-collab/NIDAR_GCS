/**
 * Tactical map: the map as the primary surface, with a drawer for whatever
 * the operator has selected. Live, stale, last-known and missing positions
 * are visually distinct here and in the drawer.
 */

import { useState } from "react";
import type { DroneCard, StaleDrone } from "../api/types";
import { Icon, roleIcon } from "../components/common/Icon";
import { Chip, Value, connectionTone, formatAge } from "../components/primitives";
import { Button, KV, Tabs, fmtTime } from "../components/ui";
import { EventFeed, SurvivorChip } from "../components/widgets";
import { MapLegend, TacticalMap } from "../map/TacticalMap";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";

type DrawerTab = "aircraft" | "survivors" | "events";

export function MapWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const [tab, setTab] = useState<DrawerTab>("aircraft");
  const [open, setOpen] = useState(true);
  const map = ui.mission.map.data;
  const survivors = (ui.mission.survivors.data ?? []).filter((s) => !["DUPLICATE", "REJECTED", "CANCELLED"].includes(s.state));
  const stale = new Map<string, StaleDrone>((map?.drones.stale_drones ?? []).map((s) => [s.drone_id, s]));

  return (
    <div className="mapws">
      <TacticalMap
        mapData={map ?? null}
        fleet={gcs.fleet}
        selectedDrone={ui.selectedDrone}
        onSelectDrone={(id) => {
          ui.selectDrone(id);
          setTab("aircraft");
          setOpen(true);
        }}
        selectedSurvivorId={ui.selectedSurvivorId}
        onSelectSurvivor={(id) => {
          ui.selectSurvivor(id);
          setTab("survivors");
          setOpen(true);
        }}
        fitKey={ui.focusMissionId ?? "none"}
        insetRight={open ? 350 : 0}
        emptyState={
          <div className="mapempty">
            <Icon name="map" size={26} />
            <h2>{ui.focusMission ? "This mission has no search area yet" : "No mission area to display"}</h2>
            <p className="muted">
              No aircraft is reporting a position and there is no mission geometry, so there is nothing to place on
              the map. The map is not centred on an arbitrary location.
            </p>
            <Button
              variant="primary"
              icon="edit"
              onClick={() => ui.navigate("planning", ui.focusMission ? { missionId: ui.focusMission.id } : { intent: "create" })}
              disabledReason={ui.canOperate ? null : ui.roleReason}
            >
              {ui.focusMission ? "Draw search area" : "Create mission"}
            </Button>
          </div>
        }
      >
        <div className="mapws__legend">
          <MapLegend />
        </div>
        <aside className={`drawer ${open ? "" : "drawer--closed"}`}>
          <button type="button" className="drawer__toggle" onClick={() => setOpen((o) => !o)} title={open ? "Hide panel" : "Show panel"}>
            <Icon name="chevron" size={14} style={{ transform: open ? "none" : "rotate(180deg)" }} />
          </button>
          {open ? (
            <>
              <Tabs<DrawerTab>
                value={tab}
                onChange={setTab}
                tabs={[
                  { id: "aircraft", label: "Aircraft", count: gcs.fleet.length },
                  { id: "survivors", label: "Survivors", count: survivors.length },
                  { id: "events", label: "Events" },
                ]}
              />
              <div className="drawer__b">
                {tab === "aircraft" ? (
                  <>
                    <div className="pickrow">
                      {gcs.fleet.map((card) => (
                        <button
                          key={card.drone_id}
                          type="button"
                          className={`pick ${ui.selectedDrone === card.drone_id ? "pick--on" : ""}`}
                          onClick={() => ui.selectDrone(card.drone_id)}
                        >
                          <Icon name={roleIcon(card.role)} size={13} /> {card.drone_id}
                          <PositionDot card={card} />
                        </button>
                      ))}
                    </div>
                    {gcs.fleet
                      .filter((c) => c.drone_id === ui.selectedDrone)
                      .map((card) => (
                        <AircraftDetail key={card.drone_id} card={card} stale={stale.get(card.drone_id) ?? null} />
                      ))}
                  </>
                ) : null}
                {tab === "survivors" ? (
                  survivors.length === 0 ? (
                    <p className="muted pad">No survivor records for this mission.</p>
                  ) : (
                    <ul className="slist">
                      {survivors.map((s) => (
                        <li key={s.id}>
                          <button
                            type="button"
                            className={`slist__i ${ui.selectedSurvivorId === s.id ? "slist__i--on" : ""}`}
                            onClick={() => ui.selectSurvivor(s.id)}
                          >
                            <strong>{s.survivor_code}</strong>
                            <SurvivorChip state={s.state} />
                            <span className="slist__m">
                              conf {s.best_confidence !== null ? `${Math.round(s.best_confidence * 100)}%` : "--"} · ±
                              {s.location_accuracy_m !== null ? `${s.location_accuracy_m.toFixed(0)} m` : "?"}
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )
                ) : null}
                {tab === "survivors" && ui.selectedSurvivorId ? (
                  <Button size="sm" icon="eye" onClick={() => ui.navigate("survivors")}>
                    Review evidence
                  </Button>
                ) : null}
                {tab === "events" ? <EventFeed events={gcs.events} importantOnly limit={40} /> : null}
              </div>
            </>
          ) : null}
        </aside>
      </TacticalMap>
    </div>
  );
}

function PositionDot({ card }: { card: DroneCard }) {
  const s = card.position_status;
  return <span className={`pdot pdot--${s === "FRESH" ? "live" : s === "STALE" ? "stale" : "none"}`} title={`Position ${s}`} />;
}

function AircraftDetail({ card, stale }: { card: DroneCard; stale: StaleDrone | null }) {
  const ui = useConsole();
  const age = useLiveAge(card.drone_id);
  const positionState =
    card.position_status === "FRESH"
      ? { tone: "ok" as const, label: "LIVE POSITION" }
      : card.position_status === "STALE"
        ? { tone: "warn" as const, label: "STALE POSITION" }
        : stale?.last_known_position
          ? { tone: "unknown" as const, label: "LAST KNOWN ONLY" }
          : { tone: "unknown" as const, label: "NO POSITION" };

  return (
    <div className="stack">
      <div className="rowx">
        <Chip tone={connectionTone(card.connection_state)}>{card.connection_state}</Chip>
        <Chip tone={positionState.tone}>{positionState.label}</Chip>
        <span className="muted small">{formatAge(age)}</span>
      </div>
      <KV
        rows={[
          ["Battery", <Value value={card.battery_percent} status={card.battery_status} unit="%" />],
          ["Altitude (rel)", <Value value={card.altitude_relative_m} status={card.position_status} unit="m" digits={1} />],
          ["Ground speed", <Value value={card.ground_speed_mps} status={card.speed_status} unit="m/s" digits={1} />],
          ["Heading", <Value value={card.heading_deg} status={card.heading_status} unit="°" />],
          ["Mode", <Value value={card.flight_mode} status={card.flight_mode_status} />],
          ["Armed", <Value value={card.armed} />],
          ["GPS", <><Value value={card.gps_fix} status={card.gps_status} /> · <Value value={card.satellites} status={card.gps_status} unit="sat" /></>],
          ["Latitude", <Value value={card.latitude} status={card.position_status} digits={6} />],
          ["Longitude", <Value value={card.longitude} status={card.position_status} digits={6} />],
          ["Geofence", card.geofence_status],
          ["Sector", card.sector_code ?? "—"],
        ]}
      />
      {card.position_status === "NO_DATA" && stale?.last_known_position ? (
        <p className="note">
          Last known fix {stale.last_known_position.latitude.toFixed(6)}, {stale.last_known_position.longitude.toFixed(6)} at{" "}
          {fmtTime(stale.last_known_position.at)}. Drawn dashed on the map; the aircraft is not known to be there now.
        </p>
      ) : null}
      <Button size="sm" icon="drone" onClick={() => ui.navigate("fleet", { droneId: card.drone_id })}>
        Aircraft details & commands
      </Button>
    </div>
  );
}

/**
 * Tactical map: the map as the primary surface, with a drawer for whatever
 * the operator has selected. Live, stale, last-known and missing positions
 * are visually distinct here and in the drawer.
 */

import { useState } from "react";
import type { DroneCard, StaleDrone } from "../api/types";
import { Icon, roleIcon } from "../components/common/Icon";
import { Chip, Value, connectionTone, formatAge } from "../components/primitives";
import { Button, KV, Tabs, TabPanel, fmtTime } from "../components/ui";
import { AircraftInstruments } from "../components/Instruments";
import { EventFeed, SurvivorChip } from "../components/widgets";
import { MapLegend, TacticalMap } from "../map/TacticalMap";
import { aircraftPositionLabel, hasMissionGeometry, mapGeometryLabel } from "../lib/operatorStatus";
import { useConsole } from "../state/console";
import { useGcs, useLiveAge } from "../state/store";

type DrawerTab = "aircraft" | "survivors" | "events";

export function MapWorkspace() {
  const gcs = useGcs();
  const ui = useConsole();
  const [tab, setTab] = useState<DrawerTab>("aircraft");
  const [open, setOpen] = useState(true);
  const map = ui.mission.map.data;
  const geometryExists = hasMissionGeometry(map ?? null);
  const geometryState = mapGeometryLabel(map ?? null, ui.mission.map.loading, Boolean(ui.mission.map.error), Boolean(ui.focusMission));
  const survivors = (ui.mission.survivors.data ?? []).filter((s) => !["DUPLICATE", "REJECTED", "CANCELLED"].includes(s.state));
  const stale = new Map<string, StaleDrone>((map?.drones.stale_drones ?? []).map((s) => [s.drone_id, s]));

  return (
    <div className="mapws">
      {/* Its own row above the map: data status never covers map controls (UX-07). */}
      <div className="mapws__status" role="group" aria-label="Tactical map data status">
        <span><strong>GEOMETRY</strong>{geometryState}</span>
        <span><strong>POSITIONS</strong>{aircraftPositionLabel(gcs.fleet, gcs.link === "OPEN").replace(/^AIRCRAFT POSITIONS /, "")}</span>
      </div>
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
        insetRight={open ? 384 : 0}
        emptyState={
          <div className="mapempty">
            <Icon name="map" size={26} />
            <h2>{geometryState}</h2>
            <p className="muted">No map geometry or aircraft position is available to display. Aircraft markers are never invented.</p>
            {geometryExists || ui.mission.map.error || ui.mission.map.loading ? null : <Button
              variant="primary"
              icon="edit"
              onClick={() => ui.navigate("planning", ui.focusMission ? { missionId: ui.focusMission.id } : { intent: "create" })}
              disabledReason={ui.canOperate ? null : ui.roleReason}
            >
              {ui.focusMission ? "Draw search area" : "Create mission"}
            </Button>}
          </div>
        }
      >
        <div className="mapws__legend" data-map-obstacle="">
          <MapLegend />
        </div>
        <aside className={`drawer ${open ? "" : "drawer--closed"}`}>
          <button
            type="button"
            className="drawer__toggle"
            onClick={() => setOpen((o) => !o)}
            aria-label={open ? "Hide tactical map side panel" : "Show tactical map side panel"}
            aria-expanded={open}
            title={open ? "Hide panel" : "Show panel"}
          >
            <Icon name="chevron" size={14} style={{ transform: open ? "none" : "rotate(180deg)" }} />
          </button>
          {open ? (
            <>
              <Tabs<DrawerTab>
                value={tab}
                onChange={setTab}
                idPrefix="map-drawer"
                ariaLabel="Tactical map side panel"
                tabs={[
                  { id: "aircraft", label: "Aircraft", count: gcs.fleet.length },
                  { id: "survivors", label: "Survivors", count: survivors.length },
                  { id: "events", label: "Events" },
                ]}
              />
              <TabPanel<DrawerTab> idPrefix="map-drawer" value={tab} className="drawer__b">
                {tab === "aircraft" ? (
                  <>
                    <div className="pickrow">
                      {gcs.fleet.map((card) => (
                        <button
                          key={card.drone_id}
                          type="button"
                          className={`pick ${ui.selectedDrone === card.drone_id ? "pick--on" : ""}`}
                          aria-pressed={ui.selectedDrone === card.drone_id}
                          aria-label={`Select ${card.drone_id} aircraft details; position ${card.position_status.toLowerCase()}`}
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
                            aria-pressed={ui.selectedSurvivorId === s.id}
                            aria-label={`Review ${s.survivor_code}, status ${s.state}`}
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
              </TabPanel>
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
      <AircraftInstruments card={card} />
      <KV
        rows={[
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

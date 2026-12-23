import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, getToken, request } from "./api/client";
import type { Operator } from "./api/types";
import { Icon, type IconName } from "./components/common/Icon";
import { Login } from "./components/Login";
import { formatClock } from "./components/primitives";
import { ToastProvider, useEventToasts } from "./components/Toasts";
import { MissionStateChip } from "./components/ui";
import { readiness } from "./lib/aircraft";
import { ConsoleBar, FocusBand } from "./components/Frame";
import { backendLinkLabel, fleetTelemetryLabel } from "./lib/operatorStatus";
import { fleetCount } from "./lib/safetyStrip";
import { SafetyStrip } from "./components/SafetyStrip";
import { ACTIVE_STATES, ConsoleProvider, useConsole, type WorkspaceId } from "./state/console";
import { GcsProvider, useGcs, useTick } from "./state/store";
import { CamerasWorkspace } from "./workspaces/Cameras";
import { FlightHudWorkspace } from "./workspaces/FlightHud";
import { VehicleSetupWorkspace } from "./workspaces/VehicleSetup";
import { FlyWorkspace } from "./workspaces/Fly";
import { FleetWorkspace } from "./workspaces/Fleet";
import { HistoryWorkspace } from "./workspaces/History";
import { LiveOpsWorkspace } from "./workspaces/LiveOps";
import { MapWorkspace } from "./workspaces/MapWorkspace";
import { OverviewWorkspace } from "./workspaces/Overview";
import { PlanningWorkspace } from "./workspaces/Planning";
import { SurvivorsWorkspace } from "./workspaces/Survivors";
import { SystemWorkspace } from "./workspaces/System";

type Theme = "dark" | "light";
/** "deck": the clean light look (default). "classic": the original console, with its dark/light themes. */
type Look = "deck" | "classic";

function readLook(): Look {
  try {
    return window.localStorage.getItem("nidar.look") === "classic" ? "classic" : "deck";
  } catch {
    return "deck";
  }
}

function readTheme(): Theme {
  try {
    // Light unless this viewer chose dark before.
    return window.localStorage.getItem("nidar.theme") === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

/** `key`: the number key that opens it. */
const WORKSPACES: { id: WorkspaceId; label: string; icon: IconName; purpose: string; key: string }[] = [
  { id: "fly", label: "Fly", icon: "play", purpose: "The whole flight on one screen", key: "0" },
  { id: "hud", label: "Flight data", icon: "activity", purpose: "Instruments and telemetry of one aircraft (read-only)", key: "h" },
  { id: "setup", label: "Setup & pre-arm", icon: "shield", purpose: "Vehicle setup and pre-arm diagnostics of one aircraft (read-only)", key: "p" },
  { id: "overview", label: "Overview", icon: "home", purpose: "Mission summary and what needs attention", key: "1" },
  { id: "map", label: "Tactical", icon: "map", purpose: "Full tactical map", key: "2" },
  { id: "planning", label: "Planning", icon: "edit", purpose: "Create missions, search areas, sectors, geofences, preflight", key: "3" },
  { id: "ops", label: "Live Ops", icon: "activity", purpose: "Run the active mission: lifecycle, sectors, deliveries", key: "4" },
  { id: "fleet", label: "Fleet", icon: "drone", purpose: "Aircraft identity, link, health, commands", key: "5" },
  { id: "cameras", label: "Cameras", icon: "camera", purpose: "Live video wall", key: "6" },
  { id: "survivors", label: "Survivors", icon: "survivor", purpose: "Review detections and evidence", key: "7" },
  { id: "history", label: "Events", icon: "history", purpose: "Alerts, timelines, command history, audit", key: "8" },
  { id: "system", label: "System", icon: "settings", purpose: "Ground station health, accounts, settings", key: "9" },
];

/** Workspaces whose map runs edge to edge under floating panels. */
const BLEED = new Set<WorkspaceId>(["fly", "ops", "planning", "map"]);

/** Views that already show the selected aircraft; elsewhere a strip click opens Fleet. */
const OWN_AIRCRAFT_BAR = new Set<WorkspaceId>(["hud", "setup"]);
const SHOWS_AIRCRAFT = new Set<WorkspaceId>(["fly", "hud", "setup", "ops", "map", "fleet"]);

/**
 * One chip per configured aircraft: its readiness from the fleet card, and
 * its battery only while the aircraft is reporting. Never a guess.
 */
function AircraftStrip() {
  const gcs = useGcs();
  const ui = useConsole();
  // Configured but disabled aircraft stay visible (audit UX-04).
  const disabled = (gcs.safety?.aircraft ?? []).filter((a) => !a.enabled);
  if (gcs.fleet.length === 0 && disabled.length === 0) return null;
  return (
    <div className="acstrip" aria-label="Aircraft status">
      {gcs.fleet.map((card) => {
        const r = readiness(card);
        const batt =
          card.battery_percent !== null && card.battery_status !== "NO_DATA"
            ? `${Math.round(card.battery_percent)}%${card.battery_status === "STALE" ? " STALE" : ""}`
            : null;
        return (
          <button
            key={card.drone_id}
            type="button"
            className={`acstrip__i acstrip__i--${r.tone} ${ui.selectedDrone === card.drone_id ? "acstrip__i--sel" : ""}`}
            aria-label={`${card.drone_id} ${card.role}: ${r.label}${batt ? `, battery ${batt}` : ""}. Open fleet details.`}
            onClick={() => {
              ui.selectDrone(card.drone_id);
              if (!SHOWS_AIRCRAFT.has(ui.view)) ui.navigate("fleet");
            }}
            title={`${card.drone_id} (${card.role}) · ${r.label}: ${r.why}`}
          >
            <i className="acstrip__dot" />
            <strong>{card.drone_id}</strong>
            <span>{r.tone === "ok" && batt ? batt : r.label}</span>
          </button>
        );
      })}
      {disabled.map((a) => (
        <span
          key={a.drone_id}
          className="acstrip__i acstrip__i--off"
          title={`${a.drone_id} (${a.role}) is configured but disabled for this session: no link is attempted.`}
        >
          <i className="acstrip__dot" />
          <strong>{a.drone_id}</strong>
          <span>DISABLED</span>
        </span>
      ))}
    </div>
  );
}

function Shell({ theme, onTheme, look, onLook, onLogout }: { theme: Theme; onTheme: () => void; look: Look; onLook: () => void; onLogout: () => void }) {
  const gcs = useGcs();
  const ui = useConsole();
  const [stateAnnouncement, setStateAnnouncement] = useState("");
  const previousAnnounced = useRef<{ link: string; telemetry: string; restError: boolean } | null>(null);
  useEventToasts(gcs.events);
  useTick(1000);

  useEffect(() => {
    const current = {
      link: gcs.link,
      telemetry: fleetTelemetryLabel(gcs.fleet, gcs.link === "OPEN"),
      restError: gcs.backendError !== null,
    };
    const previous = previousAnnounced.current;
    previousAnnounced.current = current;
    if (!previous) return;
    const messages: string[] = [];
    if (previous.link !== current.link) messages.push(backendLinkLabel(current.link).toLowerCase());
    if (!previous.restError && current.restError) messages.push("REST dashboard snapshot failed; retained data may be cached.");
    if (previous.restError && !current.restError) messages.push("REST dashboard snapshot refreshed.");
    if (
      previous.telemetry !== current.telemetry &&
      /STALE|NO TELEMETRY|CACHED TELEMETRY/.test(current.telemetry)
    ) messages.push(`Fleet ${current.telemetry.toLowerCase()}`);
    else if (previous.telemetry === "TELEMETRY FRESH" && current.telemetry === "PARTIAL TELEMETRY") {
      messages.push("Fleet telemetry is partial; some fields are stale or unavailable.");
    }
    if (messages.length) setStateAnnouncement(messages.join(". "));
  }, [gcs.link, gcs.fleet, gcs.backendError]);

  // Number keys switch workspace, unless the operator is typing.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (target.closest("input, textarea, select, [contenteditable]") || target.closest(".modal"))) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const ws = WORKSPACES.find((w) => w.key === event.key);
      if (ws) {
        event.preventDefault();
        ui.navigate(ws.id);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [ui]);

  const mission = ui.focusMission;
  const live = mission ? ACTIVE_STATES.has(mission.state) : false;
  const elapsed =
    live && gcs.mission?.id === mission?.id && gcs.missionElapsedS !== null && gcs.missionClockAt !== null
      ? gcs.missionElapsedS + (performance.now() - gcs.missionClockAt) / 1000
      : null;

  const critical = gcs.alerts.filter((a) => a.severity === "CRITICAL" || a.severity === "EMERGENCY").length;
  const unverified = (ui.mission.survivors.data ?? []).filter((s) => s.state === "DETECTED" || s.state === "VALIDATING").length;

  const backendLabel = backendLinkLabel(gcs.link);
  const linkDown = gcs.link !== "OPEN";

  const now = new Date();

  return (
    <div className="shell">
      <nav className="rail" aria-label="Workspaces">
        <div className="rail__brand" title="NIDAR RescueSwarm Ground Control">
          <img src={`${import.meta.env.BASE_URL}favicon.svg`} alt="" />
        </div>
        {WORKSPACES.map((ws) => {
          const badge = ws.id === "history" && critical > 0 ? critical : ws.id === "survivors" && unverified > 0 ? unverified : null;
          return (
            <button
              key={ws.id}
              type="button"
              className={`rail__i ${ui.view === ws.id ? "rail__i--on" : ""}`}
              onClick={() => ui.navigate(ws.id)}
              title={`${ws.label} (${ws.key}) — ${ws.purpose}`}
              aria-keyshortcuts={ws.key}
              aria-current={ui.view === ws.id ? "page" : undefined}
            >
              <Icon name={ws.icon} size={18} />
              <span>{ws.label}</span>
              {badge !== null ? <b className={`rail__badge ${ws.id === "history" ? "rail__badge--bad" : ""}`}>{badge}</b> : null}
            </button>
          );
        })}
      </nav>

      <div className="main">
        <header className="top">
          <div className="top__mission">
            {mission ? (
              <>
                <button type="button" className="top__mname" onClick={() => ui.navigate(live ? "ops" : "planning")} title="Open this mission">
                  {mission.name}
                </button>
                <MissionStateChip state={mission.state} />
                {live ? (
                  <span className="top__clock" title="Mission elapsed time, from the backend's start time">
                    T+ {formatClock(elapsed)}
                  </span>
                ) : (
                  <span className="top__sub">{ui.focusMission && !live ? "not launched" : ""}</span>
                )}
              </>
            ) : (
              <span className="top__sub">No mission</span>
            )}
          </div>

          {look === "deck" ? (
            <span className="top__brand" title="NIDAR RescueSwarm Ground Control">
              RescueSwarm <small>Ground Control</small>
            </span>
          ) : (
            <AircraftStrip />
          )}

          <div className="top__right">
            <span
              className={`linkpill linkpill--${linkDown ? "bad" : "ok"}`}
              role="status"
              aria-live="polite"
              title={`Ground-station backend websocket: ${gcs.link}. Aircraft links and telemetry are reported separately.`}
            >
              <span className="dot" />
              {backendLabel}
            </span>
            {(() => {
              const count = fleetCount(gcs.safety, gcs.fleet);
              return (
                <span className="top__fleet" title={count.title} aria-label={count.title}>
                  <Icon name="drone" size={14} /> {count.text}
                </span>
              );
            })()}
            <button
              type="button"
              className={`top__alerts ${critical > 0 ? "top__alerts--bad" : ""}`}
              onClick={() => ui.navigate("history", { intent: "alerts" })}
              title="Active alerts"
            >
              <Icon name="bell" size={14} /> {gcs.alerts.length}
              {critical > 0 ? <b>{critical} critical</b> : null}
            </button>
            <span className="top__time" title="Ground station local time / UTC">
              {now.toLocaleTimeString([], { hour12: false })}
              <small>{now.toISOString().slice(11, 19)}Z</small>
            </span>
            <div className="top__who">
              <span className="top__user">
                {ui.operator?.username ?? "—"}
                <small>{ui.operator?.role ?? ""}</small>
              </span>
              <button
                type="button"
                className="iconbtn"
                onClick={onLook}
                title={look === "deck" ? "Switch to the classic console look" : "Switch to the new clean look"}
                aria-label={look === "deck" ? "Switch to the classic console look" : "Switch to the new clean look"}
              >
                <Icon name="layers" size={15} />
              </button>
              {look === "classic" ? (
                <button
                  type="button"
                  className="iconbtn"
                  onClick={onTheme}
                  title={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
                  aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
                >
                  <Icon name={theme === "dark" ? "sun" : "moon"} size={15} />
                </button>
              ) : null}
              <button type="button" className="iconbtn" onClick={onLogout} title="Sign out" aria-label="Sign out">
                <Icon name="logout" size={15} />
              </button>
            </div>
          </div>
        </header>

        {/* Flight data and Setup carry their own aircraft bar. */}
        {look === "deck" && !OWN_AIRCRAFT_BAR.has(ui.view) ? (
          <FocusBand>
            <AircraftStrip />
          </FocusBand>
        ) : null}
        <SafetyStrip />
        <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">{stateAnnouncement}</span>

        {linkDown ? (
          <div className="linkbar" role="alert">
            <Icon name="alert" size={15} />
            <strong>{backendLabel}.</strong>
            <span>Backend updates are unavailable; previously received aircraft data may remain visible and continues to age.</span>
          </div>
        ) : null}

        <main className={`ws ${BLEED.has(ui.view) ? "ws--bleed" : ""}`} key={ui.view}>
          {ui.view === "fly" ? <FlyWorkspace /> : null}
          {ui.view === "hud" ? <FlightHudWorkspace /> : null}
          {ui.view === "setup" ? <VehicleSetupWorkspace /> : null}
          {ui.view === "overview" ? <OverviewWorkspace /> : null}
          {ui.view === "map" ? <MapWorkspace /> : null}
          {ui.view === "planning" ? <PlanningWorkspace /> : null}
          {ui.view === "ops" ? <LiveOpsWorkspace /> : null}
          {ui.view === "fleet" ? <FleetWorkspace /> : null}
          {ui.view === "cameras" ? <CamerasWorkspace /> : null}
          {ui.view === "survivors" ? <SurvivorsWorkspace /> : null}
          {ui.view === "history" ? <HistoryWorkspace /> : null}
          {ui.view === "system" ? <SystemWorkspace theme={theme} onTheme={onTheme} look={look} onLook={onLook} /> : null}
        </main>
        {look === "deck" ? <ConsoleBar /> : null}
      </div>
    </div>
  );
}

export default function App() {
  const [operator, setOperator] = useState<Operator | null>(null);
  const [authenticated, setAuthenticated] = useState(() => getToken() !== null);
  const [theme, setTheme] = useState<Theme>(readTheme);
  const [look, setLook] = useState<Look>(readLook);

  // Restore identity after a reload so the header is not anonymous.
  useEffect(() => {
    if (!authenticated || operator) return;
    let cancelled = false;
    void (async () => {
      try {
        const { data } = await request<Operator>("/auth/me");
        if (!cancelled) setOperator(data);
      } catch {
        /* a 401 here returns to sign-in via gcs:unauthenticated */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [authenticated, operator]);

  useEffect(() => {
    const expired = () => {
      setOperator(null);
      setAuthenticated(false);
    };
    window.addEventListener("gcs:unauthenticated", expired);
    return () => window.removeEventListener("gcs:unauthenticated", expired);
  }, []);

  useEffect(() => {
    // The deck look is built on the light theme; the saved dark/light choice
    // is kept for the classic look.
    document.documentElement.setAttribute("data-theme", look === "deck" ? "light" : theme);
    document.documentElement.setAttribute("data-look", look);
    try {
      window.localStorage.setItem("nidar.theme", theme);
      window.localStorage.setItem("nidar.look", look);
    } catch {
      /* per-viewer convenience only */
    }
  }, [theme, look]);

  const logout = useCallback(() => {
    api.logout();
    setOperator(null);
    setAuthenticated(false);
  }, []);

  const toggleTheme = useMemo(() => () => setTheme((t) => (t === "dark" ? "light" : "dark")), []);
  const toggleLook = useMemo(() => () => setLook((l) => (l === "deck" ? "classic" : "deck")), []);

  if (!authenticated) {
    return (
      <Login
        onAuthenticated={(who) => {
          setOperator(who);
          setAuthenticated(true);
        }}
      />
    );
  }

  return (
    <GcsProvider>
      <ToastProvider>
        <ConsoleProvider operator={operator}>
          <Shell theme={theme} onTheme={toggleTheme} look={look} onLook={toggleLook} onLogout={logout} />
        </ConsoleProvider>
      </ToastProvider>
    </GcsProvider>
  );
}

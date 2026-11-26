import { useCallback, useEffect, useMemo, useState } from "react";
import { api, getToken, request } from "./api/client";
import type { Operator } from "./api/types";
import { Icon, type IconName } from "./components/common/Icon";
import { Login } from "./components/Login";
import { formatClock } from "./components/primitives";
import { ToastProvider, useEventToasts } from "./components/Toasts";
import { MissionStateChip } from "./components/ui";
import { readiness } from "./lib/aircraft";
import { ACTIVE_STATES, ConsoleProvider, useConsole, type WorkspaceId } from "./state/console";
import { GcsProvider, useGcs, useTick } from "./state/store";
import { CamerasWorkspace } from "./workspaces/Cameras";
import { FleetWorkspace } from "./workspaces/Fleet";
import { HistoryWorkspace } from "./workspaces/History";
import { LiveOpsWorkspace } from "./workspaces/LiveOps";
import { MapWorkspace } from "./workspaces/MapWorkspace";
import { OverviewWorkspace } from "./workspaces/Overview";
import { PlanningWorkspace } from "./workspaces/Planning";
import { SurvivorsWorkspace } from "./workspaces/Survivors";
import { SystemWorkspace } from "./workspaces/System";

type Theme = "dark" | "light";

function readTheme(): Theme {
  try {
    return window.localStorage.getItem("nidar.theme") === "light" ? "light" : "dark";
  } catch {
    return "dark";
  }
}

const WORKSPACES: { id: WorkspaceId; label: string; icon: IconName; purpose: string }[] = [
  { id: "overview", label: "Overview", icon: "home", purpose: "Mission summary and what needs attention" },
  { id: "map", label: "Tactical", icon: "map", purpose: "Full tactical map" },
  { id: "planning", label: "Planning", icon: "edit", purpose: "Create missions, search areas, sectors, geofences, preflight" },
  { id: "ops", label: "Live Ops", icon: "activity", purpose: "Run the active mission: lifecycle, sectors, deliveries" },
  { id: "fleet", label: "Fleet", icon: "drone", purpose: "Aircraft identity, link, health, commands" },
  { id: "cameras", label: "Cameras", icon: "camera", purpose: "Live video wall" },
  { id: "survivors", label: "Survivors", icon: "survivor", purpose: "Review detections and evidence" },
  { id: "history", label: "Events", icon: "history", purpose: "Alerts, timelines, command history, audit" },
  { id: "system", label: "System", icon: "settings", purpose: "Ground station health, accounts, settings" },
];

/** Workspaces whose map runs edge to edge under floating panels. */
const BLEED = new Set<WorkspaceId>(["ops", "planning", "map"]);

/** Views that already show the selected aircraft; elsewhere a strip click opens Fleet. */
const SHOWS_AIRCRAFT = new Set<WorkspaceId>(["ops", "map", "fleet"]);

/**
 * One chip per configured aircraft: its readiness from the fleet card, and
 * its battery only while the aircraft is reporting. Never a guess.
 */
function AircraftStrip() {
  const gcs = useGcs();
  const ui = useConsole();
  if (gcs.fleet.length === 0) return null;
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
    </div>
  );
}

function Shell({ theme, onTheme, onLogout }: { theme: Theme; onTheme: () => void; onLogout: () => void }) {
  const gcs = useGcs();
  const ui = useConsole();
  useEventToasts(gcs.events);
  useTick(1000);

  // Number keys switch workspace, unless the operator is typing.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && (target.closest("input, textarea, select, [contenteditable]") || target.closest(".modal"))) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const index = Number(event.key) - 1;
      const ws = WORKSPACES[index];
      if (Number.isInteger(index) && ws) {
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

  const linkDown = gcs.backendError !== null || gcs.link !== "OPEN";
  const linkLabel = gcs.backendError
    ? "BACKEND UNREACHABLE"
    : gcs.link === "OPEN"
      ? "GCS ONLINE"
      : gcs.link === "CONNECTING"
        ? "GCS CONNECTING"
        : "GCS RECONNECTING";

  const now = new Date();

  return (
    <div className="shell">
      <nav className="rail" aria-label="Workspaces">
        <div className="rail__brand" title="NIDAR RescueSwarm Ground Control">
          <img src={`${import.meta.env.BASE_URL}favicon.svg`} alt="" />
        </div>
        {WORKSPACES.map((ws, i) => {
          const badge = ws.id === "history" && critical > 0 ? critical : ws.id === "survivors" && unverified > 0 ? unverified : null;
          return (
            <button
              key={ws.id}
              type="button"
              className={`rail__i ${ui.view === ws.id ? "rail__i--on" : ""}`}
              onClick={() => ui.navigate(ws.id)}
              title={`${ws.label} (${i + 1}) — ${ws.purpose}`}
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

          <AircraftStrip />

          <div className="top__right">
            <span className={`linkpill linkpill--${linkDown ? "bad" : "ok"}`} title={gcs.backendError ?? `Console link to the ground-station backend (websocket ${gcs.link}). This is not an aircraft datalink.`}>
              <span className="dot" />
              {linkLabel}
            </span>
            <span className="top__fleet" title="Aircraft with a CONNECTED link / configured">
              <Icon name="drone" size={14} /> {gcs.dronesOnline}/{gcs.dronesTotal}
            </span>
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
              <button type="button" className="iconbtn" onClick={onTheme} title={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}>
                <Icon name={theme === "dark" ? "sun" : "moon"} size={15} />
              </button>
              <button type="button" className="iconbtn" onClick={onLogout} title="Sign out">
                <Icon name="logout" size={15} />
              </button>
            </div>
          </div>
        </header>

        {linkDown ? (
          <div className="linkbar" role="alert">
            <Icon name="alert" size={15} />
            <strong>{gcs.backendError ? "Ground station backend unreachable." : "Live link to the backend lost."}</strong>
            <span>Nothing on screen is live until it reconnects. Telemetry ages keep counting.</span>
          </div>
        ) : null}

        <main className={`ws ${BLEED.has(ui.view) ? "ws--bleed" : ""}`} key={ui.view}>
          {ui.view === "overview" ? <OverviewWorkspace /> : null}
          {ui.view === "map" ? <MapWorkspace /> : null}
          {ui.view === "planning" ? <PlanningWorkspace /> : null}
          {ui.view === "ops" ? <LiveOpsWorkspace /> : null}
          {ui.view === "fleet" ? <FleetWorkspace /> : null}
          {ui.view === "cameras" ? <CamerasWorkspace /> : null}
          {ui.view === "survivors" ? <SurvivorsWorkspace /> : null}
          {ui.view === "history" ? <HistoryWorkspace /> : null}
          {ui.view === "system" ? <SystemWorkspace theme={theme} onTheme={onTheme} /> : null}
        </main>
      </div>
    </div>
  );
}

export default function App() {
  const [operator, setOperator] = useState<Operator | null>(null);
  const [authenticated, setAuthenticated] = useState(() => getToken() !== null);
  const [theme, setTheme] = useState<Theme>(readTheme);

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
    document.documentElement.setAttribute("data-theme", theme);
    try {
      window.localStorage.setItem("nidar.theme", theme);
    } catch {
      /* per-viewer convenience only */
    }
  }, [theme]);

  const logout = useCallback(() => {
    api.logout();
    setOperator(null);
    setAuthenticated(false);
  }, []);

  const toggleTheme = useMemo(() => () => setTheme((t) => (t === "dark" ? "light" : "dark")), []);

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
          <Shell theme={theme} onTheme={toggleTheme} onLogout={logout} />
        </ConsoleProvider>
      </ToastProvider>
    </GcsProvider>
  );
}

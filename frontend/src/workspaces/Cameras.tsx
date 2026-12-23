/**
 * Camera wall.
 *
 * The backend publishes the camera inventory, supervises each companion
 * computer's video gateway and admits the browser to a stream with a
 * short-lived token. Video itself goes straight from the gateway to this
 * browser over WebRTC. Each tile reports one state -- NOT CONFIGURED, SOURCE
 * UNREACHABLE, CONNECTING, LIVE, STALE or PLAYBACK ERROR -- and LIVE means
 * frames decoded here, recently. A camera with no browser-playable gateway
 * says so and is never shown as a black "live" tile.
 *
 * Detection marks are drawn over a picture only from real detection records
 * that the companion computer attributed to that camera, and only while they
 * are recent. They mark where the detector saw something a moment ago, not
 * where it is in the current frame.
 */

import { useEffect, useId, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import type { Camera, RecentDetection } from "../api/types";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, NotImplemented, type Tone } from "../components/primitives";
import { Button, ErrorNotice, KV, Loading, Notice, Section, Updated, fmtTime, humanize } from "../components/ui";
import { useAction, useQuery } from "../lib/query";
import { OVERLAY_MAX_AGE_S, cameraPresence, containRect, displayState, overlayMarks, type OverlayMark } from "../lib/videoState";
import { useConsole } from "../state/console";
import { useGcs } from "../state/store";
import { useStreamPlayer, type PlayerStatus, type StreamSource } from "../video/player";

type Layout = "grid" | "focus" | "single";

/** How far back the overlay and evidence list look for detections. */
const DETECTION_WINDOW_S = 30;

export function CamerasWorkspace() {
  const ui = useConsole();
  const aircraftEnabled = useAircraftEnabled();
  const cameras = useQuery((signal) => api.cameras(signal), [], { intervalMs: 5000 });
  const detections = useQuery((signal) => api.recentDetections(DETECTION_WINDOW_S, signal), [], { intervalMs: 2000 });
  const refresh = useAction();
  const list = useMemo(() => (cameras.data ?? []).filter((c) => c.enabled), [cameras.data]);
  const [layout, setLayout] = useState<Layout>("grid");
  const [selected, setSelected] = useState<string | null>(null);
  const [statuses, setStatuses] = useState<Record<string, PlayerStatus>>({});
  const current = list.find((c) => c.camera_id === selected) ?? list[0] ?? null;
  const recent = detections.data ?? [];
  const fetchedAt = detections.updatedAt?.getTime() ?? null;

  if (cameras.loading && !cameras.data) return <Loading label="Loading camera inventory" />;
  if (cameras.error && !cameras.data) {
    return (
      <div className="ws-empty">
        <ErrorNotice error={cameras.error} />
      </div>
    );
  }
  if (list.length === 0) {
    return (
      <div className="ws-empty">
        <Empty icon="camera" title="No cameras configured">
          Cameras are declared in <code>config/cameras.yaml</code> with their companion-computer stream and the video gateway that
          serves it to browsers.
        </Empty>
      </div>
    );
  }

  const ordered = current ? [current, ...list.filter((c) => c.camera_id !== current.camera_id)] : list;
  const shown = layout === "single" ? ordered.slice(0, 1) : layout === "focus" ? ordered.slice(0, 4) : list.slice(0, 4);
  const live = list.filter((c) => statuses[c.camera_id]?.state === "PLAYING").length;
  const seen = list.filter((c) => {
    const p = cameraPresence(c, aircraftEnabled(c.drone_id)).presence;
    return p === "CONNECTED" || p === "DETECTED";
  }).length;

  return (
    <div className="cams">
      <div className="cams__bar">
        <span className="cams__title deck-only">
          <Icon name="camera" size={16} />
          Video wall
        </span>
        <div className="seg" role="group" aria-label="Layout">
          <button type="button" className={`seg__b ${layout === "grid" ? "seg__b--on" : ""}`} aria-pressed={layout === "grid"} onClick={() => setLayout("grid")}>
            2 × 2
          </button>
          <button type="button" className={`seg__b ${layout === "focus" ? "seg__b--on" : ""}`} aria-pressed={layout === "focus"} onClick={() => setLayout("focus")}>
            1 + 3
          </button>
          <button type="button" className={`seg__b ${layout === "single" ? "seg__b--on" : ""}`} aria-pressed={layout === "single"} onClick={() => setLayout("single")}>
            Single
          </button>
        </div>
        <span className="muted small">
          {list.length} configured · {seen} detected · {list.filter((c) => c.playback?.browser_playable).length} with a browser stream ·{" "}
          {live} live here
        </span>
        <span className="spacer" />
        <Updated at={cameras.updatedAt} error={cameras.error} />
        <Button
          size="sm"
          icon="refresh"
          busy={refresh.busy}
          disabledReason={ui.canOperate ? null : ui.roleReason}
          title="Re-probe every stream endpoint now"
          onClick={() => void refresh.run(() => api.refreshStreams()).then(() => cameras.refresh())}
        >
          Re-probe
        </Button>
      </div>

      <div className="cams__body">
        <div className={`wall wall--${layout}`}>
          {shown.map((camera, i) => (
            <Tile
              key={camera.camera_id}
              camera={camera}
              large={(layout === "focus" && i === 0) || layout === "single"}
              selected={current?.camera_id === camera.camera_id}
              detections={recent}
              fetchedAt={fetchedAt}
              onSelect={() => setSelected(camera.camera_id)}
              onOpenSurvivor={(id) => ui.navigate("survivors", { survivorId: id })}
              onStatus={(s) =>
                setStatuses((prev) => {
                  const p = prev[camera.camera_id];
                  return p && p.state === s.state && p.frames === s.frames && p.fps === s.fps && p.latencyMs === s.latencyMs ? prev : { ...prev, [camera.camera_id]: s };
                })
              }
            />
          ))}
          {layout === "grid"
            ? Array.from({ length: Math.max(0, 4 - shown.length) }, (_, i) => (
                <div key={`empty-${i}`} className="tile tile--empty deck-only" aria-hidden="true">
                  <span>Empty slot</span>
                  <small>No camera configured for this position</small>
                </div>
              ))
            : null}
        </div>
        {current ? (
          <CameraDetail camera={current} status={statuses[current.camera_id] ?? null} detections={recent} detectionsError={detections.error !== null} />
        ) : null}
      </div>
    </div>
  );
}

function kindLabel(kind: string): { label: string; tone: Tone } {
  if (kind === "THERMAL") return { label: "THERMAL", tone: "warn" };
  if (kind === "VISIBLE") return { label: "RGB", tone: "info" };
  return { label: kind, tone: "neutral" };
}

/** The companion computer's stream, as the backend's TCP probe last saw it. */
/** Whether the camera's aircraft is enabled this session; null when unknown. */
function useAircraftEnabled(): (droneId: string) => boolean | null {
  const gcs = useGcs();
  return (droneId: string) => {
    const a = gcs.safety?.aircraft.find((x) => x.drone_id === droneId);
    return a ? a.enabled : null;
  };
}

function sourceState(camera: Camera): { label: string; tone: Tone; why: string } {
  const st = camera.stream_status ?? {};
  if (!st.checked_at) return { label: "NOT PROBED", tone: "unknown", why: "The backend has not probed this stream yet." };
  const when = new Date(st.checked_at).toLocaleTimeString([], { hour12: false });
  return st.reachable
    ? { label: "REACHABLE", tone: "ok", why: `Port answered at ${when}. This proves the companion computer is listening, not that frames are flowing.` }
    : { label: "UNREACHABLE", tone: "bad", why: `No answer at ${when}${st.detail ? `: ${st.detail}` : ""}.` };
}

/** How the player reaches this camera: a gateway session, or a fixed endpoint. */
function useSource(camera: Camera): StreamSource | null {
  const pb = camera.playback;
  const id = camera.camera_id;
  return useMemo(() => {
    if (!pb?.browser_playable || !pb.protocol) return null;
    if (pb.session_required) {
      return {
        key: `${id}:session`,
        protocol: pb.protocol,
        resolve: async () => {
          const session = await api.cameraSession(id);
          return { url: session.url, token: session.token };
        },
      };
    }
    const url = pb.url;
    if (!url) return null;
    return { key: `${id}:${url}`, protocol: pb.protocol, resolve: async () => ({ url, token: null }) };
  }, [id, pb?.browser_playable, pb?.protocol, pb?.session_required, pb?.url]);
}

function Tile({
  camera,
  large,
  selected,
  detections,
  fetchedAt,
  onSelect,
  onOpenSurvivor,
  onStatus,
}: {
  camera: Camera;
  large: boolean;
  selected: boolean;
  detections: RecentDetection[];
  fetchedAt: number | null;
  onSelect: () => void;
  onOpenSurvivor: (survivorId: string) => void;
  onStatus: (s: PlayerStatus) => void;
}) {
  const [paused, setPaused] = useState(false);
  const selectId = useId();
  const aircraftEnabled = useAircraftEnabled();
  const [streamAnnouncement, setStreamAnnouncement] = useState("");
  const lastAnnouncedState = useRef<string | null>(null);
  const pb = camera.playback;
  const source = useSource(camera);
  const player = useStreamPlayer(source, !paused);
  const { status } = player;
  useEffect(() => onStatus(status), [status.state, status.frames, status.lastFrameAt, status.fps, status.latencyMs]); // eslint-disable-line react-hooks/exhaustive-deps
  const kind = kindLabel(camera.kind);
  const probe = sourceState(camera);
  const presence = cameraPresence(camera, aircraftEnabled(camera.drone_id));
  // A slot nothing has answered is not shown as a broken camera (UX-15).
  const slotOnly = presence.presence === "NOT_DETECTED" || presence.presence === "AIRCRAFT_DISABLED";
  const shown = displayState(camera.video_state, status);
  const showingFrames = status.state === "PLAYING" || status.state === "STALLED" || status.state === "PLAYING_UNMEASURED";
  const marks = fetchedAt === null ? [] : overlayMarks(detections, camera.camera_id, (Date.now() - fetchedAt) / 1000);

  useEffect(() => {
    if (lastAnnouncedState.current !== shown.state && ["SOURCE_UNREACHABLE", "PLAYBACK_ERROR", "STALE"].includes(shown.state)) {
      setStreamAnnouncement(`${camera.label}: ${shown.label}. ${shown.detail}`);
    }
    lastAnnouncedState.current = shown.state;
  }, [camera.label, shown.detail, shown.label, shown.state]);

  return (
    <article className={`tile ${large ? "tile--large" : ""} ${selected ? "tile--sel" : ""}`} aria-labelledby={selectId} onClick={onSelect}>
      <div className="tile__media">
        {pb?.protocol === "WEBRTC" || pb?.protocol === "HLS" ? <video ref={player.videoRef} muted playsInline autoPlay /> : null}
        {pb?.protocol === "MJPEG" && !player.mjpegFallback ? <canvas ref={player.canvasRef} /> : null}
        {pb?.protocol === "MJPEG" && player.mjpegFallback && !paused && player.activeUrl ? (
          <img ref={player.imgRef} src={player.activeUrl} alt="" onLoad={player.onImgLoad} onError={player.onImgError} style={{ visibility: status.state === "PLAYING_UNMEASURED" ? "visible" : "hidden" }} />
        ) : null}
        {showingFrames && marks.length && status.width && status.height ? (
          <DetectionOverlay marks={marks} videoWidth={status.width} videoHeight={status.height} onOpenSurvivor={onOpenSurvivor} />
        ) : null}
        {!showingFrames ? (
          <div className={`tile__ph ${slotOnly ? "tile__ph--slot" : ""}`}>
            <Icon name="camera" size={22} />
            <strong>{slotOnly ? `CONFIGURED · ${presence.label}` : shown.label}</strong>
            <span>{keepUnits(slotOnly ? presence.detail : shown.detail)}</span>
          </div>
        ) : null}
        {status.state === "STALLED" ? <div className="tile__stall">STALE · {status.detail}</div> : null}
        <TileOsd camera={camera} stateLabel={shown.label} tone={shown.tone} live={showingFrames} />
      </div>
      <div className="tile__h">
        <button
          type="button"
          id={selectId}
          className="tile__select"
          aria-pressed={selected}
          aria-label={`Select ${camera.drone_id} ${camera.label} camera for details. Stream status ${shown.label}.`}
          onClick={(event) => { event.stopPropagation(); onSelect(); }}
        >
          <strong>{camera.drone_id}</strong>
          <span className="tile__label">{camera.label}</span>
        </button>
        <Chip tone={kind.tone}>{kind.label}</Chip>
        <span className="spacer" />
        <Chip tone={shown.tone} title={shown.detail}>
          {shown.label}
        </Chip>
      </div>
      <div className="tile__f">
        <Chip tone={presence.tone} title={`${presence.detail} Probe: ${probe.why}`}>
          {presence.label}
        </Chip>
        {marks.length ? (
          <Chip tone="vi" title={`${marks.length} detection${marks.length === 1 ? "" : "s"} from this camera in the last ${OVERLAY_MAX_AGE_S} s`}>
            AI {marks.length}
          </Chip>
        ) : null}
        <span title="When the last frame arrived at this console (local clock). Streams carry no readable capture time.">
          last frame {status.lastFrameAt ? new Date(status.lastFrameAt).toLocaleTimeString([], { hour12: false }) : "--"}
        </span>
        {status.width ? (
          <span title="Decoded resolution">
            {status.width}×{status.height}
          </span>
        ) : (
          <span title="Configured resolution, not measured">{camera.resolution ?? ""}</span>
        )}
        {status.fps !== null ? <span title="Frames decoded in this console over the last second">{status.fps} fps</span> : null}
        {status.latencyMs !== null ? (
          <span title="Receiver jitter buffer + half the network round trip. An estimate of transport delay, not glass-to-glass latency.">
            ~{Math.round(status.latencyMs)} ms
          </span>
        ) : null}
        {status.attempt > 0 ? <span>retry {status.attempt}</span> : null}
        <span className="spacer" />
        {pb?.browser_playable ? (
          <button
            type="button"
            className="linkbtn"
            aria-pressed={paused}
            aria-label={`${paused ? "Resume" : "Pause"} ${camera.drone_id} stream`}
            onClick={(event) => { event.stopPropagation(); setPaused((p) => !p); }}
          >
            {paused ? "Resume" : "Pause"}
          </button>
        ) : null}
        {pb?.browser_playable && !paused ? (
          <button
            type="button"
            className="linkbtn"
            aria-label={`Reconnect ${camera.drone_id} stream`}
            onClick={(event) => { event.stopPropagation(); player.reconnect(); }}
          >
            Reconnect
          </button>
        ) : null}
      </div>
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">{streamAnnouncement}</span>
    </article>
  );
}

/**
 * On-screen display over a tile (clean look): which aircraft and camera,
 * the stream state, and that aircraft's own telemetry from the fleet feed.
 * Values the aircraft has not sent read "--"; without a link it says so.
 */
function TileOsd({ camera, stateLabel, tone, live }: { camera: Camera; stateLabel: string; tone: Tone; live: boolean }) {
  const gcs = useGcs();
  const card = gcs.fleet.find((c) => c.drone_id === camera.drone_id) ?? null;
  const linked = card ? card.connection_state === "CONNECTED" || card.connection_state === "DEGRADED" : false;
  const v = (n: number | null | undefined, st: string | undefined, d: number, unit: string) =>
    n === null || n === undefined || !Number.isFinite(n) || st === "NO_DATA" ? "--" : `${n.toFixed(d)}${unit}`;
  const bat = !card
    ? "--"
    : card.battery_percent !== null && card.battery_status !== "NO_DATA"
      ? `${Math.round(card.battery_percent)}%`
      : v(card.battery_voltage_v, card.battery_status, 1, "V");
  return (
    <div className={`osd deck-only ${live ? "osd--live" : ""}`} aria-hidden="true">
      <div className="osd__tl">
        <i className={`osd__dot osd__dot--${tone}`} />
        <b>{camera.drone_id}</b>
        <span>{camera.kind.toLowerCase()}</span>
      </div>
      <div className={`osd__tr osd__tr--${tone}`}>{stateLabel}</div>
      <div className="osd__bl">
        {card && linked ? (
          <>
            <b>{card.flight_mode && card.flight_mode_status !== "NO_DATA" ? card.flight_mode : "--"}</b>
            <span>{card.armed === null ? "ARM ?" : card.armed ? "ARMED" : "DISARMED"}</span>
          </>
        ) : (
          <b className="osd__warn">{card ? "NO LINK" : "AIRCRAFT NOT IN FLEET"}</b>
        )}
      </div>
      {card && linked ? (
        <div className="osd__br">
          <span>ALT <b>{v(card.altitude_relative_m, card.position_status, 1, "m")}</b></span>
          <span>GS <b>{v(card.ground_speed_mps, card.speed_status, 1, "m/s")}</b></span>
          <span>HDG <b>{v(card.heading_deg, card.heading_status, 0, "°")}</b></span>
          <span>BAT <b>{bat}</b></span>
          <span>GPS <b>{card.satellites === null || card.gps_status === "NO_DATA" ? "--" : `${card.gps_fix ? `${card.gps_fix.replace(/_?FIX$/, "")} ` : ""}${card.satellites}`}</b></span>
        </div>
      ) : null}
    </div>
  );
}

/** Detection marks placed over the picture itself, not over the letterbox. */
function DetectionOverlay({
  marks,
  videoWidth,
  videoHeight,
  onOpenSurvivor,
}: {
  marks: OverlayMark[];
  videoWidth: number;
  videoHeight: number;
  onOpenSurvivor: (survivorId: string) => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [box, setBox] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  useEffect(() => {
    const el = ref.current?.parentElement;
    if (!el) return;
    const measure = () => setBox({ w: el.clientWidth, h: el.clientHeight });
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const rect = containRect(box.w, box.h, videoWidth, videoHeight);
  return (
    <div ref={ref} className="tile__ai" style={{ left: rect.left, top: rect.top, width: rect.width, height: rect.height }} aria-label="Detection overlay">
      {marks.map((m) => {
        const d = m.detection;
        const label = `${Math.round(d.confidence * 100)}% · ${m.age_s.toFixed(1)} s ago`;
        const title = `${d.model_name ?? "Onboard detector"} · ${d.external_detection_id} · received ${fmtTime(d.received_at)}. Marks where the detector saw it ${m.age_s.toFixed(1)} s ago, not its position in this frame.`;
        const style =
          m.w !== null && m.h !== null
            ? { left: `${m.x * 100}%`, top: `${m.y * 100}%`, width: `${m.w * 100}%`, height: `${m.h * 100}%` }
            : { left: `${m.x * 100}%`, top: `${m.y * 100}%` };
        return (
          <button
            key={d.detection_id}
            type="button"
            className={`aimark ${m.w !== null ? "aimark--box" : "aimark--pt"}`}
            style={{ ...style, opacity: Math.max(0.35, 1 - m.age_s / OVERLAY_MAX_AGE_S) }}
            title={title}
            aria-label={d.survivor_id ? `Open survivor ${d.survivor_id}; detector confidence ${label}` : `Detection confidence ${label}; survivor record unavailable`}
            disabled={!d.survivor_id}
            onClick={(e) => {
              e.stopPropagation();
              if (d.survivor_id) onOpenSurvivor(d.survivor_id);
            }}
          >
            <span>{label}</span>
          </button>
        );
      })}
    </div>
  );
}

function CameraDetail({
  camera,
  status,
  detections,
  detectionsError,
}: {
  camera: Camera;
  status: PlayerStatus | null;
  detections: RecentDetection[];
  detectionsError: boolean;
}) {
  const ui = useConsole();
  const gcs = useGcs();
  const pb = camera.playback;
  const source = camera.stream_status;
  const gw = camera.gateway ?? null;
  const shown = displayState(camera.video_state, status ?? { state: pb?.browser_playable ? "CONNECTING" : "UNCONFIGURED", detail: null });
  const fromCamera = detections.filter((d) => d.camera_id === camera.camera_id);
  const unattributed = detections.filter((d) => d.camera_id === null && d.drone_id === camera.drone_id);
  const events = gcs.events.filter((e) => e.drone_id === camera.drone_id && /SURVIVOR|DETECTION/.test(e.event_type)).slice(0, 8);

  return (
    <Section className="cams__detail" title={camera.label} icon="camera">
      <div className="stack">
        <KV
          rows={[
            ["Aircraft", camera.drone_id],
            ["Sensor", kindLabel(camera.kind).label],
            ["Configured", `${camera.resolution ?? "?"} @ ${camera.framerate ?? "?"} fps`],
            ["State", <Chip tone={shown.tone} title={shown.detail}>{shown.label}</Chip>],
            ["Why", <span className="small">{keepUnits(shown.detail)}</span>],
          ]}
        />

        <h4>Source stream (companion computer)</h4>
        <KV
          rows={[
            ["Protocol", camera.protocol],
            ["URL", <code className="wrap">{camera.stream_url}</code>],
            ["Reachability (backend TCP probe)", <Chip tone={source.reachable ? "ok" : source.checked_at ? "bad" : "unknown"}>{source.reachable ? "REACHABLE" : source.checked_at ? "UNREACHABLE" : "NOT PROBED"}</Chip>],
            ["Probed", fmtTime(source.checked_at ?? null)],
          ]}
        />
        <p className="muted small">A reachable port proves the companion computer is listening, not that frames are flowing.</p>

        <h4>Video gateway</h4>
        {gw ? (
          <>
            <KV
              rows={[
                ["Gateway", <span className="mono">{gw.gateway_id} · /{gw.path}</span>],
                ["Status API", gw.poll ? <Chip tone={gw.poll === "OK" ? "ok" : gw.poll === "PATH_NOT_FOUND" ? "warn" : "bad"}>{humanize(gw.poll)}</Chip> : <Chip tone="unknown">NOT POLLED</Chip>],
                ["Polled", gw.polled_at ? `${fmtTime(gw.polled_at)}${gw.api_latency_ms ? ` · ${gw.api_latency_ms} ms` : ""}` : "--"],
                ["Publisher", gw.online === null || gw.online === undefined ? "--" : gw.online ? `online${gw.source_type ? ` (${gw.source_type})` : ""}` : "offline"],
                ["Video track", gw.video_codec ? `${gw.video_codec}${gw.width ? ` ${gw.width}×${gw.height}` : ""}` : "--"],
                ["Inbound", gw.bitrate_kbps !== null && gw.bitrate_kbps !== undefined ? `${Math.round(gw.bitrate_kbps)} kbit/s` : "--"],
                ["Last media at gateway", gw.last_media_at ? fmtTime(gw.last_media_at) : "--"],
                ["Frames in error", gw.frames_in_error ?? "--"],
                ["Readers", gw.readers ?? "--"],
                ["Frame rate", <span className="muted">not reported by the gateway; see the browser below</span>],
              ]}
            />
            <p className="muted small">
              The browser is admitted with a short-lived token for this camera only. Video goes from the gateway to this browser, not
              through the GCS backend.
            </p>
          </>
        ) : pb?.browser_playable ? (
          <Notice tone="warn" title="Direct endpoint, no admission control">
            <code>{pb.url}</code> is played without a token and has no status API. Declare a gateway for this camera in{" "}
            <code>config/cameras.yaml</code>.
          </Notice>
        ) : (
          <Notice tone="unk" title="Not playable in the browser">
            {sentence(pb?.detail ?? "No browser playback gateway is configured.")} Open <code>{camera.stream_url}</code> in VLC or mpv meanwhile.
          </Notice>
        )}

        {pb?.browser_playable ? (
          <>
            <h4>Measured in this browser</h4>
            <KV
              rows={[
                ["Player", status ? humanize(status.state) : "--"],
                ["Frames decoded", status ? status.frames : "--"],
                ["Frame rate", status?.fps !== null && status?.fps !== undefined ? `${status.fps} fps` : "--"],
                ["Resolution", status?.width ? `${status.width}×${status.height}` : "--"],
                ["Transport latency (est.)", status?.latencyMs !== null && status?.latencyMs !== undefined ? `~${Math.round(status.latencyMs)} ms` : "--"],
                ["Round trip", status?.rttMs !== null && status?.rttMs !== undefined ? `${Math.round(status.rttMs)} ms` : "--"],
                ["Packets lost / frames dropped", status && (status.packetsLost !== null || status.framesDropped !== null) ? `${status.packetsLost ?? "--"} / ${status.framesDropped ?? "--"}` : "--"],
                ["Last frame arrived", status?.lastFrameAt ? new Date(status.lastFrameAt).toLocaleTimeString([], { hour12: false }) : "--"],
              ]}
            />
            <p className="muted small">Latency is jitter buffer plus half the round trip. Glass-to-glass latency needs a physical test.</p>
          </>
        ) : null}

        <h4>Detection evidence from this camera</h4>
        {detectionsError ? <p className="muted small">Detections could not be loaded.</p> : null}
        {fromCamera.length ? (
          <ul className="plainlist small">
            {fromCamera.slice(0, 8).map((d) => (
              <li key={d.detection_id}>
                <span className="mono">{fmtTime(d.received_at)}</span> {d.external_detection_id} · {Math.round(d.confidence * 100)}%{" "}
                {d.accepted ? (
                  d.survivor_id ? (
                    <button type="button" className="linkbtn" onClick={() => ui.navigate("survivors", { survivorId: d.survivor_id })}>
                      open survivor
                    </button>
                  ) : (
                    <span className="muted">accepted</span>
                  )
                ) : (
                  <span className="muted">rejected: {d.rejection_reason ?? "no reason given"}</span>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted small">No detections from this camera in the last {DETECTION_WINDOW_S} s.</p>
        )}
        {unattributed.length ? (
          <p className="muted small">
            {unattributed.length} recent detection{unattributed.length === 1 ? "" : "s"} from {camera.drone_id} did not name a camera
            (camera_metadata.camera_id), so {unattributed.length === 1 ? "it is" : "they are"} not drawn on any feed.
          </p>
        ) : null}
        {events.length ? (
          <>
            <h4>Survivor events from {camera.drone_id}</h4>
            <ul className="plainlist small">
              {events.map((e, i) => (
                <li key={i}>
                  <span className="mono">{fmtTime(e.occurred_at)}</span> {humanize(e.event_type)}
                </li>
              ))}
            </ul>
          </>
        ) : null}
        <Button size="sm" icon="survivor" onClick={() => ui.navigate("survivors")}>
          Review survivors
        </Button>
        <p className="muted small">
          {camera.ai_overlay ? "The onboard detector also draws its own boxes into this stream. " : ""}
          Pan/tilt/zoom: <NotImplemented why="No gimbal control endpoint exists in the backend." />
        </p>
      </div>
    </Section>
  );
}

/** Backend detail strings may lack final punctuation; text follows them. */
function sentence(text: string): string {
  const t = text.trim();
  return /[.!?]$/.test(t) ? t : `${t}.`;
}

/** Keep a number with its unit ("1.5 s", "200 ms") on one line. */
function keepUnits(text: string): string {
  return text.replace(/(\d) (ms|s|m|km|kB|MB|fps)\b/g, "$1\u00a0$2");
}

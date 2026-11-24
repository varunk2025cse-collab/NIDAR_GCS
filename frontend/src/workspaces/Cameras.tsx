/**
 * Camera wall.
 *
 * The backend publishes the camera inventory and probes reachability; video
 * itself goes straight from the companion computer's gateway to this browser.
 * Each tile reports what its player actually observes. A camera with no
 * browser-playable endpoint says so and gives the RTSP URL for an external
 * player -- it is never shown as a black "live" tile.
 */

import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { Camera } from "../api/types";
import { Icon } from "../components/common/Icon";
import { Chip, Empty, NotImplemented, type Tone } from "../components/primitives";
import { Button, ErrorNotice, KV, Loading, Notice, Section, Updated, fmtTime, humanize } from "../components/ui";
import { useAction, useQuery } from "../lib/query";
import { useConsole } from "../state/console";
import { useGcs } from "../state/store";
import { useStreamPlayer, type PlayerState, type PlayerStatus } from "../video/player";

type Layout = "grid" | "focus" | "single";

const STATE_TONE: Record<PlayerState, Tone> = {
  UNCONFIGURED: "unknown",
  UNSUPPORTED: "unknown",
  PAUSED: "neutral",
  CONNECTING: "info",
  PLAYING: "ok",
  PLAYING_UNMEASURED: "ok",
  STALLED: "warn",
  RECONNECTING: "warn",
  FAILED: "bad",
};

const STATE_LABEL: Record<PlayerState, string> = {
  UNCONFIGURED: "PLAYBACK NOT CONFIGURED",
  UNSUPPORTED: "UNSUPPORTED",
  PAUSED: "PAUSED",
  CONNECTING: "CONNECTING",
  PLAYING: "LIVE",
  PLAYING_UNMEASURED: "DISPLAYING",
  STALLED: "STALLED",
  RECONNECTING: "RECONNECTING",
  FAILED: "NO SIGNAL",
};

export function CamerasWorkspace() {
  const ui = useConsole();
  const cameras = useQuery((signal) => api.cameras(signal), [], { intervalMs: 10000 });
  const refresh = useAction();
  const list = useMemo(() => (cameras.data ?? []).filter((c) => c.enabled), [cameras.data]);
  const [layout, setLayout] = useState<Layout>("grid");
  const [selected, setSelected] = useState<string | null>(null);
  const [statuses, setStatuses] = useState<Record<string, PlayerStatus>>({});
  const current = list.find((c) => c.camera_id === selected) ?? list[0] ?? null;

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
          Cameras are declared in <code>config/cameras.yaml</code> with their companion-computer stream and an optional browser
          playback gateway.
        </Empty>
      </div>
    );
  }

  const ordered = current ? [current, ...list.filter((c) => c.camera_id !== current.camera_id)] : list;
  const shown = layout === "single" ? ordered.slice(0, 1) : layout === "focus" ? ordered.slice(0, 4) : list.slice(0, 4);

  return (
    <div className="cams">
      <div className="cams__bar">
        <div className="seg" role="group" aria-label="Layout">
          <button type="button" className={`seg__b ${layout === "grid" ? "seg__b--on" : ""}`} onClick={() => setLayout("grid")}>
            2 × 2
          </button>
          <button type="button" className={`seg__b ${layout === "focus" ? "seg__b--on" : ""}`} onClick={() => setLayout("focus")}>
            1 + 3
          </button>
          <button type="button" className={`seg__b ${layout === "single" ? "seg__b--on" : ""}`} onClick={() => setLayout("single")}>
            Single
          </button>
        </div>
        <span className="muted small">
          {list.length} camera{list.length === 1 ? "" : "s"} · {list.filter((c) => c.playback?.browser_playable).length} with a browser stream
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
              onSelect={() => setSelected(camera.camera_id)}
              onStatus={(s) => setStatuses((prev) => (prev[camera.camera_id]?.state === s.state && prev[camera.camera_id]?.frames === s.frames ? prev : { ...prev, [camera.camera_id]: s }))}
            />
          ))}
        </div>
        {current ? <CameraDetail camera={current} status={statuses[current.camera_id] ?? null} /> : null}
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
function sourceState(camera: Camera): { label: string; tone: Tone; why: string } {
  const st = camera.stream_status ?? {};
  if (!st.checked_at) return { label: "NOT PROBED", tone: "unknown", why: "The backend has not probed this stream yet." };
  const when = new Date(st.checked_at).toLocaleTimeString([], { hour12: false });
  return st.reachable
    ? { label: "REACHABLE", tone: "ok", why: `Port answered at ${when}. This proves the companion computer is listening, not that frames are flowing.` }
    : { label: "UNREACHABLE", tone: "bad", why: `No answer at ${when}${st.detail ? `: ${st.detail}` : ""}.` };
}

function Tile({
  camera,
  large,
  selected,
  onSelect,
  onStatus,
}: {
  camera: Camera;
  large: boolean;
  selected: boolean;
  onSelect: () => void;
  onStatus: (s: PlayerStatus) => void;
}) {
  const [paused, setPaused] = useState(false);
  const pb = camera.playback;
  const player = useStreamPlayer(pb?.browser_playable ? pb.protocol : null, pb?.url ?? null, !paused);
  const { status } = player;
  useEffect(() => onStatus(status), [status.state, status.frames, status.lastFrameAt]); // eslint-disable-line react-hooks/exhaustive-deps
  const kind = kindLabel(camera.kind);
  const source = sourceState(camera);
  const showingFrames = status.state === "PLAYING" || status.state === "STALLED" || status.state === "PLAYING_UNMEASURED";

  return (
    <div className={`tile ${large ? "tile--large" : ""} ${selected ? "tile--sel" : ""}`} onClick={onSelect} role="button" tabIndex={0} onKeyDown={(e) => e.key === "Enter" && onSelect()}>
      <div className="tile__media">
        {pb?.protocol === "WEBRTC" || pb?.protocol === "HLS" ? <video ref={player.videoRef} muted playsInline autoPlay /> : null}
        {pb?.protocol === "MJPEG" && !player.mjpegFallback ? <canvas ref={player.canvasRef} /> : null}
        {pb?.protocol === "MJPEG" && player.mjpegFallback && !paused ? (
          <img ref={player.imgRef} src={pb.url ?? ""} alt="" onLoad={player.onImgLoad} onError={player.onImgError} style={{ visibility: status.state === "PLAYING_UNMEASURED" ? "visible" : "hidden" }} />
        ) : null}
        {!showingFrames ? (
          <div className="tile__ph">
            <Icon name="camera" size={22} />
            {status.state === "UNCONFIGURED" && source.label === "UNREACHABLE" ? (
              <>
                <strong>SOURCE UNREACHABLE</strong>
                <span>The companion computer's stream did not answer the backend's probe, and no browser playback gateway is configured.</span>
              </>
            ) : (
              <>
                <strong>{STATE_LABEL[status.state]}</strong>
                <span>{status.state === "UNCONFIGURED" ? "RTSP cannot be played in a browser. No playback gateway is configured." : (status.detail ?? "")}</span>
              </>
            )}
          </div>
        ) : null}
        {status.state === "STALLED" ? <div className="tile__stall">STALLED · {status.detail}</div> : null}
      </div>
      <div className="tile__h">
        <strong>{camera.drone_id}</strong>
        <span className="tile__label">{camera.label}</span>
        <Chip tone={kind.tone}>{kind.label}</Chip>
        <span className="spacer" />
        <Chip tone={STATE_TONE[status.state]}>{STATE_LABEL[status.state]}</Chip>
      </div>
      <div className="tile__f">
        <Chip tone={source.tone} title={source.why}>SOURCE {source.label}</Chip>
        <span title="When the last frame arrived at this console (local clock). Streams carry no readable capture time.">
          last frame {status.lastFrameAt ? new Date(status.lastFrameAt).toLocaleTimeString([], { hour12: false }) : "--"}
        </span>
        {status.width ? <span>{status.width}×{status.height}</span> : <span>{camera.resolution ?? ""}</span>}
        {status.attempt > 0 ? <span>retry {status.attempt}</span> : null}
        <span className="spacer" />
        {pb?.browser_playable ? (
          <button
            type="button"
            className="linkbtn"
            onClick={(e) => {
              e.stopPropagation();
              setPaused((p) => !p);
            }}
          >
            {paused ? "Resume" : "Pause"}
          </button>
        ) : null}
        {pb?.browser_playable && !paused ? (
          <button
            type="button"
            className="linkbtn"
            onClick={(e) => {
              e.stopPropagation();
              player.reconnect();
            }}
          >
            Reconnect
          </button>
        ) : null}
      </div>
    </div>
  );
}

function CameraDetail({ camera, status }: { camera: Camera; status: PlayerStatus | null }) {
  const ui = useConsole();
  const gcs = useGcs();
  const pb = camera.playback;
  const source = camera.stream_status;
  const detections = gcs.events.filter((e) => e.drone_id === camera.drone_id && /SURVIVOR|DETECTION/.test(e.event_type)).slice(0, 8);

  return (
    <Section className="cams__detail" title={camera.label} icon="camera">
      <div className="stack">
        <KV
          rows={[
            ["Aircraft", camera.drone_id],
            ["Sensor", kindLabel(camera.kind).label],
            ["Configured", `${camera.resolution ?? "?"} @ ${camera.framerate ?? "?"} fps`],
            ["Onboard AI overlay", camera.ai_overlay ? "drawn on this feed by the companion computer" : "none"],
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

        <h4>Browser playback</h4>
        {pb?.browser_playable ? (
          <KV
            rows={[
              ["Gateway", `${pb.protocol}`],
              ["URL", <code className="wrap">{pb.url}</code>],
              ["Gateway probe", pb.status ? <Chip tone={pb.status.reachable ? "ok" : "bad"}>{pb.status.reachable ? "REACHABLE" : "UNREACHABLE"}</Chip> : <Chip tone="unknown">NOT PROBED</Chip>],
              ["Player", status ? <Chip tone={STATE_TONE[status.state]}>{STATE_LABEL[status.state]}</Chip> : "--"],
              ["Frames decoded", status ? status.frames : "--"],
              ["Last frame arrived", status?.lastFrameAt ? new Date(status.lastFrameAt).toLocaleTimeString([], { hour12: false }) : "--"],
            ]}
          />
        ) : (
          <Notice tone="unk" title="Not playable in the browser">
            {pb?.detail ?? "No browser playback endpoint is configured."} Open <code>{camera.stream_url}</code> in VLC or mpv meanwhile.
          </Notice>
        )}

        <h4>Detection evidence from {camera.drone_id}</h4>
        {detections.length ? (
          <ul className="plainlist small">
            {detections.map((e, i) => (
              <li key={i}>
                <span className="mono">{fmtTime(e.occurred_at)}</span> {humanize(e.event_type)}
              </li>
            ))}
          </ul>
        ) : (
          <p className="muted small">No detection events from this aircraft in this session.</p>
        )}
        <Button size="sm" icon="survivor" onClick={() => ui.navigate("survivors")}>
          Review survivors
        </Button>
        <p className="muted small">
          Detection boxes, where present, are drawn onboard into the stream; the GCS does not overlay them. Pan/tilt/zoom:{" "}
          <NotImplemented why="No gimbal control endpoint exists in the backend." />
        </p>
      </div>
    </Section>
  );
}

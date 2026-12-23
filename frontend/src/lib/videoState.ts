/**
 * What a camera tile says, and what the detection overlay may draw.
 *
 * Two observers report on every camera:
 *  - the backend, from a TCP probe of the RTSP source and the gateway's
 *    status API (is a publisher online, is media still arriving there);
 *  - this browser's player, from frames it has actually decoded.
 *
 * LIVE is only ever the player's word: frames decoded here, recently. The
 * backend's view explains why a picture is missing, never fills one in.
 */

import type { Camera, RecentDetection, VideoState } from "../api/types";

export type PlayerState =
  | "UNCONFIGURED"
  | "UNSUPPORTED"
  | "PAUSED"
  | "CONNECTING"
  | "PLAYING"
  | "PLAYING_UNMEASURED"
  | "STALLED"
  | "RECONNECTING"
  | "FAILED";

export type DisplayState = VideoState | "PAUSED";
export type DisplayTone = "ok" | "warn" | "bad" | "info" | "unknown" | "neutral";

export interface Display {
  state: DisplayState;
  label: string;
  tone: DisplayTone;
  detail: string;
}

const LABEL: Record<DisplayState, string> = {
  NOT_CONFIGURED: "NOT CONFIGURED",
  SOURCE_UNREACHABLE: "SOURCE UNREACHABLE",
  CONNECTING: "CONNECTING",
  LIVE: "LIVE",
  STALE: "STALE",
  PLAYBACK_ERROR: "PLAYBACK ERROR",
  PAUSED: "PAUSED",
};

const TONE: Record<DisplayState, DisplayTone> = {
  NOT_CONFIGURED: "unknown",
  SOURCE_UNREACHABLE: "bad",
  CONNECTING: "info",
  LIVE: "ok",
  STALE: "warn",
  PLAYBACK_ERROR: "bad",
  PAUSED: "neutral",
};

function make(state: DisplayState, detail: string, label = LABEL[state]): Display {
  return { state, label, tone: TONE[state], detail };
}

/** One answer per tile, from the backend's and the player's observations. */
export function displayState(
  server: { state: VideoState; detail: string | null } | null | undefined,
  player: { state: PlayerState; detail: string | null },
): Display {
  const s = server?.state ?? null;
  const why = server?.detail ?? "";
  switch (player.state) {
    case "PAUSED":
      return make("PAUSED", "Paused by the operator.");
    case "PLAYING":
      return make("LIVE", "Frames are being decoded in this console.");
    case "PLAYING_UNMEASURED":
      return make("LIVE", "Displaying, but this server does not let frames be counted.", "LIVE · UNMEASURED");
    case "STALLED":
      return make("STALE", player.detail ?? "Frames stopped arriving.");
    case "UNSUPPORTED":
      return make("PLAYBACK_ERROR", player.detail ?? "This browser cannot play the stream.");
    case "UNCONFIGURED":
      if (s === "SOURCE_UNREACHABLE") return make("SOURCE_UNREACHABLE", why || "The source does not answer.");
      // The backend's own NOT_CONFIGURED reason explains this state. Any other
      // backend note is about something else (the source, the gateway), so the
      // reason here is the missing browser playback, with that note after it.
      if (s === "NOT_CONFIGURED" || s === null) return make("NOT_CONFIGURED", why || "No browser playback is configured for this camera.");
      return make("NOT_CONFIGURED", `No browser playback is configured for this camera.${why ? ` Backend: ${why}.` : ""}`);
    case "FAILED":
      if (s === "SOURCE_UNREACHABLE") return make("SOURCE_UNREACHABLE", why);
      return make("PLAYBACK_ERROR", player.detail ?? (why || "Playback failed."));
    case "CONNECTING":
    case "RECONNECTING":
      // The player is still trying; the backend may already know why it
      // will not succeed.
      if (s === "SOURCE_UNREACHABLE" || s === "PLAYBACK_ERROR" || s === "STALE") return make(s, why);
      return make("CONNECTING", player.detail ?? (s === "LIVE" ? "The gateway is receiving media; waiting for the first frame here." : why || "Connecting."));
  }
}

/* -------------------------------------------------------------------------- */
/* presence: is there a camera at all?                                         */
/* -------------------------------------------------------------------------- */

/**
 * A configured camera is a slot in config/cameras.yaml, not evidence that a
 * camera exists (audit UX-15). Presence says what the backend has actually
 * observed, separately from whether this console is showing frames:
 *
 *   CONNECTED     the gateway reports a publisher online for this path
 *   DETECTED      the RTSP source answered a probe (port open; frames unproven)
 *   NOT DETECTED  probed, and nothing answered: a configured slot only
 *   AIRCRAFT DISABLED / DISABLED  nothing is attempted this session
 *   UNKNOWN       not probed yet
 */
export type Presence = "CONNECTED" | "DETECTED" | "NOT_DETECTED" | "AIRCRAFT_DISABLED" | "DISABLED" | "UNKNOWN";

export interface PresenceView {
  presence: Presence;
  label: string;
  tone: DisplayTone;
  detail: string;
}

export function cameraPresence(
  camera: Pick<Camera, "enabled" | "drone_id" | "stream_status" | "gateway">,
  aircraftEnabled: boolean | null,
): PresenceView {
  if (!camera.enabled) {
    return { presence: "DISABLED", label: "DISABLED", tone: "neutral", detail: "This camera is disabled in the camera configuration." };
  }
  if (aircraftEnabled === false) {
    return {
      presence: "AIRCRAFT_DISABLED", label: "AIRCRAFT DISABLED", tone: "neutral",
      detail: `${camera.drone_id} is disabled for this session, so its camera is configured but not expected to answer.`,
    };
  }
  if (camera.gateway?.online === true) {
    return { presence: "CONNECTED", label: "CONNECTED", tone: "ok", detail: "The video gateway reports a publisher online for this camera." };
  }
  const st = camera.stream_status ?? {};
  if (st.reachable === true) {
    return {
      presence: "DETECTED", label: "DETECTED", tone: "info",
      detail: "The RTSP source answered a probe. That proves the port is open, not that frames are flowing.",
    };
  }
  if (st.reachable === false) {
    return {
      presence: "NOT_DETECTED", label: "NOT DETECTED", tone: "unknown",
      detail: `Configured, but nothing has answered at this address${st.detail ? ` (${st.detail})` : ""}. This is a configuration slot, not a camera that has been seen.`,
    };
  }
  return { presence: "UNKNOWN", label: "NOT PROBED", tone: "unknown", detail: "The backend has not probed this camera yet." };
}

/* -------------------------------------------------------------------------- */
/* detection overlay                                                          */
/* -------------------------------------------------------------------------- */

/** A detection older than this is not drawn on a live picture. */
export const OVERLAY_MAX_AGE_S = 8;

export interface OverlayMark {
  detection: RecentDetection;
  /** Fractions of the image, 0..1. */
  x: number;
  y: number;
  w: number | null;
  h: number | null;
  age_s: number;
}

/**
 * The detections that may be drawn on this camera's picture: accepted, made
 * by this camera (the companion computer named it), with a pixel position in
 * a known image size, and recent. Anything else is evidence to list, not to
 * draw -- without a camera id there is no telling which feed it came from.
 */
export function overlayMarks(detections: RecentDetection[], cameraId: string, elapsedSinceFetchS: number): OverlayMark[] {
  const out: OverlayMark[] = [];
  for (const d of detections) {
    if (!d.accepted || d.camera_id !== cameraId) continue;
    const age = d.age_s + Math.max(0, elapsedSinceFetchS);
    if (age > OVERLAY_MAX_AGE_S) continue;
    const W = d.image_width;
    const H = d.image_height;
    if (!W || !H || W <= 0 || H <= 0) continue;
    if (d.bbox) {
      const [bx, by, bw, bh] = d.bbox;
      if (bx + bw > W * 1.001 || by + bh > H * 1.001) continue;
      out.push({ detection: d, x: bx / W, y: by / H, w: bw / W, h: bh / H, age_s: age });
    } else if (d.pixel_x !== null && d.pixel_y !== null) {
      if (d.pixel_x < 0 || d.pixel_y < 0 || d.pixel_x > W || d.pixel_y > H) continue;
      out.push({ detection: d, x: d.pixel_x / W, y: d.pixel_y / H, w: null, h: null, age_s: age });
    }
  }
  return out;
}

/**
 * Where a picture of intrinsic size (vw x vh) lands inside a box of (bw x bh)
 * with object-fit: contain. The overlay must follow the picture, not the box.
 */
export function containRect(bw: number, bh: number, vw: number, vh: number): { left: number; top: number; width: number; height: number } {
  if (bw <= 0 || bh <= 0 || vw <= 0 || vh <= 0) return { left: 0, top: 0, width: bw, height: bh };
  const scale = Math.min(bw / vw, bh / vh);
  const width = vw * scale;
  const height = vh * scale;
  return { left: (bw - width) / 2, top: (bh - height) / 2, width, height };
}

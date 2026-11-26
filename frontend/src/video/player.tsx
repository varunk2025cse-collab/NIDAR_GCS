/**
 * Browser video players for the companion-computer gateways.
 *
 * The console reports what it can actually observe:
 *
 *  - PLAYING only once a frame has been decoded. A connected socket or a
 *    reachable port is not a picture.
 *  - STALLED when frames stop, measured against the local clock.
 *  - The timestamp shown is when the last frame *arrived at this console*.
 *    The streams carry no capture timestamp the browser can read, so the
 *    console does not claim one.
 *  - Frame rate is counted from decoded frames. Latency, for WebRTC, is the
 *    receiver's jitter-buffer delay plus half the network round trip -- an
 *    estimate of transport delay, not glass-to-glass latency, which needs a
 *    physical test.
 *
 * Gateway cameras are opened through a session: each connection attempt asks
 * the backend for a short-lived token bound to that camera and presents it to
 * the gateway as a WHEP Bearer token. The browser is never given a bare RTSP
 * or gateway URL to play.
 *
 * Supported transports, all decoded natively by the browser:
 *
 *  - WEBRTC: a WHEP endpoint (e.g. MediaMTX's /<path>/whep). Lowest latency.
 *  - MJPEG:  multipart JPEG over HTTP. Frames are parsed from the byte stream
 *            so each one is counted; if the server forbids cross-origin reads
 *            the player falls back to an <img> whose frames cannot be counted.
 *  - HLS:    only where the browser plays it natively (Safari family). No
 *            player library is bundled, so elsewhere it says so.
 *
 * Nothing here ever shows recorded or substitute footage.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import type { PlaybackProtocol } from "../api/types";
import type { PlayerState } from "../lib/videoState";

export type { PlayerState };

export interface PlayerStatus {
  state: PlayerState;
  detail: string | null;
  frames: number;
  lastFrameAt: number | null;
  attempt: number;
  width: number | null;
  height: number | null;
  /** Decoded frames per second over the last second, counted here. */
  fps: number | null;
  /** WebRTC only: jitter-buffer delay + RTT/2, in ms. An estimate. */
  latencyMs: number | null;
  rttMs: number | null;
  packetsLost: number | null;
  framesDropped: number | null;
}

/** Where a stream comes from. resolve() runs before every connection attempt. */
export interface StreamSource {
  /** Changes when the stream should be re-opened from scratch. */
  key: string;
  protocol: PlaybackProtocol;
  resolve: () => Promise<{ url: string; token: string | null }>;
}

const STALL_MS = 3000;
const CONNECT_TIMEOUT_MS = 6000;
const RECONNECT_AFTER_MS = 8000;

const INITIAL: PlayerStatus = {
  state: "CONNECTING",
  detail: null,
  frames: 0,
  lastFrameAt: null,
  attempt: 0,
  width: null,
  height: null,
  fps: null,
  latencyMs: null,
  rttMs: null,
  packetsLost: null,
  framesDropped: null,
};

export function hlsSupported(): boolean {
  try {
    return document.createElement("video").canPlayType("application/vnd.apple.mpegurl") !== "";
  } catch {
    return false;
  }
}

/**
 * Drive one stream. Returns the status and a ref callback for the element the
 * caller renders (a <video> for WebRTC/HLS, a <canvas> or <img> for MJPEG).
 */
export function useStreamPlayer(source: StreamSource | null, enabled: boolean) {
  const protocol = source?.protocol ?? null;
  const key = source?.key ?? null;
  const resolveRef = useRef(source?.resolve);
  resolveRef.current = source?.resolve;
  const [status, setStatus] = useState<PlayerStatus>(INITIAL);
  /** The URL the current session resolved to (MJPEG fallback <img> needs it). */
  const [activeUrl, setActiveUrl] = useState<string | null>(null);
  const pcRef = useRef<RTCPeerConnection | null>(null);
  const frameTimes = useRef<number[]>([]);
  const [mjpegFallback, setMjpegFallback] = useState(false);
  const [generation, setGeneration] = useState(0);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const imgRef = useRef<HTMLImageElement | null>(null);
  const lastFrame = useRef<number | null>(null);
  const attempt = useRef(0);

  const patch = useCallback((p: Partial<PlayerStatus>) => setStatus((s) => ({ ...s, ...p })), []);
  const frame = useCallback(
    (w?: number, h?: number) => {
      const t = performance.now();
      lastFrame.current = t;
      const times = frameTimes.current;
      times.push(t);
      while (times.length && t - times[0]! > 1000) times.shift();
      setStatus((s) => ({
        ...s,
        state: "PLAYING",
        detail: null,
        frames: s.frames + 1,
        lastFrameAt: Date.now(),
        width: w ?? s.width,
        height: h ?? s.height,
      }));
    },
    [],
  );

  const reconnect = useCallback(() => {
    attempt.current += 1;
    setGeneration((g) => g + 1);
  }, []);

  // Session lifecycle.
  useEffect(() => {
    if (!protocol || !key) {
      setStatus({ ...INITIAL, state: "UNCONFIGURED" });
      return;
    }
    if (protocol === "HLS" && !hlsSupported()) {
      setStatus({ ...INITIAL, state: "UNSUPPORTED", detail: "This browser cannot play HLS natively and no HLS player library is bundled. Use a WebRTC (WHEP) gateway." });
      return;
    }
    if (!enabled) {
      setStatus((s) => ({ ...s, state: "PAUSED", detail: "Paused by the operator" }));
      return;
    }

    let disposed = false;
    const cleanups: (() => void)[] = [];
    lastFrame.current = null;
    frameTimes.current = [];
    setStatus((s) => ({ ...INITIAL, state: attempt.current > 0 ? "RECONNECTING" : "CONNECTING", attempt: attempt.current, frames: s.frames }));

    const fail = (detail: string) => {
      if (disposed) return;
      patch({ state: "FAILED", detail });
    };

    const resolve = resolveRef.current;
    if (!resolve) return;

    void (async () => {
      let url: string;
      let token: string | null;
      try {
        ({ url, token } = await resolve());
      } catch (error) {
        fail(`Could not open a playback session: ${(error as Error).message}`);
        return;
      }
      if (disposed) return;
      setActiveUrl(url);

      if (protocol === "WEBRTC") {
        const pc = new RTCPeerConnection({ iceServers: [] });
        pcRef.current = pc;
        let sessionUrl: string | null = null;
        cleanups.push(() => {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          // Release the gateway session (WHEP DELETE) rather than leave it to time out.
          if (sessionUrl) {
            void fetch(sessionUrl, { method: "DELETE", headers: token ? { Authorization: `Bearer ${token}` } : {}, keepalive: true }).catch(() => undefined);
          }
        });
        pc.addTransceiver("video", { direction: "recvonly" });
        pc.addTransceiver("audio", { direction: "recvonly" });
        pc.ontrack = (event) => {
          const video = videoRef.current;
          if (video && event.streams[0]) {
            video.srcObject = event.streams[0];
            void video.play().catch(() => undefined);
          }
        };
        pc.onconnectionstatechange = () => {
          if (pc.connectionState === "failed") fail("WebRTC connection failed (ICE). Check the gateway is reachable on the mission network.");
          if (pc.connectionState === "disconnected") patch({ state: "STALLED", detail: "WebRTC peer disconnected" });
        };
        void (async () => {
          try {
            const offer = await pc.createOffer();
            await pc.setLocalDescription(offer);
            await waitForIce(pc, 2000);
            const timeout = new AbortController();
            const timer = window.setTimeout(() => timeout.abort(), CONNECT_TIMEOUT_MS);
            const headers: Record<string, string> = { "Content-Type": "application/sdp" };
            if (token) headers["Authorization"] = `Bearer ${token}`;
            const response = await fetch(url, {
              method: "POST",
              headers,
              body: pc.localDescription?.sdp ?? offer.sdp ?? "",
              signal: timeout.signal,
            }).finally(() => window.clearTimeout(timer));
            if (response.status === 401 || response.status === 403) {
              throw new Error(`The gateway refused admission (HTTP ${response.status}). The playback token was not accepted.`);
            }
            if (response.status === 404) throw new Error("The gateway has no such stream (HTTP 404): nothing is publishing this camera.");
            if (!response.ok) throw new Error(`WHEP endpoint answered HTTP ${response.status}`);
            const location = response.headers.get("Location");
            if (location) sessionUrl = new URL(location, url).toString();
            const answer = await response.text();
            if (disposed) return;
            await pc.setRemoteDescription({ type: "answer", sdp: answer });
            patch({ detail: "Negotiated; waiting for the first frame" });
          } catch (error) {
            fail(
              (error as Error).name === "AbortError"
                ? `The WHEP endpoint did not answer within ${CONNECT_TIMEOUT_MS / 1000}s.`
                : error instanceof TypeError
                  ? "Cannot reach the WHEP endpoint (network or CORS)."
                  : (error as Error).message,
            );
          }
        })();
      } else if (protocol === "MJPEG" && !mjpegFallback) {
        const controller = new AbortController();
        cleanups.push(() => controller.abort());
        void (async () => {
          try {
            const connectTimer = window.setTimeout(() => controller.abort(), CONNECT_TIMEOUT_MS);
            const response = await fetch(url, { signal: controller.signal, cache: "no-store" });
            window.clearTimeout(connectTimer);
            if (!response.ok || !response.body) throw new Error(`MJPEG endpoint answered HTTP ${response.status}`);
            const reader = response.body.getReader();
            let buffer: Uint8Array = new Uint8Array(0);
            for (;;) {
              const { value, done } = await reader.read();
              if (done) {
                fail("The MJPEG stream ended.");
                return;
              }
              buffer = concat(buffer, value);
              let jpeg: Uint8Array | null;
              while ((jpeg = takeJpeg(buffer)) !== null) {
                const consumed = jpegEnd(buffer);
                buffer = buffer.slice(consumed);
                const bitmap = await createImageBitmap(new Blob([jpeg as BlobPart], { type: "image/jpeg" })).catch(() => null);
                if (!bitmap || disposed) continue;
                const canvas = canvasRef.current;
                if (canvas) {
                  if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
                  if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
                  canvas.getContext("2d")?.drawImage(bitmap, 0, 0);
                }
                frame(bitmap.width, bitmap.height);
                bitmap.close();
              }
              if (buffer.length > 8_000_000) buffer = new Uint8Array(0);
            }
          } catch (error) {
            if (disposed) return;
            if (controller.signal.aborted) {
              fail(`The MJPEG endpoint did not answer within ${CONNECT_TIMEOUT_MS / 1000}s.`);
              return;
            }
            if (error instanceof TypeError) {
              // A TypeError is either "unreachable" or "reachable but no CORS".
              // An opaque no-cors request succeeds only in the second case; then
              // an <img> can still show the stream, just without frame counting.
              const reachable = await fetch(url, { mode: "no-cors", cache: "no-store", signal: AbortSignal.timeout(CONNECT_TIMEOUT_MS) })
                .then(() => true)
                .catch(() => false);
              if (disposed) return;
              if (reachable) setMjpegFallback(true);
              else fail("The MJPEG endpoint is unreachable.");
              return;
            }
            fail((error as Error).message);
          }
        })();
      } else if (protocol === "MJPEG" && mjpegFallback) {
        patch({ state: "CONNECTING", detail: "Server does not allow frame-level reads (CORS); displaying without frame measurement" });
      } else if (protocol === "HLS") {
        const video = videoRef.current;
        if (video) {
          video.src = url;
          void video.play().catch(() => undefined);
          cleanups.push(() => {
            video.removeAttribute("src");
            video.load();
          });
        }
      }
    })();

    return () => {
      disposed = true;
      for (const c of cleanups) c();
      const video = videoRef.current;
      if (video) video.srcObject = null;
    };
  }, [protocol, key, enabled, generation, mjpegFallback, patch, frame]);

  // Frame observation for <video> (WebRTC, HLS).
  useEffect(() => {
    const video = videoRef.current;
    if (!video || (protocol !== "WEBRTC" && protocol !== "HLS") || !enabled) return;
    let handle = 0;
    let stopped = false;
    const withCallback = video as HTMLVideoElement & {
      requestVideoFrameCallback?: (cb: () => void) => number;
      cancelVideoFrameCallback?: (h: number) => void;
    };
    if (withCallback.requestVideoFrameCallback) {
      const tick = () => {
        if (stopped) return;
        frame(video.videoWidth, video.videoHeight);
        handle = withCallback.requestVideoFrameCallback!(tick);
      };
      handle = withCallback.requestVideoFrameCallback(tick);
      return () => {
        stopped = true;
        withCallback.cancelVideoFrameCallback?.(handle);
      };
    }
    const onTime = () => frame(video.videoWidth, video.videoHeight);
    video.addEventListener("timeupdate", onTime);
    return () => video.removeEventListener("timeupdate", onTime);
  }, [protocol, enabled, generation, frame]);

  // WebRTC receiver statistics, once a second.
  useEffect(() => {
    if (!enabled || protocol !== "WEBRTC") return;
    let prev: { delay: number; emitted: number } | null = null;
    const id = window.setInterval(() => {
      const pc = pcRef.current;
      if (!pc) return;
      void pc
        .getStats()
        .then((report) => {
          let rx: Record<string, unknown> | null = null;
          let rtt: number | null = null;
          report.forEach((entry: Record<string, unknown>) => {
            if (entry.type === "inbound-rtp" && entry.kind === "video") rx = entry;
            if (entry.type === "candidate-pair" && entry.nominated && typeof entry.currentRoundTripTime === "number") rtt = entry.currentRoundTripTime;
          });
          const r = rx as Record<string, unknown> | null;
          const num = (k: string): number | null => (r && typeof r[k] === "number" ? (r[k] as number) : null);
          const delay = num("jitterBufferDelay");
          const emitted = num("jitterBufferEmittedCount");
          let buffer: number | null = null;
          if (delay !== null && emitted !== null) {
            if (prev && emitted > prev.emitted) buffer = (delay - prev.delay) / (emitted - prev.emitted);
            prev = { delay, emitted };
          }
          const rttMs = rtt !== null ? (rtt as number) * 1000 : null;
          patch({
            latencyMs: buffer !== null ? buffer * 1000 + (rttMs ?? 0) / 2 : null,
            rttMs,
            packetsLost: num("packetsLost"),
            framesDropped: num("framesDropped"),
          });
        })
        .catch(() => undefined);
    }, 1000);
    return () => window.clearInterval(id);
  }, [enabled, protocol, generation, patch]);

  // Stall detection, frame rate and automatic reconnection.
  useEffect(() => {
    if (!enabled || !protocol || !key) return;
    const id = window.setInterval(() => {
      const last = lastFrame.current;
      const now = performance.now();
      const times = frameTimes.current;
      while (times.length && now - times[0]! > 1000) times.shift();
      const fps = last !== null && now - last < 2000 ? times.length : null;
      setStatus((s) => (s.fps === fps ? s : { ...s, fps }));
      setStatus((s) => {
        if (s.state === "PLAYING" && last !== null && performance.now() - last > STALL_MS) {
          return { ...s, state: "STALLED", detail: `No frame for ${Math.round((performance.now() - last) / 1000)}s` };
        }
        if (s.state === "STALLED" && last !== null) {
          return { ...s, detail: `No frame for ${Math.round((performance.now() - last) / 1000)}s` };
        }
        return s;
      });
      const since = last === null ? null : performance.now() - last;
      if (since !== null && since > RECONNECT_AFTER_MS) {
        lastFrame.current = null;
        reconnect();
      }
    }, 1000);
    return () => window.clearInterval(id);
  }, [enabled, protocol, key, reconnect]);

  // A failed session retries with backoff: 2s, 4s ... capped at 15s.
  useEffect(() => {
    if (status.state !== "FAILED" || !enabled) return;
    const delay = Math.min(15000, 2000 * 2 ** Math.min(attempt.current, 3));
    const id = window.setTimeout(reconnect, delay);
    return () => window.clearTimeout(id);
  }, [status.state, enabled, reconnect]);

  const onImgLoad = useCallback(() => patch({ state: "PLAYING_UNMEASURED", detail: "Displaying; this server does not allow frames to be counted" }), [patch]);
  const onImgError = useCallback(() => patch({ state: "FAILED", detail: "The MJPEG endpoint did not return an image." }), [patch]);

  return { status, videoRef, canvasRef, imgRef, mjpegFallback, activeUrl, reconnect, onImgLoad, onImgError };
}

async function waitForIce(pc: RTCPeerConnection, timeoutMs: number): Promise<void> {
  if (pc.iceGatheringState === "complete") return;
  await new Promise<void>((resolve) => {
    const done = () => {
      pc.removeEventListener("icegatheringstatechange", check);
      resolve();
    };
    const check = () => {
      if (pc.iceGatheringState === "complete") done();
    };
    pc.addEventListener("icegatheringstatechange", check);
    window.setTimeout(done, timeoutMs);
  });
}

function concat(a: Uint8Array, b: Uint8Array): Uint8Array {
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

function indexOfMarker(buf: Uint8Array, m1: number, m2: number, from = 0): number {
  for (let i = from; i < buf.length - 1; i += 1) if (buf[i] === m1 && buf[i + 1] === m2) return i;
  return -1;
}

/** The first complete JPEG (SOI..EOI) in the buffer, or null. */
function takeJpeg(buf: Uint8Array): Uint8Array | null {
  const start = indexOfMarker(buf, 0xff, 0xd8);
  if (start < 0) return null;
  const end = indexOfMarker(buf, 0xff, 0xd9, start + 2);
  if (end < 0) return null;
  return buf.slice(start, end + 2);
}

function jpegEnd(buf: Uint8Array): number {
  const start = indexOfMarker(buf, 0xff, 0xd8);
  const end = indexOfMarker(buf, 0xff, 0xd9, start + 2);
  return end + 2;
}

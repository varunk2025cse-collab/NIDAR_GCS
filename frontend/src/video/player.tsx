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

export interface PlayerStatus {
  state: PlayerState;
  detail: string | null;
  frames: number;
  lastFrameAt: number | null;
  attempt: number;
  width: number | null;
  height: number | null;
}

const STALL_MS = 3000;
const CONNECT_TIMEOUT_MS = 6000;
const RECONNECT_AFTER_MS = 8000;

const INITIAL: PlayerStatus = { state: "CONNECTING", detail: null, frames: 0, lastFrameAt: null, attempt: 0, width: null, height: null };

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
export function useStreamPlayer(protocol: PlaybackProtocol | null, url: string | null, enabled: boolean) {
  const [status, setStatus] = useState<PlayerStatus>(INITIAL);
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
      lastFrame.current = performance.now();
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
    if (!protocol || !url) {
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
    setStatus((s) => ({ ...INITIAL, state: attempt.current > 0 ? "RECONNECTING" : "CONNECTING", attempt: attempt.current, frames: s.frames }));

    const fail = (detail: string) => {
      if (disposed) return;
      patch({ state: "FAILED", detail });
    };

    if (protocol === "WEBRTC") {
      const pc = new RTCPeerConnection({ iceServers: [] });
      cleanups.push(() => pc.close());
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
          const response = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/sdp" },
            body: pc.localDescription?.sdp ?? offer.sdp ?? "",
            signal: timeout.signal,
          }).finally(() => window.clearTimeout(timer));
          if (!response.ok) throw new Error(`WHEP endpoint answered HTTP ${response.status}`);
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

    return () => {
      disposed = true;
      for (const c of cleanups) c();
      const video = videoRef.current;
      if (video) video.srcObject = null;
    };
  }, [protocol, url, enabled, generation, mjpegFallback, patch, frame]);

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

  // Stall detection and automatic reconnection.
  useEffect(() => {
    if (!enabled || !protocol || !url) return;
    const id = window.setInterval(() => {
      const last = lastFrame.current;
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
  }, [enabled, protocol, url, reconnect]);

  // A failed session retries with backoff: 2s, 4s ... capped at 15s.
  useEffect(() => {
    if (status.state !== "FAILED" || !enabled) return;
    const delay = Math.min(15000, 2000 * 2 ** Math.min(attempt.current, 3));
    const id = window.setTimeout(reconnect, delay);
    return () => window.clearTimeout(id);
  }, [status.state, enabled, reconnect]);

  const onImgLoad = useCallback(() => patch({ state: "PLAYING_UNMEASURED", detail: "Displaying; this server does not allow frames to be counted" }), [patch]);
  const onImgError = useCallback(() => patch({ state: "FAILED", detail: "The MJPEG endpoint did not return an image." }), [patch]);

  return { status, videoRef, canvasRef, imgRef, mjpegFallback, reconnect, onImgLoad, onImgError };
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

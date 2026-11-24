/**
 * Data fetching for the workspaces.
 *
 * `useQuery` keeps the last good response and the last error side by side, so
 * a panel can say "showing data from 14:02:11 — refresh failed" instead of
 * either blanking or pretending the data is current. It never substitutes a
 * default value for a failed request.
 *
 * `useAction` runs one mutation at a time and keeps its outcome, so every
 * button can report what the backend actually answered.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";

export interface Query<T> {
  data: T | null;
  error: ApiError | null;
  loading: boolean;
  /** Wall time of the last successful response. */
  updatedAt: Date | null;
  refresh: () => void;
}

export function useQuery<T>(
  fetcher: ((signal: AbortSignal) => Promise<T>) | null,
  deps: unknown[],
  options: { intervalMs?: number } = {},
): Query<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(fetcher !== null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [nonce, setNonce] = useState(0);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  // A change of identity (different mission, different aircraft) must not
  // keep showing the previous entity's data under the new heading.
  const depKey = JSON.stringify(deps);
  const lastKey = useRef(depKey);
  if (lastKey.current !== depKey) {
    lastKey.current = depKey;
    setData(null);
    setError(null);
    setUpdatedAt(null);
  }

  useEffect(() => {
    const run = fetcherRef.current;
    if (!run) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    run(controller.signal)
      .then((value) => {
        if (controller.signal.aborted) return;
        setData(value);
        setError(null);
        setUpdatedAt(new Date());
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        setError(toApiError(cause));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [depKey, nonce, fetcher === null]);

  useEffect(() => {
    if (!options.intervalMs || fetcher === null) return;
    const id = window.setInterval(() => setNonce((n) => n + 1), options.intervalMs);
    return () => window.clearInterval(id);
  }, [options.intervalMs, fetcher === null]);

  const refresh = useCallback(() => setNonce((n) => n + 1), []);
  return { data, error, loading, updatedAt, refresh };
}

export interface ActionState<R> {
  busy: boolean;
  result: R | null;
  error: ApiError | null;
  at: Date | null;
  run: (fn: () => Promise<R>) => Promise<R | null>;
  reset: () => void;
}

export function useAction<R = unknown>(): ActionState<R> {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<R | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [at, setAt] = useState<Date | null>(null);
  const inFlight = useRef(false);

  const run = useCallback(async (fn: () => Promise<R>) => {
    // One request at a time: a double click must not issue two commands.
    if (inFlight.current) return null;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const value = await fn();
      setResult(value);
      setAt(new Date());
      return value;
    } catch (cause) {
      setResult(null);
      setError(toApiError(cause));
      setAt(new Date());
      return null;
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }, []);

  const reset = useCallback(() => {
    setResult(null);
    setError(null);
    setAt(null);
  }, []);

  return { busy, result, error, at, run, reset };
}

export function toApiError(cause: unknown): ApiError {
  if (cause instanceof ApiError) return cause;
  const message = cause instanceof Error ? cause.message : "Unexpected error";
  return new ApiError(0, "CLIENT_ERROR", message, cause);
}

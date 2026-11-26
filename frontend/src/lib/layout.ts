/**
 * Layout helpers for the cockpit workspaces: floating panels over a
 * full-bleed map, which fall back to a stacked layout on narrow screens.
 */

import { useCallback, useEffect, useState } from "react";

/** Below this width panels stop floating and stack above the map. */
export const STACKED_QUERY = "(max-width: 1100px)";

export function useMediaQuery(query: string): boolean {
  const get = () => (typeof window !== "undefined" && typeof window.matchMedia === "function" ? window.matchMedia(query).matches : false);
  const [matches, setMatches] = useState(get);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia(query);
    const on = () => setMatches(mq.matches);
    on();
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, [query]);
  return matches;
}

/**
 * A remembered open/closed flag for a panel. Per-viewer convenience only:
 * storage may be unavailable, in which case the default applies.
 */
export function usePanelOpen(key: string, initial = true): [boolean, (open: boolean) => void] {
  const storageKey = `nidar.panel.${key}`;
  const [open, setOpenState] = useState<boolean>(() => {
    try {
      const v = window.localStorage.getItem(storageKey);
      return v === null ? initial : v === "1";
    } catch {
      return initial;
    }
  });
  const setOpen = useCallback(
    (next: boolean) => {
      setOpenState(next);
      try {
        window.localStorage.setItem(storageKey, next ? "1" : "0");
      } catch {
        /* not persisted; still works for this session */
      }
    },
    [storageKey],
  );
  return [open, setOpen];
}

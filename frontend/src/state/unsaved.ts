/**
 * Unsaved-work guard.
 *
 * A boundary being drawn exists only in the browser until it is saved. If the
 * operator navigates away mid-drawing, it would be lost without a word; this
 * lets the drawing workspace register that it holds unsaved work, and lets
 * navigation ask before discarding it.
 */

let pending: string | null = null;

function onBeforeUnload(event: BeforeUnloadEvent): void {
  event.preventDefault();
  event.returnValue = "";
}

/** Declare (or clear, with null) unsaved work, described for the prompt. */
export function setUnsaved(description: string | null): void {
  if (description && !pending) window.addEventListener("beforeunload", onBeforeUnload);
  if (!description && pending) window.removeEventListener("beforeunload", onBeforeUnload);
  pending = description;
}

/** True when it is safe to navigate: nothing unsaved, or the operator agreed to discard it. */
export function confirmDiscard(): boolean {
  if (!pending) return true;
  const ok = window.confirm(`${pending} has not been saved. Discard it?`);
  if (ok) setUnsaved(null);
  return ok;
}

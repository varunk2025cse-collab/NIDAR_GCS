/**
 * Interaction primitives for the workspaces.
 *
 * Three rules shape them:
 *
 *  - A button that cannot act says why. `disabledReason` is shown on hover and
 *    beside the button, so a greyed control is never a mystery.
 *  - A refusal is shown with its reasons. `ErrorNotice` renders the backend's
 *    failing checks, not just "request failed".
 *  - Command state is shown in the backend's own words. ACKNOWLEDGED is not
 *    COMPLETED and is never styled as success.
 */

import { createPortal } from "react-dom";
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { ApiError } from "../api/client";
import { tabTargetIndex } from "../lib/accessibility";
import { describeError } from "../lib/errors";
import { Icon, type IconName } from "./common/Icon";
import { Chip, type Tone } from "./primitives";

/* -------------------------------------------------------------------------- */
/* Button                                                                     */
/* -------------------------------------------------------------------------- */

type ButtonVariant = "default" | "primary" | "warn" | "danger" | "ghost";

export function Button({
  children,
  onClick,
  variant = "default",
  icon,
  busy = false,
  disabled = false,
  disabledReason,
  type = "button",
  size = "md",
  title,
  className = "",
}: {
  children: ReactNode;
  onClick?: () => void;
  variant?: ButtonVariant;
  icon?: IconName;
  busy?: boolean;
  disabled?: boolean;
  disabledReason?: string | null;
  type?: "button" | "submit";
  size?: "sm" | "md";
  title?: string;
  className?: string;
}) {
  const blockedId = useId();
  const blocked = disabled || Boolean(disabledReason);
  return (
    <>
      <button
        type={type}
        className={`b b--${variant} b--${size} ${className}`}
        onClick={onClick}
        disabled={blocked || busy}
        aria-busy={busy || undefined}
        aria-describedby={disabledReason ? blockedId : undefined}
        title={disabledReason ?? title}
      >
        {busy ? <span className="spin" aria-hidden="true" /> : icon ? <Icon name={icon} size={14} /> : null}
        <span>{children}</span>
      </button>
      {disabledReason ? <span className="sr-only" id={blockedId}>{disabledReason}</span> : null}
    </>
  );
}

/** A disabled control's reason, rendered as text under a button row. */
export function BlockedReason({ children }: { children: ReactNode }) {
  if (!children) return null;
  return (
    <p className="blocked">
      <Icon name="shield" size={12} />
      <span>{children}</span>
    </p>
  );
}

/* -------------------------------------------------------------------------- */
/* Errors and outcomes                                                        */
/* -------------------------------------------------------------------------- */

export function ErrorNotice({ error, compact = false }: { error: ApiError | null; compact?: boolean }) {
  if (!error) return null;
  const d = describeError(error);
  const tone = d.kind === "offline" || d.kind === "server" ? "bad" : d.kind === "forbidden" ? "unk" : "warn";
  return (
    <div className={`notice notice--${tone}`} role="alert">
      <div className="notice__t">
        <Icon name={d.kind === "offline" ? "link" : d.kind === "forbidden" ? "shield" : "alert"} size={14} />
        <strong>{d.title}</strong>
        {!compact ? <span className="notice__code">{d.code}</span> : null}
      </div>
      <div className="notice__m">{d.message}</div>
      {d.checks.length ? (
        <ul className="checks checks--tight">
          {d.checks.map((c, i) => (
            <li key={`${c.check}-${c.drone ?? ""}-${i}`}>
              <CheckBadge status={c.status} />
              <span className="checks__n">
                {c.drone ? `${c.drone} · ` : ""}
                {humanize(c.check)}
              </span>
              <span className="checks__r">{c.reason ?? ""}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {d.fields.length ? (
        <ul className="notice__fields">
          {d.fields.map((f, i) => (
            <li key={i}>
              {f.field ? <code>{f.field}</code> : null} {f.message}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export function Notice({
  tone = "info",
  icon,
  title,
  children,
}: {
  tone?: "info" | "ok" | "warn" | "bad" | "unk";
  icon?: IconName;
  title?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className={`notice notice--${tone}`}>
      {title ? (
        <div className="notice__t">
          <Icon name={icon ?? (tone === "ok" ? "check" : tone === "info" ? "activity" : "alert")} size={14} />
          <strong>{title}</strong>
        </div>
      ) : null}
      {children ? <div className="notice__m">{children}</div> : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Badges                                                                     */
/* -------------------------------------------------------------------------- */

export function humanize(code: string): string {
  return code.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase());
}

export function CheckBadge({ status }: { status: string }) {
  const tone: Tone = status === "PASS" ? "ok" : status === "WARN" ? "warn" : status === "FAIL" ? "bad" : "unknown";
  return <Chip tone={tone}>{status || "UNKNOWN"}</Chip>;
}

/** Command lifecycle states. Only COMPLETED is success. */
export function commandTone(state: string): Tone {
  switch (state) {
    case "COMPLETED":
      return "ok";
    case "ACKNOWLEDGED":
    case "STATE_CHANGED":
    case "COMMAND_REQUESTED":
    case "SENT_TO_MAVSDK":
    case "SENT_TO_AUTOPILOT":
    case "SENT_TO_PX4":
      return "info";
    case "REJECTED":
    case "FAILED":
    case "TIMEOUT":
      return "bad";
    default:
      return "unknown";
  }
}

const COMMAND_HINT: Record<string, string> = {
  COMMAND_REQUESTED: "Recorded by the GCS; not yet sent",
  SENT_TO_MAVSDK: "Handed to the MAVLink transport",
  SENT_TO_AUTOPILOT: "Transmitted; no acknowledgement yet",
  SENT_TO_PX4: "Transmitted; no acknowledgement yet (recorded before 2026-11-25)",
  ACKNOWLEDGED: "The autopilot accepted it. Compliance not yet observed — this is NOT completion",
  STATE_CHANGED: "Partial evidence of compliance observed",
  COMPLETED: "Compliance observed in live telemetry",
  TIMEOUT: "No acknowledgement within the timeout",
  REJECTED: "Refused (by GCS preconditions or by the autopilot)",
  FAILED: "Failed to send or execute",
  UNKNOWN: "Acknowledged, but compliance was never observed",
};

export function CommandState({ state }: { state: string }) {
  return (
    <Chip tone={commandTone(state)} title={COMMAND_HINT[state] ?? state}>
      {state === "COMMAND_REQUESTED" ? "REQUESTED" : state}
    </Chip>
  );
}

export function missionTone(state: string | null | undefined): Tone {
  switch (state) {
    case "SEARCHING":
    case "SURVIVOR_RESPONSE":
    case "DELIVERY":
    case "TAKEOFF":
    case "ARMING":
      return "ok";
    case "PAUSED":
    case "RTL":
    case "PRECHECK":
    case "ABORTING":
      return "warn";
    case "EMERGENCY":
    case "FAILED":
    case "PARTIAL_ABORT_FAILURE":
    case "ABORTED":
      return "bad";
    case "READY":
    case "DRAFT":
      return "info";
    default:
      return "neutral";
  }
}

export function MissionStateChip({ state }: { state: string | null | undefined }) {
  if (!state) return <Chip tone="neutral">NO MISSION</Chip>;
  return <Chip tone={missionTone(state)}>{state.replace(/_/g, " ")}</Chip>;
}

/* -------------------------------------------------------------------------- */
/* Dialogs                                                                    */
/* -------------------------------------------------------------------------- */

export function Modal({
  title,
  onClose,
  children,
  footer,
  width = 520,
  closeOnEscape = true,
}: {
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  width?: number;
  closeOnEscape?: boolean;
}) {
  const id = useId();
  const ref = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const [portalNode] = useState(() => document.createElement("div"));

  useLayoutEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    document.body.appendChild(portalNode);
    const background = Array.from(document.body.children)
      .filter((element): element is HTMLElement => element instanceof HTMLElement && element !== portalNode)
      .map((element) => ({ element, inert: element.inert }));
    for (const entry of background) entry.element.inert = true;

    const focusables = () => Array.from(ref.current?.querySelectorAll<HTMLElement>(
      'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
    ) ?? []).filter((el) => !el.hidden && el.getAttribute("aria-hidden") !== "true" && el.getClientRects().length > 0);
    const dialog = ref.current;
    const initial = focusables()[0] ?? dialog;
    initial?.focus();

    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && closeOnEscape) {
        event.preventDefault();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !dialog) return;
      const items = focusables();
      if (items.length === 0) {
        event.preventDefault();
        dialog.focus();
        return;
      }
      const first = items[0]!;
      const last = items[items.length - 1]!;
      if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        event.preventDefault();
        first.focus();
      }
    };
    dialog?.addEventListener("keydown", onKey);

    return () => {
      dialog?.removeEventListener("keydown", onKey);
      for (const entry of background) entry.element.inert = entry.inert;
      portalNode.remove();
      if (opener?.isConnected && !opener.closest("[inert]")) opener.focus();
    };
  }, [portalNode, closeOnEscape]);

  return createPortal(
    <div className="modal" role="presentation" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="modal__card" role="dialog" aria-modal="true" aria-labelledby={id} style={{ maxWidth: width }} ref={ref} tabIndex={-1}>
        <header className="modal__h">
          <h2 id={id}>{title}</h2>
          <button type="button" className="iconbtn" onClick={onClose} aria-label="Close">
            <Icon name="close" size={15} />
          </button>
        </header>
        <div className="modal__b">{children}</div>
        {footer ? <footer className="modal__f">{footer}</footer> : null}
      </div>
    </div>,
    portalNode,
  );
}

/**
 * Confirmation for consequential actions. When `reasonLabel` is given a
 * reason must be typed (the backend records it in the audit log), and every
 * `acknowledgements` box must be ticked before the action is enabled.
 */
export function ConfirmDialog({
  title,
  body,
  confirmLabel,
  variant = "primary",
  reasonLabel,
  reasonMin = 3,
  acknowledgements = [],
  busy,
  error,
  onConfirm,
  onClose,
}: {
  title: string;
  body: ReactNode;
  confirmLabel: string;
  variant?: ButtonVariant;
  reasonLabel?: string;
  reasonMin?: number;
  acknowledgements?: string[];
  busy?: boolean;
  error?: ApiError | null;
  onConfirm: (reason: string) => void;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const [ticked, setTicked] = useState<boolean[]>(() => acknowledgements.map(() => false));
  const reasonOk = !reasonLabel || reason.trim().length >= reasonMin;
  const allTicked = ticked.every(Boolean);
  const blocked = !reasonOk
    ? `Enter a reason of at least ${reasonMin} characters.`
    : !allTicked
      ? "Tick every acknowledgement to continue."
      : null;

  return (
    <Modal
      title={title}
      onClose={onClose}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant={variant} busy={busy} disabledReason={blocked} onClick={() => onConfirm(reason.trim())}>
            {confirmLabel}
          </Button>
        </>
      }
    >
      <div className="stack">
        <div className="modal__text">{body}</div>
        {acknowledgements.length ? (
          <div className="acks">
            {acknowledgements.map((text, i) => (
              <label key={i} className="ack">
                <input
                  type="checkbox"
                  checked={ticked[i] ?? false}
                  onChange={(e) => setTicked((prev) => prev.map((v, j) => (j === i ? e.target.checked : v)))}
                />
                <span>{text}</span>
              </label>
            ))}
          </div>
        ) : null}
        {reasonLabel ? (
          <Field label={reasonLabel} hint="Written to the audit log with your name.">
            <textarea
              className="in"
              rows={3}
              value={reason}
              maxLength={255}
              onChange={(e) => setReason(e.target.value)}
            />
          </Field>
        ) : null}
        <ErrorNotice error={error ?? null} />
      </div>
    </Modal>
  );
}

/* -------------------------------------------------------------------------- */
/* Forms                                                                      */
/* -------------------------------------------------------------------------- */

export function Field({
  label,
  hint,
  error,
  children,
  inline = false,
}: {
  label: ReactNode;
  hint?: ReactNode;
  error?: string | null;
  children: ReactNode;
  inline?: boolean;
}) {
  return (
    <label className={`field ${inline ? "field--inline" : ""} ${error ? "field--bad" : ""}`}>
      <span className="field__l">{label}</span>
      {children}
      {error ? <span className="field__e">{error}</span> : hint ? <span className="field__h">{hint}</span> : null}
    </label>
  );
}

/** Parse a numeric input. Empty is null (not zero); garbage is NaN. */
export function parseNumber(text: string): number | null {
  const t = text.trim();
  if (t === "") return null;
  const n = Number(t);
  return Number.isFinite(n) ? n : Number.NaN;
}

/* -------------------------------------------------------------------------- */
/* Layout bits                                                                */
/* -------------------------------------------------------------------------- */

export function Tabs<T extends string>({
  tabs,
  value,
  onChange,
  idPrefix,
  ariaLabel,
}: {
  tabs: { id: T; label: ReactNode; count?: number | null }[];
  value: T;
  onChange: (id: T) => void;
  idPrefix: string;
  ariaLabel: string;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  return (
    <div className="tabs" role="tablist" aria-label={ariaLabel} aria-orientation="horizontal">
      {tabs.map((t) => (
        <button
          key={t.id}
          type="button"
          role="tab"
          id={`${idPrefix}-tab-${t.id}`}
          aria-controls={`${idPrefix}-panel`}
          aria-selected={t.id === value}
          tabIndex={t.id === value ? 0 : -1}
          ref={(element) => { refs.current[tabs.indexOf(t)] = element; }}
          onKeyDown={(event) => {
            const current = tabs.findIndex((tab) => tab.id === t.id);
            const next = tabTargetIndex(event.key, current, tabs.length);
            if (next === null) return;
            event.preventDefault();
            refs.current[next]?.focus();
            onChange(tabs[next]!.id);
          }}
          className={`tabs__t ${t.id === value ? "tabs__t--on" : ""}`}
          onClick={() => onChange(t.id)}
        >
          {t.label}
          {typeof t.count === "number" ? <span className="tabs__n">{t.count}</span> : null}
        </button>
      ))}
    </div>
  );
}

export function TabPanel<T extends string>({
  idPrefix,
  value,
  className = "",
  children,
}: {
  idPrefix: string;
  value: T;
  className?: string;
  children: ReactNode;
}) {
  return <div id={`${idPrefix}-panel`} className={className} role="tabpanel" aria-labelledby={`${idPrefix}-tab-${value}`} tabIndex={0}>{children}</div>;
}

export function KV({ rows }: { rows: [ReactNode, ReactNode][] }) {
  return (
    <dl className="kv">
      {rows.map(([k, v], i) => (
        <div className="kv__r" key={i}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Section({
  title,
  actions,
  children,
  icon,
  className = "",
  flush = false,
}: {
  title: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  icon?: IconName;
  className?: string;
  flush?: boolean;
}) {
  return (
    <section className={`sec ${className}`}>
      <header className="sec__h">
        <h3>
          {icon ? <Icon name={icon} size={13} /> : null}
          {title}
        </h3>
        {actions ? <div className="sec__a">{actions}</div> : null}
      </header>
      <div className={flush ? "sec__b sec__b--flush" : "sec__b"}>{children}</div>
    </section>
  );
}

/** Freshness of a REST snapshot, so a stale panel is never mistaken for live. */
export function Updated({ at, error, loading }: { at: Date | null; error?: ApiError | null; loading?: boolean }) {
  if (error && at) {
    return (
      <span className="upd upd--bad" title={error.message}>
        refresh failed · showing {at.toLocaleTimeString([], { hour12: false })}
      </span>
    );
  }
  if (error) return <span className="upd upd--bad">unavailable</span>;
  if (!at) return <span className="upd">{loading ? "loading…" : "—"}</span>;
  return <span className="upd">as of {at.toLocaleTimeString([], { hour12: false })}</span>;
}

export function Loading({ label = "Loading" }: { label?: string }) {
  return (
    <div className="loading">
      <span className="spin" aria-hidden="true" /> {label}…
    </div>
  );
}

export function fmtTime(iso: string | null | undefined, withDate = false): string {
  if (!iso) return "--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "--";
  const time = d.toLocaleTimeString([], { hour12: false });
  return withDate ? `${d.toLocaleDateString([], { day: "2-digit", month: "short" })} ${time}` : time;
}

export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "--";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function fmtCoord(value: number | null | undefined, digits = 6): string {
  return value === null || value === undefined ? "--" : value.toFixed(digits);
}

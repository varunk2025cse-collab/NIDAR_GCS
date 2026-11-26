/**
 * Flight instruments for one aircraft: a heading rose between a ground-speed
 * tape and an altitude tape, with the discrete states underneath.
 *
 * Every instrument is driven only by the fleet card. A reading with no data
 * draws an empty, hatched instrument labelled NO DATA (never a needle parked
 * at zero), and a stale reading is dimmed and tagged STALE. The fleet feed
 * carries no roll or pitch, so there is deliberately no attitude indicator.
 */

import { useId } from "react";
import { type HeadingReference, headingTag, headingVerified } from "../lib/heading";
import type { DroneCard, Freshness } from "../api/types";
import { readiness } from "../lib/aircraft";
import { useLiveAge } from "../state/store";
import { Icon, roleIcon } from "./common/Icon";
import { Chip, Meter, Value, formatAge } from "./primitives";

type Quality = "ok" | "stale" | "missing";

function quality(value: number | null | undefined, status: Freshness): Quality {
  if (value === null || value === undefined || !Number.isFinite(value) || status === "NO_DATA") return "missing";
  return status === "STALE" ? "stale" : "ok";
}

/* -------------------------------------------------------------------------- */
/* heading rose                                                               */
/* -------------------------------------------------------------------------- */

/** Cardinal points, each with its own colour (N red, as on a magnetic compass). */
const CARDINAL: Record<number, string> = { 0: "n", 90: "e", 180: "s", 270: "w" };

const ROSE_LABELS: [number, string][] = [
  [0, "N"],
  [30, "3"],
  [60, "6"],
  [90, "E"],
  [120, "12"],
  [150, "15"],
  [180, "S"],
  [210, "21"],
  [240, "24"],
  [270, "W"],
  [300, "30"],
  [330, "33"],
];

export function HeadingRose({
  value,
  status,
  reference,
  reason,
  size = 132,
}: {
  value: number | null;
  status: Freshness;
  reference?: HeadingReference | null;
  reason?: string | null;
  size?: number;
}) {
  const q = quality(value, status);
  const verified = headingVerified(reference);
  const refTag = headingTag(reference) ?? "";
  const refWhy = reason ?? (reference === "NO_COMPASS" ? "the autopilot reports no usable compass" : "compass health not reported");
  const r = size / 2;
  const hdg = q === "missing" ? 0 : (((value as number) % 360) + 360) % 360;
  const shown = String(Math.round(hdg) % 360).padStart(3, "0");
  const ticks = [];
  for (let d = 0; d < 360; d += 5) {
    const len = d % 30 === 0 ? 9 : d % 10 === 0 ? 6 : 3;
    ticks.push(
      <line
        key={d}
        x1={0}
        y1={-(r - 5)}
        x2={0}
        y2={-(r - 5 - len)}
        transform={`rotate(${d})`}
        className={d % 90 === 0 ? `rose__tk rose__tk--maj rose__tk--${CARDINAL[d]}` : d % 30 === 0 ? "rose__tk rose__tk--maj" : "rose__tk"}
      />,
    );
  }
  return (
    <div
      className={`rose rose--${q} ${q !== "missing" && !verified ? "rose--unverified" : ""}`}
      role="img"
      aria-label={
        q === "missing"
          ? "Heading: no data"
          : `Heading ${shown} degrees${q === "stale" ? ", stale" : ""}${verified ? "" : `, ${refTag.toLowerCase()}: gyro estimate, not a compass bearing`}`
      }
      title={
        q === "missing"
          ? "No heading telemetry"
          : !verified
            ? `Gyro/EKF heading estimate, not a compass bearing: ${refWhy}. It drifts and is not referenced to north.`
            : q === "stale"
              ? "Last known heading; no longer fresh"
              : "Compass heading from the autopilot"
      }
    >
      <svg viewBox={`${-r} ${-r} ${size} ${size}`} width={size} height={size} aria-hidden="true">
        <circle r={r - 2} className="rose__bezel" />
        {q === "missing" ? (
          <circle r={r - 16} className="rose__void" />
        ) : (
          <g transform={`rotate(${-hdg})`}>
            {ticks}
            {ROSE_LABELS.map(([d, t]) => (
              <text
                key={d}
                transform={`rotate(${d}) translate(0 ${-(r - 24)})`}
                className={`rose__lb ${d % 90 === 0 ? `rose__lb--card rose__lb--${CARDINAL[d]}` : ""}`}
              >
                {t}
              </text>
            ))}
          </g>
        )}
        <path d={`M0 ${-(r - 13)} L-6 ${-(r + 1)} L6 ${-(r + 1)} Z`} className="rose__lubber" />
      </svg>
      <div className="rose__val">
        {q === "missing" ? (
          <span className="rose__nd">NO DATA</span>
        ) : (
          <>
            <span className="rose__n">{shown}°</span>
          </>
        )}
      </div>
      <span className="rose__cap">HDG</span>
      {/* Badges sit below the dial, never over the ring's numbers. */}
      {q !== "missing" && (!verified || q === "stale") ? (
        <div className="rose__badges">
          {!verified ? <span className="rose__ref">{refTag}</span> : null}
          {q === "stale" ? <span className="rose__tag">STALE</span> : null}
        </div>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* tape                                                                       */
/* -------------------------------------------------------------------------- */

export function Tape({
  label,
  value,
  status,
  unit,
  minor,
  major,
  span,
  digits = 0,
  side = "left",
  foot,
}: {
  label: string;
  value: number | null;
  status: Freshness;
  unit: string;
  /** Distance between small ticks. */
  minor: number;
  /** Labelled ticks; a whole multiple of `minor`. */
  major: number;
  /** Range of values visible on the tape. */
  span: number;
  digits?: number;
  /** Which edge carries the scale. */
  side?: "left" | "right";
  foot?: React.ReactNode;
}) {
  const hatch = useId();
  const q = quality(value, status);
  const W = 74;
  const H = 168;
  const mid = H / 2;
  const perPx = H / span;
  const every = Math.max(1, Math.round(major / minor));
  const edge = side === "left" ? 0 : W;
  const dir = side === "left" ? 1 : -1;
  const marks = [];
  if (q !== "missing") {
    const v = value as number;
    const from = Math.ceil((v - span / 2) / minor);
    const to = Math.floor((v + span / 2) / minor);
    for (let i = from; i <= to; i++) {
      const m = i * minor;
      const y = mid - (m - v) * perPx;
      const isMajor = i % every === 0;
      marks.push(
        <g key={i}>
          <line x1={edge} x2={edge + dir * (isMajor ? 12 : 6)} y1={y} y2={y} className={isMajor ? "tape__tk tape__tk--maj" : "tape__tk"} />
          {isMajor ? (
            <text x={edge + dir * 16} y={y} className="tape__lb" textAnchor={side === "left" ? "start" : "end"}>
              {m.toFixed(0)}
            </text>
          ) : null}
        </g>,
      );
    }
  }
  const box = 24;
  return (
    <div className={`tape tape--${q} tape--${side}`} role="img" aria-label={q === "missing" ? `${label}: no data` : `${label} ${(value as number).toFixed(digits)} ${unit}${q === "stale" ? ", stale" : ""}`}>
      <span className="tape__cap">
        {label} <small>{unit}</small>
      </span>
      <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} aria-hidden="true">
        <defs>
          <pattern id={hatch} width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <line x1="0" y1="0" x2="0" y2="6" className="tape__hatch" />
          </pattern>
        </defs>
        <rect x={0.5} y={0.5} width={W - 1} height={H - 1} rx={5} className="tape__bg" />
        {q === "missing" ? <rect x={0.5} y={0.5} width={W - 1} height={H - 1} rx={5} fill={`url(#${hatch})`} /> : marks}
        {q !== "missing" ? (
          <g className="tape__box">
            <path
              d={
                side === "left"
                  ? `M${W - 2} ${mid - box / 2} H14 L6 ${mid} L14 ${mid + box / 2} H${W - 2} Z`
                  : `M2 ${mid - box / 2} H${W - 14} L${W - 6} ${mid} L${W - 14} ${mid + box / 2} H2 Z`
              }
            />
            <text x={side === "left" ? W - 8 : 8} y={mid} textAnchor={side === "left" ? "end" : "start"} className="tape__v">
              {(value as number).toFixed(digits)}
            </text>
          </g>
        ) : (
          <text x={W / 2} y={mid} textAnchor="middle" className="tape__nd">
            NO DATA
          </text>
        )}
      </svg>
      <span className="tape__foot">{q === "stale" ? <span className="tape__tag">STALE</span> : foot}</span>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* cluster                                                                    */
/* -------------------------------------------------------------------------- */

function VerticalSpeed({ card }: { card: DroneCard }) {
  const q = quality(card.vertical_speed_mps, card.speed_status);
  if (q === "missing") return <span className="muted">V/S --</span>;
  const vs = card.vertical_speed_mps as number;
  const arrow = Math.abs(vs) < 0.1 ? "•" : vs > 0 ? "▲" : "▼";
  return (
    <span className="mono" title="Vertical speed">
      V/S {arrow} {Math.abs(vs).toFixed(1)}
    </span>
  );
}

export function AircraftInstruments({ card, onClose }: { card: DroneCard; onClose?: () => void }) {
  const age = useLiveAge(card.drone_id);
  const ready = readiness(card);
  return (
    <section className="inst" aria-label={`${card.drone_id} instruments`}>
      <header className="inst__h">
        <Icon name={roleIcon(card.role)} size={15} />
        <strong>{card.drone_id}</strong>
        <small>{card.role}</small>
        <Chip tone={ready.tone} title={ready.why}>
          {ready.label}
        </Chip>
        <span className="inst__age" title="Time since the last message from this aircraft">
          {age === null ? "never heard" : formatAge(age)}
        </span>
        {onClose ? (
          <button type="button" className="iconbtn inst__x" onClick={onClose} aria-label="Close instruments" title="Close instruments">
            <Icon name="close" size={13} />
          </button>
        ) : null}
      </header>
      <div className="inst__pfd">
        <Tape label="GS" unit="m/s" value={card.ground_speed_mps} status={card.speed_status} minor={1} major={5} span={20} digits={1} side="right" />
        <HeadingRose value={card.heading_deg} status={card.heading_status} reference={card.heading_reference} reason={card.heading_reference_reason} />
        <Tape
          label="ALT"
          unit="m rel"
          value={card.altitude_relative_m}
          status={card.position_status}
          minor={2}
          major={10}
          span={60}
          digits={1}
          side="left"
          foot={<VerticalSpeed card={card} />}
        />
      </div>
      <dl className="inst__grid">
        <div>
          <dt>Mode</dt>
          <dd>
            <Value value={card.flight_mode} status={card.flight_mode_status} />
          </dd>
        </div>
        <div>
          <dt>Armed</dt>
          <dd>
            <Value value={card.armed} status={card.armed_status} />
          </dd>
        </div>
        <div>
          <dt>In air</dt>
          <dd>
            <Value value={card.in_air} status={card.in_air_status} />
          </dd>
        </div>
        <div>
          <dt>GPS</dt>
          <dd>
            <Value value={card.gps_fix} status={card.gps_status} />
            {card.satellites !== null && card.gps_status !== "NO_DATA" ? <small className="muted"> · {card.satellites} sats</small> : null}
          </dd>
        </div>
        <div className="inst__batt">
          <dt>Battery</dt>
          <dd>
            <Value value={card.battery_percent} status={card.battery_status} unit="%" />
            {card.battery_voltage_v !== null && card.battery_status !== "NO_DATA" ? <small className="muted"> · {card.battery_voltage_v.toFixed(1)} V</small> : null}
            <Meter percent={card.battery_percent} status={card.battery_status} />
          </dd>
        </div>
      </dl>
    </section>
  );
}

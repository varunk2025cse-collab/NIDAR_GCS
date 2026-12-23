/**
 * The primary flight display of the Flight data workspace: attitude, ground
 * speed, altitude, climb rate and heading in one instrument, laid out the way
 * a Mission Planner HUD is, driven only by Readings from lib/hud.ts.
 *
 * Rules (shared with the rest of the workspace):
 *  - NO DATA / UNAVAILABLE draws an empty element with that word, never a
 *    level horizon, a zero speed or a needle at zero.
 *  - STALE is greyed and labelled STALE.
 *  - Ground speed is the speed tape. Airspeed has its own box with its source
 *    (MEASURED / ESTIMATE / SOURCE UNVERIFIED) and is never drawn on the tape.
 *  - No CSS transitions: a frozen value must look frozen.
 */
import { useId, type ReactNode } from "react";
import { AIRSPEED_LABEL, PITCH_PX_PER_DEG, horizonTransform, type HudModel, type Reading } from "../lib/hud";

const W = 640;
const H = 400;
const CX = 320;
const CY = 200;

function word(r: Reading<unknown>): string | null {
  if (r.state === "UNAVAILABLE") return "UNAVAILABLE";
  if (r.state === "NO DATA" || r.value === null) return "NO DATA";
  return null;
}

const CARDINAL: Record<number, string> = { 0: "N", 45: "NE", 90: "E", 135: "SE", 180: "S", 225: "SW", 270: "W", 315: "NW" };

export interface PfdProps {
  m: HudModel;
  /** COMPASS / NO_COMPASS / UNKNOWN, from the fleet card. */
  headingReference: string;
  /** Shown across the horizon when the link or the feed is not live. */
  banner: { text: string; tone: "bad" | "warn" } | null;
}

export function PrimaryFlightDisplay({ m, headingReference, banner }: PfdProps) {
  const uid = useId().replace(/:/g, "");
  const t = horizonTransform(m.roll.value, m.pitch.value);
  const attWord = word(m.roll) ?? word(m.pitch) ?? (t === null ? "OUT OF RANGE" : null);
  const attStale = m.roll.state === "STALE" || m.pitch.state === "STALE";
  const label = attWord
    ? `Primary flight display. Attitude ${attWord.toLowerCase()}`
    : `Primary flight display. Roll ${(m.roll.value as number).toFixed(1)} degrees, pitch ${(m.pitch.value as number).toFixed(1)} degrees${attStale ? ", stale" : ""}`;

  const ladder: ReactNode[] = [];
  for (let p = -40; p <= 40; p += 5) {
    if (p === 0) continue;
    const y = -p * PITCH_PX_PER_DEG;
    const major = p % 10 === 0;
    const w = major ? 44 : 20;
    ladder.push(
      <g key={p}>
        <line x1={-w} x2={w} y1={y} y2={y} className="pfd__rung" />
        {major ? (
          <>
            <text x={-w - 6} y={y} className="pfd__rungnum" textAnchor="end">{Math.abs(p)}</text>
            <text x={w + 6} y={y} className="pfd__rungnum" textAnchor="start">{Math.abs(p)}</text>
          </>
        ) : null}
      </g>,
    );
  }

  return (
    <figure className="pfd" role="img" aria-label={label}>
      <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        <defs>
          <clipPath id={`${uid}-frame`}><rect width={W} height={H} rx={6} /></clipPath>
          <linearGradient id={`${uid}-sky`} x1="0" y1="1" x2="0" y2="0">
            <stop offset="0" stopColor="#7fb8e6" />
            <stop offset="1" stopColor="#2f78c4" />
          </linearGradient>
          <linearGradient id={`${uid}-gnd`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#9a7448" />
            <stop offset="1" stopColor="#5f4426" />
          </linearGradient>
          <pattern id={`${uid}-void`} width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="12" height="12" className="pfd__voidbg" />
            <line x1="0" y1="0" x2="0" y2="12" className="pfd__voidline" />
          </pattern>
        </defs>

        <g clipPath={`url(#${uid}-frame)`}>
          {/* attitude */}
          {t ? (
            <g className={attStale ? "pfd__stale" : undefined} transform={`translate(${CX} ${CY}) rotate(${t.rotate}) translate(0 ${t.translateY})`} data-testid="adi-horizon">
              <rect x={-2 * W} y={-3 * H} width={4 * W} height={3 * H} fill={`url(#${uid}-sky)`} />
              <rect x={-2 * W} y={0} width={4 * W} height={3 * H} fill={`url(#${uid}-gnd)`} />
              <line x1={-2 * W} x2={2 * W} y1={0} y2={0} className="pfd__horizon" />
              {ladder}
            </g>
          ) : (
            <rect width={W} height={H} fill={`url(#${uid}-void)`} />
          )}

          {/* bank scale fixed to the case, pointer turns with the horizon */}
          <g transform={`translate(${CX} ${CY})`}>
            <path d="M -121.2 -70 A 140 140 0 0 1 121.2 -70" className="pfd__arc" />
            {[-60, -45, -30, -20, -10, 0, 10, 20, 30, 45, 60].map((b) => (
              <line key={b} x1={0} x2={0} y1={-140} y2={b % 30 === 0 ? -154 : -148} transform={`rotate(${b})`} className="pfd__banktick" />
            ))}
            <path d="M0 -140 l-7 -12 h14 z" className="pfd__bankref" />
            {t ? <path d="M0 -138 l-7 12 h14 z" transform={`rotate(${t.rotate})`} className="pfd__bankptr" /> : null}
            {/* aircraft symbol */}
            <path d="M-96 0 h52 l12 14 l12 -14 M96 0 h-52 l-12 14 l-12 -14" className="pfd__wings-o" />
            <path d="M-96 0 h52 l12 14 l12 -14 M96 0 h-52 l-12 14 l-12 -14" className="pfd__wings" />
            <circle r={4} className="pfd__dot" />
          </g>
          {attWord ? <text x={CX} y={CY + 52} className="pfd__void" textAnchor="middle">ATTITUDE {attWord}</text> : null}
          {!attWord && attStale ? <text x={CX} y={CY + 52} className="pfd__tag pfd__tag--stale" textAnchor="middle">ATTITUDE STALE</text> : null}

          <HeadingTape uid={uid} r={m.heading} reference={headingReference} />

          <VTape uid={`${uid}-gs`} x={12} r={m.ground_speed} pxPerUnit={9} minor={1} major={5} digits={1} min={0} pointer="right" label="GS" unit="m/s" />
          <AirspeedBox m={m} />

          <VTape uid={`${uid}-alt`} x={W - 12 - 78} r={m.altitude_rel} pxPerUnit={4} minor={2} major={10} digits={1} pointer="left" label="ALT" unit="m rel" />
          <ClimbBar r={m.vertical_speed} x={W - 12 - 78 - 22} />

          {/* mode / armed, top left; air state, top right */}
          <ModeBlock m={m} />

          {/* bottom status strip */}
          <g>
            <rect x={0} y={H - 34} width={W} height={34} className="pfd__strip" />
            <text x={12} y={H - 13} className="pfd__stripText">
              <tspan className="pfd__k">GPS </tspan>
              <tspan className={m.gps_fix.value === null ? "pfd__nd" : m.gps_fix.state === "STALE" ? "pfd__stv" : undefined}>{m.gps_fix.value ?? word(m.gps_fix)}</tspan>
              <tspan className="pfd__k">  SATS </tspan>
              <tspan className={m.satellites.value === null ? "pfd__nd" : undefined}>{m.satellites.value === null ? "--" : m.satellites.value.toFixed(0)}</tspan>
              <tspan className="pfd__k">  HDOP </tspan>
              <tspan className={m.hdop_m.value === null ? "pfd__nd" : undefined}>{m.hdop_m.value === null ? "--" : m.hdop_m.value.toFixed(1)}</tspan>
            </text>
            <text x={W - 12} y={H - 13} className="pfd__stripText" textAnchor="end">
              <tspan className="pfd__k">BAT </tspan>
              <tspan className={m.battery_voltage.value === null ? "pfd__nd" : m.battery_voltage.state === "STALE" ? "pfd__stv" : undefined}>{m.battery_voltage.value === null ? "-- V" : `${m.battery_voltage.value.toFixed(2)} V`}</tspan>
              <tspan>  </tspan>
              <tspan className={m.battery_current.value === null ? "pfd__nd" : undefined}>{m.battery_current.value === null ? "-- A" : `${m.battery_current.value.toFixed(1)} A`}</tspan>
              <tspan>  </tspan>
              <tspan className={m.battery_percent.value === null ? "pfd__nd" : undefined}>{m.battery_percent.value === null ? "--%" : `${m.battery_percent.value.toFixed(0)}%`}</tspan>
            </text>
          </g>

          {banner ? (
            <g>
              <rect x={CX - 170} y={CY - 92} width={340} height={30} rx={4} className={`pfd__banner pfd__banner--${banner.tone}`} />
              <text x={CX} y={CY - 72} textAnchor="middle" className="pfd__bannerText">{banner.text}</text>
            </g>
          ) : null}
        </g>
        <rect x={0.5} y={0.5} width={W - 1} height={H - 1} rx={6} className="pfd__frame" />
      </svg>
    </figure>
  );
}

function ModeBlock({ m }: { m: HudModel }) {
  const mode = m.flight_mode.value;
  const armed = m.armed.value;
  const air = m.in_air.value;
  const landed = m.landed_state.value;
  return (
    <g>
      <rect x={100} y={52} width={150} height={46} rx={4} className="pfd__box" />
      <text x={110} y={72} className={`pfd__mode ${mode === null ? "pfd__nd" : m.flight_mode.state === "STALE" ? "pfd__stv" : ""}`}>{mode ?? `MODE ${word(m.flight_mode)}`}</text>
      <text x={110} y={90} className={`pfd__armed ${armed === null ? "pfd__nd" : armed ? "pfd__armed--on" : "pfd__armed--off"}`}>
        {armed === null ? `ARMED ${word(m.armed)}` : armed ? "ARMED" : "DISARMED"}{m.armed.state === "STALE" ? " · STALE" : ""}
      </text>
      <rect x={W - 250} y={52} width={150} height={46} rx={4} className="pfd__box" />
      <text x={W - 110} y={72} textAnchor="end" className={`pfd__air ${air === null ? "pfd__nd" : ""}`}>
        {air === null ? `IN AIR ${word(m.in_air)}` : air ? "IN AIR" : "ON GROUND"}
      </text>
      <text x={W - 110} y={90} textAnchor="end" className={`pfd__sub ${landed === null ? "pfd__nd" : ""}`}>
        {landed === null ? "LANDED STATE --" : `LANDED STATE ${landed.replace(/^MAV_LANDED_STATE_/, "").replace(/_/g, " ")}`}
      </text>
    </g>
  );
}

function readoutClass(r: Reading<unknown>): string {
  return r.state === "STALE" ? "pfd__readout pfd__readout--stale" : "pfd__readout";
}

/** A vertical tape. pointer: which side the readout points to (towards the centre). */
function VTape({ uid, x, r, pxPerUnit, minor, major, digits, min, pointer, label, unit }: {
  uid: string; x: number; r: Reading; pxPerUnit: number; minor: number; major: number; digits: number; min?: number;
  pointer: "left" | "right"; label: string; unit: string;
}) {
  const top = 112;
  const h = 210;
  const w = 78;
  const cy = top + h / 2;
  const v = r.value;
  const empty = word(r);
  const ticks: ReactNode[] = [];
  if (v !== null) {
    const span = h / 2 / pxPerUnit;
    for (let u = Math.floor((v - span) / minor) * minor; u <= v + span; u += minor) {
      if (min !== undefined && u < min) continue;
      const y = cy - (u - v) * pxPerUnit;
      const isMajor = Math.abs(u % major) < 1e-9;
      const len = isMajor ? 14 : 8;
      const x1 = pointer === "right" ? x + w - len : x;
      ticks.push(
        <g key={u.toFixed(3)}>
          <line x1={x1} x2={x1 + len} y1={y} y2={y} className="pfd__tick" />
          {isMajor ? <text x={pointer === "right" ? x + w - 18 : x + 18} y={y} textAnchor={pointer === "right" ? "end" : "start"} className="pfd__ticknum">{u.toFixed(0)}</text> : null}
        </g>,
      );
    }
  }
  const bx = pointer === "right" ? x + 2 : x + 10;
  const box = pointer === "right"
    ? `M${bx} ${cy - 15} h62 l12 15 l-12 15 h-62 z`
    : `M${bx} ${cy} l12 -15 h62 v30 h-62 z`;
  return (
    <g>
      <text x={x + w / 2} y={top - 8} textAnchor="middle" className="pfd__tapelabel">{label} <tspan className="pfd__unit">{unit}</tspan></text>
      <clipPath id={uid}><rect x={x} y={top} width={w} height={h} /></clipPath>
      <rect x={x} y={top} width={w} height={h} rx={3} className="pfd__tape" />
      <g clipPath={`url(#${uid})`}>{ticks}</g>
      {empty ? (
        <text x={x + w / 2} y={cy} textAnchor="middle" className="pfd__void pfd__void--small">{empty}</text>
      ) : (
        <>
          <path d={box} className={readoutClass(r)} />
          <text x={pointer === "right" ? bx + 32 : bx + 44} y={cy} textAnchor="middle" className="pfd__readnum">{(v as number).toFixed(digits)}</text>
          {r.state === "STALE" ? <text x={x + w / 2} y={top + h - 12} textAnchor="middle" className="pfd__tag pfd__tag--stale">STALE</text> : null}
        </>
      )}
    </g>
  );
}

/** Airspeed with its source, never on the ground-speed tape. */
function AirspeedBox({ m }: { m: HudModel }) {
  const r = m.airspeed;
  const src = m.airspeed_source;
  const x = 12;
  const y = 346;
  const estimate = src !== "SENSOR";
  const text = r.state === "UNAVAILABLE" ? "UNAVAILABLE" : r.value === null || src === null ? "NO DATA" : `${r.value.toFixed(1)}`;
  return (
    <g>
      <title>{src ? AIRSPEED_LABEL[src].detail : "No airspeed reported (VFR_HUD). Ground speed is not substituted."}</title>
      <rect x={x} y={y - 15} width={176} height={22} rx={3} className={`pfd__as ${estimate ? "pfd__as--est" : ""}`} />
      <text x={x + 6} y={y} className="pfd__asText">
        <tspan className="pfd__k">AS </tspan>
        <tspan className={r.value === null ? "pfd__nd" : r.state === "STALE" ? "pfd__stv" : "pfd__asv"}>{text}</tspan>
        {r.value !== null && src ? <tspan className="pfd__assrc"> {AIRSPEED_LABEL[src].short}{r.state === "STALE" ? " · STALE" : ""}</tspan> : null}
      </text>
    </g>
  );
}

/** Climb rate, ±10 m/s full scale, as a bar from the zero line (MAVLink: positive up). */
function ClimbBar({ r, x }: { r: Reading; x: number }) {
  const top = 112;
  const h = 210;
  const cy = top + h / 2;
  const v = r.value;
  const full = 10;
  const y = v === null ? cy : cy - (Math.max(-full, Math.min(full, v)) / full) * (h / 2 - 4);
  return (
    <g>
      <rect x={x} y={top} width={16} height={h} rx={3} className="pfd__tape" />
      {[-10, -5, 0, 5, 10].map((k) => (
        <line key={k} x1={x} x2={x + (k === 0 ? 16 : 6)} y1={cy - (k / full) * (h / 2 - 4)} y2={cy - (k / full) * (h / 2 - 4)} className="pfd__tick" />
      ))}
      {v === null ? null : <rect x={x + 4} y={Math.min(y, cy)} width={8} height={Math.max(1, Math.abs(y - cy))} className={r.state === "STALE" ? "pfd__vsbar pfd__vsbar--stale" : "pfd__vsbar"} />}
      <text x={x + 8} y={top + h + 14} textAnchor="middle" className={`pfd__vsnum ${v === null ? "pfd__nd" : ""}`}>
        {v === null ? "V/S --" : `${v > 0 ? "▲" : v < 0 ? "▼" : ""}${Math.abs(v).toFixed(1)}`}
      </text>
    </g>
  );
}

function HeadingTape({ uid, r, reference }: { uid: string; r: Reading; reference: string }) {
  const x = 170;
  const w = 300;
  const y = 8;
  const h = 30;
  const cx = x + w / 2;
  const px = 3;
  const v = r.value === null ? null : ((r.value % 360) + 360) % 360;
  const empty = word(r);
  const ticks: ReactNode[] = [];
  if (v !== null) {
    for (let d = Math.floor((v - 55) / 5) * 5; d <= v + 55; d += 5) {
      const hx = cx + (d - v) * px;
      const n = ((d % 360) + 360) % 360;
      const major = n % 10 === 0;
      ticks.push(
        <g key={d}>
          <line x1={hx} x2={hx} y1={y + h} y2={y + h - (major ? 9 : 5)} className="pfd__tick" />
          {n % 30 === 0 || CARDINAL[n] ? (
            <text x={hx} y={y + 13} textAnchor="middle" className={CARDINAL[n] ? "pfd__card" : "pfd__ticknum"}>{CARDINAL[n] ?? (n / 10).toFixed(0)}</text>
          ) : null}
        </g>,
      );
    }
  }
  const refWord = reference === "COMPASS" ? "MAG" : reference === "NO_COMPASS" ? "GYRO EST" : "UNVERIFIED";
  return (
    <g>
      <clipPath id={`${uid}-hdg`}><rect x={x} y={y} width={w} height={h} /></clipPath>
      <rect x={x} y={y} width={w} height={h} rx={3} className="pfd__tape" />
      <g clipPath={`url(#${uid}-hdg)`}>{ticks}</g>
      {empty ? (
        <text x={cx} y={y + 20} textAnchor="middle" className="pfd__void pfd__void--small">HEADING {empty}</text>
      ) : (
        <>
          <path d={`M${cx - 26} ${y + h} h52 v18 h-20 l-6 6 l-6 -6 h-20 z`} className={readoutClass(r)} />
          <text x={cx} y={y + h + 10} textAnchor="middle" className="pfd__readnum pfd__readnum--hdg">{`${(v as number).toFixed(0).padStart(3, "0")}°`}</text>
          <text x={x + w + 8} y={y + 20} className={`pfd__hdgref ${reference === "COMPASS" ? "" : "pfd__hdgref--warn"}`}>{refWord}{r.state === "STALE" ? " · STALE" : ""}</text>
        </>
      )}
    </g>
  );
}

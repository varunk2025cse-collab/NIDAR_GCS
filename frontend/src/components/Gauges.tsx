/**
 * Round instrument gauges for the clean look (after ArduDeck's instrument
 * row; drawn here, no ArduDeck code or art).
 *
 * A gauge only draws a needle for a value the aircraft reported. With no
 * value it shows "--" and NO DATA and no needle; a stale value keeps its
 * needle in grey and says STALE. Nothing is filled in with zero.
 */
import { useId, type ReactNode } from "react";
import type { Freshness } from "../api/types";

type Band = { to: number; tone: "bad" | "warn" | "ok" | "info" };

const START = 150; // degrees, SVG frame (0 = +x, clockwise)
const SWEEP = 240;
const C = 60;
const R = 50;

function polar(angle: number, r: number): [number, number] {
  const a = (angle * Math.PI) / 180;
  return [C + r * Math.cos(a), C + r * Math.sin(a)];
}

function arc(a1: number, a2: number, r: number): string {
  const [x1, y1] = polar(a1, r);
  const [x2, y2] = polar(a2, r);
  return `M ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${a2 - a1 > 180 ? 1 : 0} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`;
}

function present(v: number | null | undefined, status: Freshness | null | undefined): v is number {
  return v !== null && v !== undefined && Number.isFinite(v) && status !== "NO_DATA";
}

function Frame({ label, state, children, title }: { label: string; state: "live" | "stale" | "none"; children: ReactNode; title?: string }) {
  return (
    <figure className={`gauge gauge--${state}`} title={title}>
      <svg viewBox="0 0 120 120" role="img" aria-label={title ?? label}>
        <circle className="gauge__face" cx={C} cy={C} r={58} />
        {children}
      </svg>
      <figcaption>{label}</figcaption>
    </figure>
  );
}

export function Dial({
  label,
  value,
  status,
  min,
  max,
  unit,
  digits = 0,
  bands = [],
  ticks = 5,
  center,
  sub,
  signed = false,
}: {
  label: string;
  value: number | null | undefined;
  status?: Freshness | null;
  min: number;
  max: number;
  unit: string;
  digits?: number;
  bands?: Band[];
  ticks?: number;
  /** Centre text when the needle value is missing but something else is known (e.g. volts). */
  center?: string | null;
  sub?: string | null;
  signed?: boolean;
}) {
  const has = present(value, status);
  const state = !has ? "none" : status === "STALE" ? "stale" : "live";
  const angleOf = (v: number) => START + (SWEEP * (Math.min(max, Math.max(min, v)) - min)) / (max - min);
  let from = min;
  const bandArcs = bands.map((b, i) => {
    const d = arc(angleOf(from), angleOf(b.to), R);
    from = b.to;
    return <path key={i} d={d} className={`gauge__band gauge__band--${b.tone}`} />;
  });
  const tickMarks = Array.from({ length: ticks + 1 }, (_, i) => {
    const v = min + ((max - min) * i) / ticks;
    const a = angleOf(v);
    const [x1, y1] = polar(a, R - 6);
    const [x2, y2] = polar(a, R - 12);
    const [tx, ty] = polar(a, R - 19);
    return (
      <g key={i}>
        <line x1={x1} y1={y1} x2={x2} y2={y2} className="gauge__tick" />
        {i === 0 || i === ticks ? null : <text x={tx} y={ty + 3} className="gauge__tl">{Math.round(v)}</text>}
      </g>
    );
  });
  const text = has ? `${signed && value > 0 ? "+" : ""}${value.toFixed(digits)}` : center ?? "--";
  // The pointer sits on the rim, so the centre stays free for the value.
  const [px1, py1] = has ? polar(angleOf(value), R + 3) : [C, C];
  const [px2, py2] = has ? polar(angleOf(value), R - 15) : [C, C];
  return (
    <Frame label={label} state={state} title={`${label}: ${has ? `${text} ${unit}` : center ?? "no data"}${state === "stale" ? " (stale)" : ""}`}>
      <path d={arc(START, START + SWEEP, R)} className="gauge__track" />
      {bandArcs}
      {tickMarks}
      {has ? <line x1={px1} y1={py1} x2={px2} y2={py2} className="gauge__needle" /> : null}
      <text x={C} y={C + 13} className="gauge__v">{text}</text>
      <text x={C} y={C + 25} className="gauge__u">{has ? unit : ""}</text>
      <text x={C} y={C + 44} className="gauge__u">{has ? (state === "stale" ? "STALE" : "") : sub ?? "NO DATA"}</text>
    </Frame>
  );
}

export function GpsRing({ satellites, fix, status }: { satellites: number | null; fix: string | null; status?: Freshness | null }) {
  const has = present(satellites, status);
  const state = !has ? "none" : status === "STALE" ? "stale" : "live";
  const lit = has ? Math.min(12, satellites) : 0;
  const quality = !fix ? "none" : /RTK/.test(fix) ? "ok" : /3D/.test(fix) ? "ok" : /2D/.test(fix) ? "warn" : "bad";
  const segs = Array.from({ length: 12 }, (_, i) => {
    const a1 = -90 + i * 30 + 3;
    const a2 = a1 + 24;
    return <path key={i} d={arc(a1, a2, R)} className={`gauge__seg ${i < lit ? `gauge__seg--${quality}` : ""}`} />;
  });
  const short = fix ? fix.replace(/_?FIX$/, "").replace(/_/g, " ") : "--";
  return (
    <Frame label="GPS" state={state} title={`GPS: ${has ? `${satellites} satellites, ${fix ?? "fix not reported"}` : "no data"}`}>
      {segs}
      <text x={C} y={C + 2} className={`gauge__big gauge__big--${has ? quality : "none"}`}>{has ? short : "--"}</text>
      <text x={C} y={C + 20} className="gauge__u">{has ? `${satellites} sats${state === "stale" ? " · STALE" : ""}` : "NO DATA"}</text>
    </Frame>
  );
}

export function HeadingRose({ heading, status }: { heading: number | null; status?: Freshness | null }) {
  const has = present(heading, status);
  const state = !has ? "none" : status === "STALE" ? "stale" : "live";
  const marks = Array.from({ length: 36 }, (_, i) => {
    const a = i * 10 - 90;
    const major = i % 9 === 0;
    const [x1, y1] = polar(a, R);
    const [x2, y2] = polar(a, R - (major ? 9 : i % 3 === 0 ? 6 : 3));
    return <line key={i} x1={x1} y1={y1} x2={x2} y2={y2} className={major ? "gauge__tick gauge__tick--major" : "gauge__tick"} />;
  });
  const letters = (["N", "E", "S", "W"] as const).map((l, i) => {
    const [x, y] = polar(i * 90 - 90, R - 17);
    return <text key={l} x={x} y={y + 4} className={`gauge__card ${l === "N" ? "gauge__card--n" : ""}`}>{l}</text>;
  });
  return (
    <Frame label={has ? `HDG ${String(Math.round(heading) % 360).padStart(3, "0")}°${state === "stale" ? " · STALE" : ""}` : "HDG · NO DATA"} state={state} title={`Heading: ${has ? `${Math.round(heading)}°` : "no data"}`}>
      <circle cx={C} cy={C} r={R} className="gauge__ring" />
      {marks}
      {letters}
      {has ? (
        <g transform={`rotate(${heading} ${C} ${C})`}>
          <path d={`M ${C} ${C - 20} L ${C + 8} ${C + 8} L ${C} ${C + 3} L ${C - 8} ${C + 8} Z`} className="gauge__plane" />
        </g>
      ) : null}
    </Frame>
  );
}

export function AttitudeBall({ roll, pitch, status }: { roll: number | null; pitch: number | null; status?: Freshness | null }) {
  const has = present(roll, status) && present(pitch, status);
  const state = !has ? "none" : status === "STALE" ? "stale" : "live";
  const k = 1.4; // px per degree of pitch
  const clip = `att-${useId().replace(/:/g, "")}`;
  return (
    <Frame label="ATT" state={state} title={has ? `Roll ${roll!.toFixed(1)}°, pitch ${pitch!.toFixed(1)}°` : "Attitude: no data"}>
      <defs>
        <clipPath id={clip}>
          <circle cx={C} cy={C} r={R} />
        </clipPath>
      </defs>
      <g clipPath={`url(#${clip})`}>
        {has ? (
          <g transform={`rotate(${-roll!} ${C} ${C}) translate(0 ${Math.max(-45, Math.min(45, pitch! * k))})`}>
            <rect x={-40} y={-140} width={200} height={200} className="gauge__sky" />
            <rect x={-40} y={C} width={200} height={200} className="gauge__ground" />
            <line x1={-40} y1={C} x2={160} y2={C} className="gauge__horizon" />
            {[-20, -10, 10, 20].map((p) => (
              <line key={p} x1={C - (Math.abs(p) === 10 ? 10 : 16)} x2={C + (Math.abs(p) === 10 ? 10 : 16)} y1={C - p * k} y2={C - p * k} className="gauge__pitch" />
            ))}
          </g>
        ) : (
          <rect x={0} y={0} width={120} height={120} className="gauge__nodata" />
        )}
      </g>
      <circle cx={C} cy={C} r={R} className="gauge__ring" />
      <path d={`M ${C - 22} ${C} L ${C - 8} ${C} L ${C - 4} ${C + 5} M ${C + 22} ${C} L ${C + 8} ${C} L ${C + 4} ${C + 5}`} className="gauge__wings" />
      <circle cx={C} cy={C} r={2.5} className="gauge__dot" />
      {!has ? <text x={C} y={C + 4} className="gauge__u">NO DATA</text> : null}
    </Frame>
  );
}

const BATTERY_BANDS: Band[] = [
  { to: 20, tone: "bad" },
  { to: 35, tone: "warn" },
  { to: 100, tone: "ok" },
];

export interface ClusterInput {
  batteryPercent: number | null;
  batteryVoltage: number | null;
  batteryStatus: Freshness;
  satellites: number | null;
  gpsFix: string | null;
  gpsStatus: Freshness;
  altitude: number | null;
  positionStatus: Freshness;
  groundSpeed: number | null;
  verticalSpeed: number | null;
  speedStatus: Freshness;
  heading: number | null;
  headingStatus: Freshness;
  roll?: number | null;
  pitch?: number | null;
  attitudeStatus?: Freshness | null;
}

/** The instrument row: battery, GPS, attitude, altitude, speed, climb, heading. */
export function InstrumentCluster({ v, attitude = true }: { v: ClusterInput; attitude?: boolean }) {
  const volts = v.batteryVoltage !== null && v.batteryStatus !== "NO_DATA" ? `${v.batteryVoltage.toFixed(1)}V` : null;
  return (
    <div className="gauges" role="group" aria-label="Instruments">
      <Dial label="BAT" value={v.batteryPercent} status={v.batteryStatus} min={0} max={100} unit="%" bands={BATTERY_BANDS} center={volts} sub={volts ? "% not reported" : null} />
      <GpsRing satellites={v.satellites} fix={v.gpsFix} status={v.gpsStatus} />
      {attitude ? <AttitudeBall roll={v.roll ?? null} pitch={v.pitch ?? null} status={v.attitudeStatus ?? (v.roll == null ? "NO_DATA" : "FRESH")} /> : null}
      <Dial label="ALT" value={v.altitude} status={v.positionStatus} min={0} max={120} unit="m rel" digits={1} ticks={6} />
      <Dial label="SPD" value={v.groundSpeed} status={v.speedStatus} min={0} max={20} unit="m/s" digits={1} ticks={4} />
      <Dial label="V/S" value={v.verticalSpeed} status={v.speedStatus} min={-5} max={5} unit="m/s" digits={1} ticks={4} signed bands={[{ to: -2, tone: "warn" }, { to: 2, tone: "info" }, { to: 5, tone: "warn" }]} />
      <HeadingRose heading={v.heading} status={v.headingStatus} />
    </div>
  );
}

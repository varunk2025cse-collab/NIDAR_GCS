import { fleetTelemetryLabel } from "../lib/operatorStatus";
import { safetyItems, type SafetyTone } from "../lib/safetyStrip";
import { useGcs } from "../state/store";

const TONE_WORD: Record<SafetyTone, string> = {
  ok: "normal",
  warn: "attention",
  fault: "fault",
  unknown: "unknown",
  info: "information",
};

/**
 * Permanent safety facts, rendered above every workspace and at every
 * viewport width (audit UX-01..04). Values come only from the backend; see
 * lib/safetyStrip.ts for the rules.
 */
export function SafetyStrip() {
  const gcs = useGcs();
  const items = safetyItems({
    safety: gcs.safety,
    cards: gcs.fleet,
    link: gcs.link,
    telemetry: fleetTelemetryLabel(gcs.fleet, gcs.link === "OPEN"),
  });
  return (
    <div className="envbar safety" role="group" aria-label="Safety status: execution, environment, aircraft, backend, telemetry">
      {items.map((item) => (
        <span
          key={item.key}
          className={`envbar__item safety__item safety__item--${item.key} envbar__item--${item.tone}`}
          title={item.detail}
        >
          <i className="safety__mark" aria-hidden="true" />
          <strong>{item.label}</strong>
          <b>{item.value}</b>
          <span className="sr-only">{`, ${TONE_WORD[item.tone]}. ${item.detail}`}</span>
        </span>
      ))}
      {gcs.backendError ? (
        <span className="envbar__error">REST snapshot request failed; retained data may be cached.</span>
      ) : null}
    </div>
  );
}

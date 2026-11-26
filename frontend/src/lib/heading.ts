/**
 * Heading presentation. A heading is a verified compass bearing only when the
 * backend reports ``heading_reference === "COMPASS"`` (compass present,
 * enabled, healthy and calibrated, with fresh health data). Anything else --
 * NO_COMPASS, UNKNOWN, or a missing field from an older backend -- is the
 * autopilot's gyro/EKF estimate and must never look like a bearing.
 */

export type HeadingReference = "COMPASS" | "NO_COMPASS" | "UNKNOWN";

export function headingVerified(reference: HeadingReference | null | undefined): boolean {
  return reference === "COMPASS";
}

/** The grey tag shown after an unverified heading, e.g. "050° · NO COMPASS". */
export function headingTag(reference: HeadingReference | null | undefined): string | null {
  if (headingVerified(reference)) return null;
  return reference === "NO_COMPASS" ? "NO COMPASS" : "UNVERIFIED";
}

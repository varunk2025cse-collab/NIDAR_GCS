/**
 * Turn a backend error into something an operator can act on.
 *
 * The backend's error envelope carries a code, a message and structured
 * details -- for a refused command, the failing precondition checks. Showing
 * only "Request failed" would leave the operator retrying blind; this keeps
 * the reason and the checks.
 */

import type { ApiError } from "../api/client";

export type ErrorKind =
  | "offline"
  | "unauthenticated"
  | "forbidden"
  | "notfound"
  | "conflict"
  | "validation"
  | "server"
  | "other";

export interface FailedCheck {
  check: string;
  status: string;
  reason: string | null;
  drone: string | null;
}

export interface DescribedError {
  kind: ErrorKind;
  title: string;
  message: string;
  code: string;
  checks: FailedCheck[];
  fields: { field: string; message: string }[];
  requestId: string | null;
}

export function describeError(error: ApiError): DescribedError {
  const kind: ErrorKind =
    error.status === 0
      ? "offline"
      : error.status === 401
        ? "unauthenticated"
        : error.status === 403
          ? "forbidden"
          : error.status === 404
            ? "notfound"
            : error.status === 409
              ? "conflict"
              : error.status === 422
                ? "validation"
                : error.status >= 500
                  ? "server"
                  : "other";

  const title = {
    offline: "GCS backend unreachable",
    unauthenticated: "Session expired",
    forbidden: "Not permitted for your role",
    notfound: "Not found",
    conflict: "Refused by the backend",
    validation: "Input rejected",
    server: "Backend error",
    other: "Request failed",
  }[kind];

  const details = (error.details ?? {}) as Record<string, unknown>;
  const checks: FailedCheck[] = [];
  const rawChecks = details["checks"];
  if (Array.isArray(rawChecks)) {
    for (const item of rawChecks) {
      if (!item || typeof item !== "object") continue;
      const c = item as Record<string, unknown>;
      const status = String(c["status"] ?? "");
      if (status === "PASS") continue;
      checks.push({
        check: String(c["check"] ?? c["name"] ?? "CHECK"),
        status,
        reason: c["reason"] != null ? String(c["reason"]) : c["detail"] != null ? String(c["detail"]) : null,
        drone: c["drone"] != null ? String(c["drone"]) : null,
      });
    }
  }

  const fields: { field: string; message: string }[] = [];
  const rawErrors = details["errors"];
  if (Array.isArray(rawErrors)) {
    for (const item of rawErrors) {
      if (!item || typeof item !== "object") continue;
      const e = item as { location?: unknown[]; message?: string };
      const location = Array.isArray(e.location)
        ? e.location.filter((part) => part !== "body").join(" › ")
        : "";
      fields.push({ field: location, message: String(e.message ?? "invalid").replace(/^Value error, /, "") });
    }
  }

  // Refused items of a list, e.g. the kit checklist: which aircraft, and why.
  const rawProblems = details["problems"];
  if (Array.isArray(rawProblems)) {
    for (const item of rawProblems) {
      if (!item || typeof item !== "object") continue;
      const p = item as Record<string, unknown>;
      fields.push({ field: String(p["drone_id"] ?? ""), message: String(p["reason"] ?? "refused") });
    }
  }

  let message = error.message;
  if (kind === "offline") {
    message = "No response from the ground station backend. Nothing was sent to any aircraft.";
  } else if (kind === "unauthenticated") {
    message = "Sign in again to continue.";
  }

  return {
    kind,
    title,
    message,
    code: error.code,
    checks,
    fields,
    requestId: (details["request_id"] as string | undefined) ?? null,
  };
}

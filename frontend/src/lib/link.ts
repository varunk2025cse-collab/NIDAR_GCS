/**
 * How a hardware link is described to the operator. Pure functions so they
 * can be tested without a browser.
 */

import type { DroneCard } from "../api/types";

/** "COM3 @ 57600" for serial links, the raw endpoint otherwise. */
export function portLabel(endpoint: string): string {
  const m = /^serial:\/\/([^:]+|\/[^:]*)(?::(\d+))?$/i.exec(endpoint);
  return m ? `${m[1]}${m[2] ? ` @ ${m[2]}` : ""}` : endpoint;
}

/** The backend's concrete reason a link is down, in one line. */
export function problemPhrase(card: Pick<DroneCard, "endpoint" | "link_problem">): string | null {
  const port = card.endpoint ? portLabel(card.endpoint).split(" ")[0] : "the port";
  switch (card.link_problem) {
    case "PORT_NOT_FOUND":
      return `Port not found: ${port} does not exist. Check the USB cable and Device Manager.`;
    case "PORT_BUSY":
      return `Port busy: another program holds ${port}. Close QGroundControl.`;
    case "PORT_OPEN_FAILED":
      return `Cannot open ${port}.`;
    case "NO_HEARTBEAT":
      return `${port} is open but no MAVLink heartbeat. Check power, port and baud.`;
    case "IDENTITY_REJECTED":
      return `Identity rejected: a different aircraft answered on ${port}.`;
    case "MAVSDK_BLOCKED":
      return "Heard, but Windows blocked mavsdk_server.exe (Smart App Control). Not connected.";
    case "CONNECT_FAILED":
      return "Heartbeat heard, but MAVSDK could not attach. Retrying.";
    default:
      return null;
  }
}


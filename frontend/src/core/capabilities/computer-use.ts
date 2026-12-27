import type { ComputerUseCopy } from "./copy";
import { CapabilityRequestError } from "./errors";
import type { CapabilityInstallation, ComputerUseBlockerStatus } from "./types";

export const COMPUTER_USE_ADAPTER = "computer_use";

/**
 * Enabled, installed and ready are separate states: a deployment can enable
 * Computer Use with an installed driver that still lacks an app allowlist.
 */
export type ComputerUseState =
  | "unavailable"
  | "unknown"
  | "off"
  | "needsSetup"
  | "ready";

export function findComputerUseInstallation(
  items: readonly CapabilityInstallation[] | undefined,
  pluginId: string,
) {
  return items?.find(
    (item) =>
      item.adapter === COMPUTER_USE_ADAPTER && item.plugin_id === pluginId,
  );
}

export function computerUseState(
  item: CapabilityInstallation | undefined,
  unavailable = false,
): ComputerUseState {
  if (unavailable) return "unavailable";
  if (!item) return "unknown";
  if (item.enabled !== true) return "off";
  const ready = item.computer_use?.ready ?? item.auth_status === "configured";
  return ready ? "ready" : "needsSetup";
}

export type PermissionState = "granted" | "missing" | "notChecked";

/** Only a reported boolean is a result; null or absent means nobody checked. */
export function permissionState(value: boolean | null | undefined) {
  if (value === true) return "granted" satisfies PermissionState;
  if (value === false) return "missing" satisfies PermissionState;
  return "notChecked" satisfies PermissionState;
}

function ownText(table: Record<string, string>, key: string | null) {
  return key !== null && Object.prototype.hasOwnProperty.call(table, key)
    ? table[key]
    : undefined;
}

export function blockerText(
  blocker: ComputerUseBlockerStatus,
  copy: ComputerUseCopy,
) {
  return ownText(copy.blockers, blocker.code) ?? blocker.message;
}

export function refusalText(code: string | null, copy: ComputerUseCopy) {
  return ownText(copy.refusals, code) ?? copy.refusalFallback;
}

export function permissionLabel(key: string, copy: ComputerUseCopy) {
  return ownText(copy.permissions, key) ?? key;
}

export type InstallFailure = keyof ComputerUseCopy["errors"];

/**
 * Maps the install endpoint's status codes to localized copy. A failure
 * without an HTTP status may have reached the Gateway, so it is not reported
 * as a refusal.
 */
export function classifyInstallFailure(error: unknown): InstallFailure {
  if (!(error instanceof CapabilityRequestError)) return "network";
  if (error.status === 401 || error.status === 403) return "forbidden";
  if (error.status === 409) return "refused";
  if (error.status === 422) return "unsupportedPlatform";
  return "failed";
}

export function fillVersion(template: string, version: string | null) {
  return template.replace("{version}", version ?? "?");
}

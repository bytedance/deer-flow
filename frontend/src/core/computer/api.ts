import { throwGatewayApiError } from "@/core/api/errors";
import { fetch } from "@/core/api/fetcher";
import { getBackendBaseURL } from "@/core/config";

/**
 * `GET /api/threads/{thread_id}/computer/session`. It carries no screen
 * content or runtime credentials.
 */
export interface ComputerSessionStatus {
  active: boolean;
  backend: string | null;
  scope: string | null;
  controller: "idle" | "agent" | "human" | null;
  leaseExpiresInSeconds: number | null;
  /**
   * False for backends without a live stream (the local driver) and when the
   * operator disabled `computer_use.stream`.
   */
  streamAvailable: boolean;
  takeoverRequested: boolean;
  takeoverReason: string | null;
}

export const INACTIVE_COMPUTER_SESSION: ComputerSessionStatus = {
  active: false,
  backend: null,
  scope: null,
  controller: null,
  leaseExpiresInSeconds: null,
  streamAvailable: false,
  takeoverRequested: false,
  takeoverReason: null,
};

function threadComputerUrl(threadId: string, path: string): string {
  return `${getBackendBaseURL()}/api/threads/${encodeURIComponent(threadId)}/computer${path}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** Narrow the session body; a malformed body reads as no active session. */
export function parseComputerSessionStatus(
  body: unknown,
): ComputerSessionStatus {
  if (!isRecord(body) || body.active !== true) {
    return INACTIVE_COMPUTER_SESSION;
  }
  const controller = body.controller;
  const lease = body.lease_expires_in_seconds;
  return {
    active: true,
    backend: stringOrNull(body.backend),
    scope: stringOrNull(body.scope),
    controller:
      controller === "idle" || controller === "agent" || controller === "human"
        ? controller
        : null,
    leaseExpiresInSeconds:
      typeof lease === "number" && Number.isFinite(lease) && lease >= 0
        ? Math.floor(lease)
        : null,
    streamAvailable: body.stream_available === true,
    takeoverRequested: body.takeover_requested === true,
    takeoverReason: stringOrNull(body.takeover_reason),
  };
}

export async function fetchComputerSession(
  threadId: string,
  signal?: AbortSignal,
): Promise<ComputerSessionStatus> {
  const response = await fetch(threadComputerUrl(threadId, "/session"), {
    signal,
  });
  if (!response.ok) {
    await throwGatewayApiError(
      response,
      `Failed to load the desktop session: ${response.statusText}`,
    );
  }
  return parseComputerSessionStatus(await response.json());
}

/** Revoke and close the thread's desktop session. Never retried automatically. */
export async function closeComputerSession(
  threadId: string,
): Promise<{ closed: boolean }> {
  const response = await fetch(threadComputerUrl(threadId, "/session"), {
    method: "DELETE",
  });
  if (!response.ok) {
    await throwGatewayApiError(
      response,
      `Failed to end the desktop session: ${response.statusText}`,
    );
  }
  const body: unknown = await response.json();
  return { closed: isRecord(body) && body.closed === true };
}

/**
 * WebSocket URL of the live desktop stream. Uses the configured backend base
 * URL when present, otherwise the page origin (nginx proxies the upgrade).
 */
export function computerStreamURL(threadId: string): string {
  const base = getBackendBaseURL();
  const origin =
    base && base.length > 0
      ? base
      : typeof window !== "undefined"
        ? window.location.origin
        : "";
  const wsOrigin = origin.replace(/^http/i, "ws");
  return `${wsOrigin}/api/threads/${encodeURIComponent(threadId)}/computer/stream`;
}

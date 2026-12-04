import { getChannelConnectStatus } from "./api";
import type { ChannelProviderId } from "./types";

export const CONNECT_POLL_INTERVAL_MS = 2000;
const DEFAULT_CONNECT_EXPIRES_S = 600;

export function connectExpiresAt(expiresInSeconds: number): number {
  const lifetime =
    Number.isFinite(expiresInSeconds) && expiresInSeconds > 0
      ? expiresInSeconds
      : DEFAULT_CONNECT_EXPIRES_S;
  return Date.now() + lifetime * 1000;
}

/** Watch the receipt issued with this code, up to its original deadline. */
export function startConnectionPoll({
  provider,
  attemptId,
  expiresAt,
  signal,
  onConnected,
  onExpired,
  onFinish,
}: {
  provider: ChannelProviderId;
  attemptId?: string;
  expiresAt: number;
  signal: AbortSignal;
  onConnected?: () => void;
  onExpired?: () => void;
  onFinish?: () => void;
}) {
  if (signal.aborted) return;
  const controller = new AbortController();
  const pollSignal = controller.signal;
  const abortFromCaller = () => controller.abort(signal.reason);
  signal.addEventListener("abort", abortFromCaller, { once: true });
  let timer: ReturnType<typeof setTimeout>;
  const expiry = setTimeout(
    () => {
      controller.abort();
      onExpired?.();
    },
    Math.max(0, expiresAt - Date.now()),
  );
  pollSignal.addEventListener(
    "abort",
    () => {
      signal.removeEventListener("abort", abortFromCaller);
      clearTimeout(timer);
      clearTimeout(expiry);
      onFinish?.();
    },
    { once: true },
  );

  // An older Gateway can issue a usable code without a receipt.
  if (!attemptId) return;
  const poll = async () => {
    let connected = false;
    try {
      const status = await getChannelConnectStatus(
        provider,
        attemptId,
        pollSignal,
      );
      connected = !!status.connection_id;
    } catch {
      // A failed read can be retried while the code is valid.
    }
    if (pollSignal.aborted) return;
    if (connected) {
      controller.abort();
      onConnected?.();
      return;
    }
    timer = setTimeout(() => void poll(), CONNECT_POLL_INTERVAL_MS);
  };
  timer = setTimeout(() => void poll(), CONNECT_POLL_INTERVAL_MS);
}

import {
  afterEach,
  beforeEach,
  describe,
  expect,
  test,
  rs,
} from "@rstest/core";

rs.mock("@/core/channels/api", () => ({ getChannelConnectStatus: rs.fn() }));

import { getChannelConnectStatus } from "@/core/channels/api";
import {
  connectExpiresAt,
  startConnectionPoll,
  CONNECT_POLL_INTERVAL_MS,
} from "@/core/channels/connect-poll";

beforeEach(() => {
  rs.useFakeTimers();
  rs.mocked(getChannelConnectStatus).mockResolvedValue({ connection_id: null });
});

afterEach(() => {
  rs.useRealTimers();
  rs.resetAllMocks();
});

function watch(expiresIn = 600) {
  const controller = new AbortController();
  const onConnected = rs.fn();
  const onExpired = rs.fn();
  startConnectionPoll({
    provider: "telegram",
    attemptId: "receipt-b",
    expiresAt: connectExpiresAt(expiresIn),
    signal: controller.signal,
    onConnected,
    onExpired,
  });
  return { controller, onConnected, onExpired };
}

describe("startConnectionPoll", () => {
  test("retries a failed or pending read and resolves once for this receipt", async () => {
    rs.mocked(getChannelConnectStatus)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ connection_id: null })
      .mockResolvedValueOnce({ connection_id: "binding-b" });
    const { onConnected, onExpired } = watch();

    await rs.advanceTimersByTimeAsync(2 * CONNECT_POLL_INTERVAL_MS);
    expect(getChannelConnectStatus).toHaveBeenLastCalledWith(
      "telegram",
      "receipt-b",
      expect.any(AbortSignal),
    );
    expect(onConnected).not.toHaveBeenCalled();
    await rs.advanceTimersByTimeAsync(CONNECT_POLL_INTERVAL_MS);
    expect(onConnected).toHaveBeenCalledTimes(1);
    await rs.advanceTimersByTimeAsync(600_000);
    expect(getChannelConnectStatus).toHaveBeenCalledTimes(3);
    expect(onExpired).not.toHaveBeenCalled();
  });

  test("cancelling stops pending reads and timers", async () => {
    let finish!: (result: { connection_id: string }) => void;
    rs.mocked(getChannelConnectStatus).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const { controller, onConnected, onExpired } = watch();
    await rs.advanceTimersByTimeAsync(CONNECT_POLL_INTERVAL_MS);
    const signal = rs.mocked(getChannelConnectStatus).mock.calls[0]![2];
    controller.abort();
    expect(signal.aborted).toBe(true);
    finish({ connection_id: "late-binding" });
    await rs.advanceTimersByTimeAsync(600_000);
    expect(getChannelConnectStatus).toHaveBeenCalledTimes(1);
    expect(onConnected).not.toHaveBeenCalled();
    expect(onExpired).not.toHaveBeenCalled();
  });

  test("a non-finite lifetime uses a finite deadline even if a read is still pending", async () => {
    rs.mocked(getChannelConnectStatus).mockReturnValueOnce(
      new Promise(() => undefined),
    );
    const { onConnected, onExpired } = watch(Number.NaN);
    await rs.advanceTimersByTimeAsync(600_000);
    expect(onExpired).toHaveBeenCalledTimes(1);
    expect(rs.mocked(getChannelConnectStatus).mock.calls[0]![2].aborted).toBe(
      true,
    );
    expect(onConnected).not.toHaveBeenCalled();
  });
});

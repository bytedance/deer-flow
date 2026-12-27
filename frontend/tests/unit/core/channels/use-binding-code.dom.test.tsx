import { afterEach, beforeAll, beforeEach, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import { StrictMode, type ReactNode } from "react";

rs.mock("@/core/channels/api", () => ({
  connectChannelProvider: rs.fn(),
  getChannelConnectStatus: rs.fn(),
}));

import {
  connectChannelProvider,
  getChannelConnectStatus,
} from "@/core/channels/api";
import {
  channelConnectionsQueryKey,
  channelProviderQueryKey,
  useConnectChannelProvider,
} from "@/core/channels/hooks";
import type { ChannelConnectResponse } from "@/core/channels/types";
import { useBindingCode } from "@/core/channels/use-binding-code";

function minted(code: string, expiresIn = 600): ChannelConnectResponse {
  return {
    provider: "discord",
    mode: "binding_code",
    attempt_id: `receipt-${code}`,
    code,
    instruction: `Send /connect ${code}`,
    expires_in: expiresIn,
  };
}

beforeAll(() => {
  // Exercise both binding flows on browsers without AbortSignal.any().
  const descriptor = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Reflect.deleteProperty(AbortSignal, "any");
  return () => {
    if (descriptor) Object.defineProperty(AbortSignal, "any", descriptor);
  };
});

beforeEach(() => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  rs.mocked(getChannelConnectStatus).mockResolvedValue({ connection_id: null });
  rs.mocked(connectChannelProvider).mockResolvedValue(minted("abc123"));
});
afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.resetAllMocks();
});

function mount<T>(useHook: () => T) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidate = rs.spyOn(queryClient, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <StrictMode>
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    </StrictMode>
  );
  return { ...renderHook(useHook, { wrapper }), invalidate, queryClient };
}

it("issues one code in Strict Mode and refreshes both lists only when its receipt is redeemed", async () => {
  const { result, invalidate } = mount(() =>
    useBindingCode({ provider: "discord" }),
  );
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(connectChannelProvider).toHaveBeenCalledExactlyOnceWith("discord", {
    signal: expect.any(AbortSignal),
  });
  expect(result.current.stage).toBe("binding");
  expect(result.current.command).toBe("/connect abc123");

  await act(() => rs.advanceTimersByTimeAsync(2000));
  expect(getChannelConnectStatus).toHaveBeenCalledExactlyOnceWith(
    "discord",
    "receipt-abc123",
    expect.any(AbortSignal),
  );
  expect(result.current.stage).toBe("binding");
  expect(invalidate).not.toHaveBeenCalled();
  rs.mocked(getChannelConnectStatus).mockResolvedValue({
    connection_id: "discord-b",
  });
  await act(() => rs.advanceTimersByTimeAsync(2000));
  expect(result.current.stage).toBe("connected");
  expect(invalidate).toHaveBeenCalledTimes(2);
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: channelConnectionsQueryKey,
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: channelProviderQueryKey,
  });
});

it("keeps an older Gateway's code usable until expiry and lets the user check their accounts", async () => {
  rs.mocked(connectChannelProvider).mockResolvedValue({
    ...minted("legacy", 6),
    attempt_id: undefined,
  });
  const { result, invalidate, unmount } = mount(() =>
    useBindingCode({ provider: "discord" }),
  );
  await act(() => rs.advanceTimersByTimeAsync(2001));
  expect(result.current.command).toBe("/connect legacy");
  expect(result.current.stage).toBe("binding");
  expect(getChannelConnectStatus).not.toHaveBeenCalled();
  await act(() => rs.advanceTimersByTimeAsync(4000));
  expect(result.current.stage).toBe("expired");
  unmount();
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: channelConnectionsQueryKey,
  });
});

it("starts a replacement code uncopied and ignores a late confirmation for the expired code", async () => {
  rs.mocked(connectChannelProvider)
    .mockResolvedValueOnce(minted("first", 5))
    .mockResolvedValueOnce(minted("second"));
  let finish!: (status: { connection_id: string }) => void;
  rs.mocked(getChannelConnectStatus).mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const { result, invalidate } = mount(() =>
    useBindingCode({ provider: "discord" }),
  );
  await act(() => rs.advanceTimersByTimeAsync(2001));
  act(() => result.current.reportCopy(true));
  expect(result.current.copied).toBe(true);

  await act(() => rs.advanceTimersByTimeAsync(3000));
  expect(result.current.stage).toBe("expired");
  act(() => result.current.retry());
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(result.current.command).toBe("/connect second");
  expect(result.current.copied).toBe(false);
  invalidate.mockClear();
  await act(async () => finish({ connection_id: "expired-account" }));
  expect(result.current.stage).toBe("binding");
  expect(invalidate).not.toHaveBeenCalled();
});

it("aborts code issuance when its dialog unmounts and never polls a late result", async () => {
  let issue!: (reply: ChannelConnectResponse) => void;
  rs.mocked(connectChannelProvider).mockReturnValueOnce(
    new Promise((resolve) => {
      issue = resolve;
    }),
  );
  const { unmount, invalidate } = mount(() =>
    useBindingCode({ provider: "discord" }),
  );
  await act(() => rs.advanceTimersByTimeAsync(1));
  const signal = rs.mocked(connectChannelProvider).mock.calls[0]![1]?.signal;
  unmount();
  expect(signal?.aborted).toBe(true);
  await act(async () => issue(minted("late")));
  await act(() => rs.advanceTimersByTimeAsync(5000));
  expect(getChannelConnectStatus).not.toHaveBeenCalled();
  expect(invalidate).not.toHaveBeenCalled();
});

it("checks the newest deep-link receipt even when the earlier attempt finishes later", async () => {
  rs.mocked(connectChannelProvider)
    .mockResolvedValueOnce(minted("first"))
    .mockResolvedValueOnce(minted("second"));
  let finish!: (status: { connection_id: string }) => void;
  rs.mocked(getChannelConnectStatus).mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const { result, invalidate } = mount(useConnectChannelProvider);
  await act(async () => {
    await result.current.connect("telegram");
  });
  await act(() => rs.advanceTimersByTimeAsync(2000));
  await act(async () => {
    await result.current.connect("telegram");
  });
  invalidate.mockClear();
  await act(async () => finish({ connection_id: "first-account" }));
  expect(invalidate).not.toHaveBeenCalled();

  rs.mocked(getChannelConnectStatus).mockResolvedValueOnce({
    connection_id: "second-account",
  });
  await act(() => rs.advanceTimersByTimeAsync(2000));
  expect(getChannelConnectStatus).toHaveBeenLastCalledWith(
    "telegram",
    "receipt-second",
    expect.any(AbortSignal),
  );
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: channelConnectionsQueryKey,
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: channelProviderQueryKey,
  });
});

it("delivers a Telegram link without caching the binding code, URL or command", async () => {
  const issued = {
    ...minted("test-code"),
    provider: "telegram",
    mode: "deep_link",
    instruction: "Send /start test-code",
    attempt_id: "receipt",
    url: "https://t.me/test?start=test-code",
  };
  rs.mocked(connectChannelProvider).mockResolvedValue(issued);
  const { result, queryClient } = mount(useConnectChannelProvider);
  await act(async () => {
    expect(await result.current.connect("telegram")).toEqual(issued);
  });
  const states = [
    ...queryClient.getMutationCache().getAll(),
    ...queryClient.getQueryCache().getAll(),
  ].map((entry) => entry.state);
  expect(JSON.stringify(states)).not.toContain("test-code");
});

it.each([undefined, "receipt"])(
  "refreshes actual accounts at expiry without a deep-link confirmation (%s)",
  async (attemptId) => {
    rs.mocked(connectChannelProvider).mockResolvedValue({
      ...minted("short", 5),
      attempt_id: attemptId,
    });
    const { result, invalidate } = mount(useConnectChannelProvider);
    await act(async () => {
      await result.current.connect("telegram");
    });
    window.dispatchEvent(new Event("focus"));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: channelConnectionsQueryKey,
    });
    invalidate.mockClear();
    await act(() => rs.advanceTimersByTimeAsync(5001));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: channelConnectionsQueryKey,
    });
    invalidate.mockClear();
    window.dispatchEvent(new Event("focus"));
    expect(invalidate).not.toHaveBeenCalled();
    expect(getChannelConnectStatus).toHaveBeenCalledTimes(attemptId ? 2 : 0);
  },
);

it("drops a pending deep-link response after unmount instead of opening its URL or starting a poll", async () => {
  let issue!: (reply: ChannelConnectResponse) => void;
  rs.mocked(connectChannelProvider).mockReturnValueOnce(
    new Promise((resolve) => {
      issue = resolve;
    }),
  );
  const { result, unmount, invalidate } = mount(useConnectChannelProvider);
  let submit!: Promise<ChannelConnectResponse>;
  await act(async () => {
    submit = result.current.connect("telegram");
  });
  unmount();
  issue(minted("late"));
  await expect(submit).rejects.toMatchObject({ name: "AbortError" });
  await act(() => rs.advanceTimersByTimeAsync(5000));
  expect(getChannelConnectStatus).not.toHaveBeenCalled();
  expect(invalidate).not.toHaveBeenCalled();
});

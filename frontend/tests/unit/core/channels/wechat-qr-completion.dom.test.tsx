import { afterEach, beforeEach, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { StrictMode } from "react";

rs.mock("@/core/channels/api", () => ({
  connectChannelProvider: rs.fn(),
  getChannelConnectStatus: rs.fn(),
}));

import {
  WechatQRCompletion,
  type PendingWechatBinding,
} from "@/components/workspace/channels/wechat-qr-completion";
import {
  connectChannelProvider,
  getChannelConnectStatus,
} from "@/core/channels/api";
import type {
  ChannelProvider,
  ChannelConnectStatus,
} from "@/core/channels/types";
import { I18nProvider } from "@/core/i18n/context";

import { emulateInsecureClipboard } from "../../helpers/clipboard";

beforeEach(() => {
  rs.mocked(getChannelConnectStatus).mockResolvedValue({ connection_id: null });
  rs.mocked(connectChannelProvider).mockResolvedValue({
    provider: "wechat",
    mode: "binding_code",
    attempt_id: "receipt-wechat",
    code: "demo",
    instruction: "Send /connect demo",
    expires_in: 600,
  });
});
afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.resetAllMocks();
});
const wechat: ChannelProvider = {
  provider: "wechat",
  display_name: "WeChat",
  configured: true,
  enabled: true,
  connectable: true,
  personal_binding_enabled: true,
  auth_mode: "binding_code",
  connection_status: "not_connected",
  credential_fields: [],
};

function mount(provider = wechat, bindingToResume?: PendingWechatBinding) {
  const onDone = rs.fn();
  const onRestart = rs.fn();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = (current: ChannelProvider) => (
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <I18nProvider initialLocale="en-US">
          <WechatQRCompletion
            provider={current}
            onDone={onDone}
            onRestart={onRestart}
            bindingToResume={bindingToResume}
          />
        </I18nProvider>
      </QueryClientProvider>
    </StrictMode>
  );
  const { rerender } = render(view(provider));
  return {
    onDone,
    onRestart,
    updateProvider: (current: ChannelProvider) => rerender(view(current)),
  };
}

it("keeps saved credentials and the binding instruction visible until connected", async () => {
  const { onDone } = mount();
  expect(await screen.findByText("/connect demo")).toBeTruthy();
  expect(screen.getByText("Token saved securely")).toBeTruthy();
  expect(onDone).not.toHaveBeenCalled();
  expect(connectChannelProvider).toHaveBeenCalledTimes(1);
  rs.mocked(getChannelConnectStatus).mockResolvedValue({
    connection_id: "wechat-b",
  });
  await screen.findByText("WeChat is connected", {}, { timeout: 4000 });
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(onDone).toHaveBeenCalledTimes(1);
});

it("shows a stable success step when no user binding is required", async () => {
  const { onDone } = mount({
    ...wechat,
    personal_binding_enabled: false,
    connection_status: "revoked",
  });
  expect(screen.getByText("WeChat is connected")).toBeTruthy();
  expect(connectChannelProvider).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(onDone).toHaveBeenCalledTimes(1);
});

it("waits for the same receipt when an existing connection appears during setup", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  let finishPoll!: (status: ChannelConnectStatus) => void;
  rs.mocked(getChannelConnectStatus).mockReturnValueOnce(
    new Promise((resolve) => {
      finishPoll = resolve;
    }),
  );
  const { onDone, updateProvider } = mount();
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(screen.getByText("/connect demo")).toBeTruthy();
  await act(() => rs.advanceTimersByTimeAsync(2000));
  expect(getChannelConnectStatus).toHaveBeenCalledExactlyOnceWith(
    "wechat",
    "receipt-wechat",
    expect.any(AbortSignal),
  );

  updateProvider({ ...wechat, connection_status: "connected" });
  expect(screen.getByText("/connect demo")).toBeTruthy();
  expect(screen.queryByText("WeChat is connected")).toBeNull();
  await act(async () => finishPoll({ connection_id: "wechat-b" }));
  expect(screen.getByText("WeChat is connected")).toBeTruthy();
  expect(screen.queryByText("/connect demo")).toBeNull();
  expect(screen.queryByRole("button", { name: "Scan again" })).toBeNull();
  expect(screen.getByRole("button", { name: "Done" })).toBeTruthy();

  await act(() => rs.advanceTimersByTimeAsync(600_000));
  expect(screen.getByText("WeChat is connected")).toBeTruthy();
  expect(getChannelConnectStatus).toHaveBeenCalledTimes(1);
  expect(connectChannelProvider).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(onDone).toHaveBeenCalledTimes(1);
});

it("keeps local-mode success if a superseded binding request fails", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  let failBinding!: (reason: Error) => void;
  rs.mocked(connectChannelProvider).mockReturnValueOnce(
    new Promise((_resolve, reject) => {
      failBinding = reject;
    }),
  );
  const { updateProvider } = mount();
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(connectChannelProvider).toHaveBeenCalledTimes(1);

  updateProvider({ ...wechat, personal_binding_enabled: false });
  expect(screen.getByText("WeChat is connected")).toBeTruthy();
  await act(async () => failBinding(new Error("late binding failure")));
  await act(() => rs.advanceTimersByTimeAsync(600_000));
  expect(screen.getByText("WeChat is connected")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Done" })).toBeTruthy();
  expect(getChannelConnectStatus).not.toHaveBeenCalled();
});

it("retries account binding without asking the user to scan again", async () => {
  rs.mocked(connectChannelProvider).mockRejectedValueOnce(
    new Error("unavailable"),
  );
  mount();
  await screen.findByText(
    "Your token is saved, but account binding could not start. Try again.",
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Generate binding code" }),
  );
  expect(await screen.findByText("/connect demo")).toBeTruthy();
  await waitFor(() => expect(connectChannelProvider).toHaveBeenCalledTimes(2));
});

it("offers a new binding code when the old one expires", async () => {
  rs.mocked(connectChannelProvider).mockResolvedValueOnce({
    provider: "wechat",
    mode: "binding_code",
    code: "demo",
    instruction: "Send /connect demo",
    expires_in: 0.05,
  });
  mount();
  await screen.findByText(
    "This binding code has expired. Generate a new one; no need to scan again.",
  );
  expect(screen.queryByText("/connect demo")).toBeNull();
  expect(
    screen.getByRole("button", { name: "Generate binding code" }),
  ).toBeTruthy();
});

it("keeps the original command deadline across rescans and replaces it only after expiry", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  const saved = {
    code: "already-on-phone",
    attemptId: "first-receipt",
    expiresAt: Date.now() + 5000,
  };
  const { onRestart } = mount(wechat, saved);
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(screen.getByText("/connect already-on-phone")).toBeTruthy();
  expect(connectChannelProvider).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Scan again" }));
  expect(onRestart).toHaveBeenCalledExactlyOnceWith(saved);
  await act(() => rs.advanceTimersByTimeAsync(2000));
  expect(getChannelConnectStatus).toHaveBeenCalledExactlyOnceWith(
    "wechat",
    "first-receipt",
    expect.any(AbortSignal),
  );
  await act(() => rs.advanceTimersByTimeAsync(3000));
  expect(screen.queryByText("/connect already-on-phone")).toBeNull();
  expect(screen.getByRole("button", { name: "Scan again" })).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: "Generate binding code" }),
  );
  await act(() => rs.advanceTimersByTimeAsync(1));
  expect(screen.getByText("/connect demo")).toBeTruthy();
  expect(connectChannelProvider).toHaveBeenCalledTimes(1);
});

it("copies the binding command without navigator.clipboard, as over LAN HTTP", async () => {
  const clipboard = emulateInsecureClipboard(false);
  try {
    mount();
    const copy = await screen.findByRole("button", { name: "Copy command" });
    fireEvent.click(copy);
    expect(
      await screen.findByText(
        "Could not copy. Select and copy the command above.",
      ),
    ).toBeTruthy();
    fireEvent.click(copy);
    expect(await screen.findByRole("button", { name: "Copied" })).toBeTruthy();
    expect(
      screen.queryByText("Could not copy. Select and copy the command above."),
    ).toBeNull();
    expect(clipboard.copies).toEqual(["/connect demo", "/connect demo"]);
  } finally {
    clipboard.restore();
  }
});

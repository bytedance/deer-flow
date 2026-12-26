import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";

// /me permissions only gate the composer; the Gateway re-checks every run.
// When a page outlives its runs:create grant, the refused submission must
// tell the caller so it can refresh the effective permissions.

const mocks = rs.hoisted(() => ({
  submit: rs.fn(async () => undefined),
  toastError: rs.fn(),
  // The options useThreadStream hands to the SDK's useStream, so a test can
  // raise the stream's onError the way a mid-stream refusal would.
  streamOptions: undefined as unknown as {
    onError: (error: unknown, run?: unknown) => void;
  },
}));

rs.mock("sonner", () => ({ toast: { error: mocks.toastError } }));

rs.mock("@langchain/langgraph-sdk/react", () => ({
  useStream: (options: unknown) => {
    mocks.streamOptions = options as typeof mocks.streamOptions;
    return {
      isLoading: false,
      messages: [],
      stop: rs.fn(async () => undefined),
      submit: mocks.submit,
      values: { artifacts: [], messages: [], title: "", todos: [] },
    };
  },
}));

const PERMISSION_DENIED = Object.assign(
  new Error("Permission denied: runs:create"),
  // The SDK wraps a refused response in an HTTPError carrying its status.
  { status: 403 },
);

function createWrapper(queryClient: QueryClient) {
  return function PermissionDeniedTestWrapper({
    children,
  }: {
    children: ReactNode;
  }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(
        I18nContext.Provider,
        {
          value: { locale: "en-US", setLocale: () => undefined, t: enUS },
        },
        children,
      ),
    );
  };
}

async function renderThreadStream() {
  const { useThreadStream } = await import("@/core/threads/hooks");
  const onPermissionDenied = rs.fn();
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        isMock: false,
        threadId: "thread-1",
        onPermissionDenied,
      }),
    {
      wrapper: createWrapper(
        new QueryClient({ defaultOptions: { queries: { retry: false } } }),
      ),
    },
  );
  return { result: rendered.result, onPermissionDenied };
}

// The hook loads thread history on mount; only the run outcome is under test.
function stubHistoryFetch() {
  rs.stubGlobal("fetch", async (input: unknown) => {
    const url = String(input);
    if (/\/api\/threads\/[^/]+\/messages\/page/.test(url)) {
      return new Response(
        JSON.stringify({ data: [], has_more: false, next_before_seq: null }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });
}

async function flushFrames() {
  for (let index = 0; index < 6; index += 1) {
    await act(async () => undefined);
  }
}

beforeEach(() => {
  mocks.toastError.mockReset();
  mocks.submit.mockReset();
  mocks.submit.mockImplementation(async () => undefined);
  stubHistoryFetch();
});

afterEach(() => {
  rs.unstubAllGlobals();
});

test("a submission refused with 403 asks the caller to refresh permissions", async () => {
  mocks.submit.mockRejectedValue(PERMISSION_DENIED);
  const { result, onPermissionDenied } = await renderThreadStream();
  await flushFrames();

  await act(async () => {
    await expect(
      result.current.sendMessage("thread-1", { text: "hello", files: [] }),
    ).rejects.toBe(PERMISSION_DENIED);
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
});

test("a run refused with 403 after submission asks the caller to refresh permissions", async () => {
  const { onPermissionDenied } = await renderThreadStream();
  await flushFrames();

  await act(async () => {
    mocks.streamOptions.onError(PERMISSION_DENIED);
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
  expect(mocks.toastError).toHaveBeenCalledWith(
    "Permission denied: runs:create",
  );
});

test("other failures leave the permissions alone", async () => {
  const unavailable = Object.assign(new Error("Gateway unavailable"), {
    status: 503,
  });
  mocks.submit.mockRejectedValue(unavailable);
  const { result, onPermissionDenied } = await renderThreadStream();
  await flushFrames();

  await act(async () => {
    await expect(
      result.current.sendMessage("thread-1", { text: "hello", files: [] }),
    ).rejects.toBe(unavailable);
    mocks.streamOptions.onError(new Error("Connection closed"));
  });

  expect(onPermissionDenied).not.toHaveBeenCalled();
});

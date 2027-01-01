import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { createHitlApprovalResponses } from "@/core/messages/human-input";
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
      joinStream: rs.fn(async () => undefined),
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
        AuthQueryScopeContext.Provider,
        { value: "account-1" },
        createElement(
          I18nContext.Provider,
          {
            value: { locale: "en-US", setLocale: () => undefined, t: enUS },
          },
          children,
        ),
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
// The refusalStatus routes decide which REST endpoint answers with a 403.
const refusalRoutes = {
  regeneratePrepare: 200,
  editRegeneratePrepare: 200,
  runInput: 200,
  liveApproval: 200,
};

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const LIVE_APPROVAL_REQUEST = {
  kind: "hitl_approval",
  version: 2,
  request_id: "review",
  transport: "live",
  run_id: "run-1",
  actions: [
    {
      request_id: "review",
      tool_call_id: "call-1",
      tool_name: "send_email",
      args_summary: { recipient: "a@example.test" },
      args: { recipient: "a@example.test" },
      args_schema: { type: "object" },
      fingerprint: "fingerprint",
      grant_allowed: true,
    },
  ],
  allowed_decisions: ["approve", "reject"],
  pending_tool_call_ids: ["call-1"],
};

function stubHistoryFetch() {
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    if (/\/api\/threads\/[^/]+\/messages\/page/.test(url.pathname)) {
      return jsonResponse({ data: [], has_more: false, next_before_seq: null });
    }
    if (url.pathname === "/api/features") {
      return jsonResponse({
        run_inputs: true,
        tool_approval: { enabled: true },
      });
    }
    if (/\/api\/threads\/[^/]+\/tool-approvals$/.test(url.pathname)) {
      return jsonResponse({ requests: [LIVE_APPROVAL_REQUEST], grants: [] });
    }
    if (
      /\/api\/threads\/[^/]+\/runs\/[^/]+\/tool-approvals\/[^/]+$/.test(
        url.pathname,
      )
    ) {
      return jsonResponse(
        { detail: "Permission denied: runs:create" },
        refusalRoutes.liveApproval,
      );
    }
    if (/\/api\/threads\/[^/]+\/runs\/[^/]+\/inputs$/.test(url.pathname)) {
      return jsonResponse(
        { detail: "Permission denied: runs:create" },
        refusalRoutes.runInput,
      );
    }
    if (/\/api\/threads\/[^/]+\/inputs$/.test(url.pathname)) {
      return jsonResponse({ items: [], active_run_id: "run-1" });
    }
    if (
      /\/api\/threads\/[^/]+\/runs\/regenerate\/prepare$/.test(url.pathname)
    ) {
      return jsonResponse(
        { detail: "Permission denied: runs:create" },
        refusalRoutes.regeneratePrepare,
      );
    }
    if (
      /\/api\/threads\/[^/]+\/runs\/edit-regenerate\/prepare$/.test(
        url.pathname,
      )
    ) {
      return jsonResponse(
        { detail: "Permission denied: runs:create" },
        refusalRoutes.editRegeneratePrepare,
      );
    }
    throw new Error(`Unexpected fetch: ${init?.method ?? "GET"} ${url}`);
  });
}

// The run inputs and live approval queries enable in a chain; poll instead of
// counting frames so the test does not depend on query timing.
async function waitFor(predicate: () => boolean) {
  for (let index = 0; index < 50 && !predicate(); index += 1) {
    await flushFrames();
  }
  await flushFrames();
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
  refusalRoutes.regeneratePrepare = 200;
  refusalRoutes.editRegeneratePrepare = 200;
  refusalRoutes.runInput = 200;
  refusalRoutes.liveApproval = 200;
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

test("a regenerate prepare refused with 403 asks the caller to refresh permissions", async () => {
  refusalRoutes.regeneratePrepare = 403;
  const { result, onPermissionDenied } = await renderThreadStream();
  await flushFrames();

  await act(async () => {
    expect(
      await result.current.regenerateMessage("thread-1", "message-1"),
    ).toBe(false);
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
  expect(mocks.toastError).toHaveBeenCalled();
});

test("an edit-replay prepare refused with 403 asks the caller to refresh permissions", async () => {
  refusalRoutes.editRegeneratePrepare = 403;
  const { result, onPermissionDenied } = await renderThreadStream();
  await flushFrames();

  await act(async () => {
    expect(
      await result.current.editAndRegenerateMessage(
        "thread-1",
        "message-1",
        "replacement",
      ),
    ).toBe(false);
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
  expect(mocks.toastError).toHaveBeenCalled();
});

test("a queue or steer input refused with 403 asks the caller to refresh permissions", async () => {
  refusalRoutes.runInput = 403;
  const { result, onPermissionDenied } = await renderThreadStream();
  await waitFor(() => result.current.canSendInput);

  await act(async () => {
    await expect(result.current.sendInput("Continue", "queue")).rejects.toThrow(
      "Permission denied: runs:create",
    );
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
});

test("a live approval refused with 403 asks the caller to refresh permissions", async () => {
  refusalRoutes.liveApproval = 403;
  const { result, onPermissionDenied } = await renderThreadStream();
  // The live approvals query runs after the features query settles.
  await waitFor(() =>
    result.current.approvalRequests.some(
      (candidate) => candidate.transport === "live",
    ),
  );
  const request = result.current.approvalRequests.find(
    (candidate) => candidate.transport === "live",
  );
  expect(request).toBeDefined();
  const responses = createHitlApprovalResponses(
    request!,
    { "call-1": "approve" },
    "",
    {},
  );
  await act(async () => {
    expect(
      await result.current.submitHitlApproval("thread-1", request!, responses!),
    ).toBe(false);
  });

  expect(onPermissionDenied).toHaveBeenCalledTimes(1);
  expect(mocks.toastError).toHaveBeenCalled();
});

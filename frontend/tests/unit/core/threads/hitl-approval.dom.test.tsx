import type * as LangGraphSdk from "@langchain/langgraph-sdk/react";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { invalidateWorkerThreadQueries } from "@/core/coordination/hooks";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import {
  createHitlApprovalResponses,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
} from "@/core/messages/human-input";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";

type Sdk = typeof LangGraphSdk;

const mocks = rs.hoisted(() => ({
  sdk: undefined as Sdk | undefined,
  isLoading: false,
  interrupt: undefined as unknown,
  toastError: rs.fn(),
  submit: rs.fn(
    async (_input: unknown, _options?: Record<string, unknown>) => undefined,
  ),
  stop: rs.fn(async () => undefined),
  useStreamOptions: undefined as unknown,
}));

const request: HitlApprovalRequest = {
  version: 1,
  kind: "hitl_approval",
  request_id: "hitl_approval:ai-1:call-1",
  actions: [
    {
      tool_call_id: "call-1",
      tool_name: "write_file",
      args_summary: JSON.stringify({ path: "/tmp/a.txt" }),
      request_id: "hitl_approval:ai-1:call-1",
    },
  ],
  allowed_decisions: ["approve", "reject"],
  pending_tool_call_ids: ["call-1"],
};

const secondRequest: HitlApprovalRequest = {
  ...request,
  request_id: "hitl_approval:ai-1:call-2",
  actions: [
    {
      ...request.actions[0]!,
      tool_call_id: "call-2",
      request_id: "hitl_approval:ai-1:call-2",
    },
  ],
  pending_tool_call_ids: ["call-2"],
};

rs.mock("@langchain/langgraph-sdk/react", () => ({
  useStream: (options: Parameters<Sdk["useStream"]>[0]) => {
    if (mocks.sdk) return mocks.sdk.useStream(options);
    mocks.useStreamOptions = options;
    return {
      assistantId: "custom-agent",
      error: undefined,
      getMessagesMetadata: () => undefined,
      history: [{ next: ["tools"] }],
      interrupt: mocks.interrupt,
      isLoading: mocks.isLoading,
      isThreadLoading: false,
      messages: [],
      stop: mocks.stop,
      submit: mocks.submit,
      values: { artifacts: [], messages: [], title: "", todos: [] },
    };
  },
}));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), {
    error: mocks.toastError,
    warning: rs.fn(),
  }),
}));

function streamCallbacks() {
  return mocks.useStreamOptions as {
    onCreated: (meta: { thread_id: string; run_id: string }) => void;
    onError: (error: unknown) => void;
    onFinish: (
      state: { values: Record<string, unknown> },
      run?: { run_id: string },
    ) => void;
  };
}

function wrapper({ children }: { children: ReactNode }) {
  return createElement(
    QueryClientProvider,
    {
      client: new QueryClient({
        defaultOptions: { queries: { retry: false } },
      }),
    },
    createElement(
      I18nContext.Provider,
      {
        value: { locale: "en-US", setLocale: () => undefined, t: enUS },
      },
      children,
    ),
  );
}

beforeEach(() => {
  mocks.sdk = undefined;
  mocks.isLoading = false;
  mocks.interrupt = { value: request };
  mocks.toastError.mockReset();
  mocks.submit.mockReset();
  mocks.stop.mockReset();
  mocks.stop.mockResolvedValue(undefined);
  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-1" });
  });
  rs.stubGlobal("fetch", async (input: unknown) => {
    const url = String(input);
    if (url.includes("/messages/page")) {
      return new Response(
        JSON.stringify({ data: [], has_more: false, next_before_seq: null }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/runs")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });
});

afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.unstubAllGlobals();
});

test("legacy resume sends the original ordered IDs and rejects any mixed batch", async () => {
  const ids = [null, "shared", "shared"];
  mocks.interrupt = {
    value: {
      ...request,
      pending_tool_call_ids: ids,
      actions: ids.map((id) => ({
        ...request.actions[0],
        tool_call_id: id,
        request_id: `req:${id}`,
      })),
    },
  };
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const legacy = rendered.result.current.approvalRequests[0]!;
  const batch = createHitlApprovalResponses(
    legacy,
    Object.fromEntries(
      legacy.actions.map((action) => [action.tool_call_id, "reject"]),
    ),
  )!;
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval("thread-1", legacy, [
        { ...batch[0]!, option_id: "approve" },
        ...batch.slice(1),
      ]),
    ).toBe(false);
    expect(mocks.submit).not.toHaveBeenCalled();
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        legacy,
        batch,
      ),
    ).toBe(true);
  });
  expect(mocks.submit.mock.calls[0]?.[1]).toMatchObject({
    checkpoint: null,
    command: {
      resume: {
        responses: ids.map((id) => ({
          tool_call_id: id,
          request_id: `req:${id}`,
          option_id: "reject",
        })),
      },
    },
  });
  expect(rendered.result.current.hasPendingApproval).toBe(false);
});

test("resume keeps paused send context, clears stale pending state, and never submits while streaming", async () => {
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        assistantId: "custom-agent",
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);

  await act(async () => {
    await rendered.result.current.sendMessage(
      "thread-1",
      { text: "write a file", files: [] },
      { model_name: "paused-model" },
      { conversationReferences: ["authorized-thread"] },
    );
  });
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;

  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(true);
  });

  expect(mocks.submit).toHaveBeenCalledTimes(2);
  const [input, options] = mocks.submit.mock.calls[1]!;
  expect(input).toBeNull();
  expect(options).toMatchObject({
    checkpoint: null,
    streamResumable: true,
    streamMode: ["values"],
    context: {
      model_name: "paused-model",
      conversation_references: ["authorized-thread"],
    },
  });
  expect("streamSubgraphs" in options!).toBe(false);
  expect(
    (options as { config?: Record<string, unknown> }).config?.recursion_limit,
  ).toBeUndefined();
  expect(rendered.result.current.hasPendingApproval).toBe(false);
  expect(rendered.result.current.approvalRequests).toEqual([]);
  expect(mocks.useStreamOptions).toMatchObject({ assistantId: "custom-agent" });

  mocks.isLoading = true;
  rendered.rerender();
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(false);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);
});

test.each([
  // The composer locks its mode menu while an approval is pending, so the user
  // cannot replace a stored mode that the policy dropped before answering.
  {
    stored: "full" as const,
    policy: {
      enabled: true,
      default_mode: "ask",
      allowed_modes: ["ask", "auto"],
    },
  },
  // Losing Ask here would let the Gateway apply the more permissive default.
  {
    stored: "ask" as const,
    policy: {
      enabled: false,
      default_mode: "full",
      allowed_modes: ["ask", "full"],
    },
  },
])("resume and regenerate send Ask for a stored $stored mode", async (row) => {
  const baseFetch = globalThis.fetch;
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    if (String(input).endsWith("/runs/regenerate/prepare"))
      return Response.json({ input: null, checkpoint: null, metadata: {} });
    if (!String(input).endsWith("/api/features"))
      return baseFetch(input as RequestInfo, init);
    return Response.json({ tool_approval: row.policy });
  });
  const { useThreadStream } = await import("@/core/threads/hooks");
  const { useToolApprovalFeature } =
    await import("@/core/threads/tool-approvals");
  const context = {
    ...DEFAULT_LOCAL_SETTINGS.context,
    tool_approval_mode: row.stored,
  };
  const rendered = renderHook(
    () => ({
      policy: useToolApprovalFeature().data,
      thread: useThreadStream({ context, threadId: "thread-1" }),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(
          AuthQueryScopeContext.Provider,
          { value: "user-1" },
          wrapper({ children }),
        ),
    },
  );
  // Until the policy arrives, the stored mode is sent unchanged.
  await waitFor(() =>
    expect(rendered.result.current.policy).toEqual(row.policy),
  );

  await act(async () => {
    await rendered.result.current.thread.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "reject" })!,
    );
  });
  await act(async () => {
    await rendered.result.current.thread.regenerateMessage("thread-1", "ai-1");
  });
  expect(
    mocks.submit.mock.calls.map(
      ([, options]) =>
        (options?.context as { tool_approval_mode?: string })
          .tool_approval_mode,
    ),
  ).toEqual(["ask", "ask"]);
});

test("queued resume stays pending until accepted and guards duplicate submits", async () => {
  mocks.submit.mockImplementation(async () => undefined);
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "reject",
  })!;

  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(false);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(1);

  await act(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-2" });
    expect(await submission).toBe(true);
  });
  expect(rendered.result.current.hasPendingApproval).toBe(false);
});

test("stream rejection keeps the approval open and returns failure", async () => {
  mocks.submit.mockImplementation(async () => undefined);
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;

  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  await act(async () => {
    streamCallbacks().onError(new Error("Gateway returned 409"));
    expect(await submission).toBe(false);
  });
  expect(rendered.result.current.hasPendingApproval).toBe(true);
  expect(rendered.result.current.approvalRequests).toEqual([request]);
});

test("stream errors show friendly approval messages from Error instances", async () => {
  const { useThreadStream } = await import("@/core/threads/hooks");
  renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);

  const cases = [
    ["hitl_approval_disabled", enUS.humanInput.approval.featureDisabled],
    ["no_pending_approval", enUS.humanInput.approval.noPending],
  ] as const;
  for (const [code, message] of cases) {
    await act(async () => {
      streamCallbacks().onError(new Error(`Gateway rejected resume: ${code}`));
    });
    expect(mocks.toastError).toHaveBeenLastCalledWith(message);
  }
});

test("submit rejections show friendly approval messages from Error instances", async () => {
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;
  const cases = [
    ["hitl_approval_disabled", enUS.humanInput.approval.featureDisabled],
    ["no_pending_approval", enUS.humanInput.approval.noPending],
  ] as const;

  for (const [code, message] of cases) {
    mocks.submit.mockRejectedValueOnce(new Error(`Resume failed: ${code}`));
    await act(async () => {
      expect(
        await rendered.result.current.submitHitlApproval(
          "thread-1",
          request,
          responses,
        ),
      ).toBe(false);
    });
    expect(mocks.toastError).toHaveBeenLastCalledWith(message);
  }
});

test("stream errors preserve answered history while another failed submission stays pending", async () => {
  mocks.interrupt = { value: [secondRequest] };
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);

  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        createHitlApprovalResponses(request, { "call-1": "approve" })!,
      ),
    ).toBe(true);
  });
  expect(rendered.result.current.approvalRequests).toEqual([secondRequest]);

  mocks.submit.mockImplementation(async () => undefined);
  let failedSubmission!: Promise<boolean>;
  act(() => {
    failedSubmission = rendered.result.current.submitHitlApproval(
      "thread-1",
      secondRequest,
      createHitlApprovalResponses(secondRequest, { "call-2": "reject" })!,
    );
  });
  await act(async () => undefined);
  await act(async () => {
    streamCallbacks().onError(new Error("stream failed"));
    expect(await failedSubmission).toBe(false);
  });

  expect(rendered.result.current.approvalRequests).toEqual([secondRequest]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("a replay error reopens an accepted approval that is still actionable", async () => {
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);

  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        createHitlApprovalResponses(request, { "call-1": "approve" })!,
      ),
    ).toBe(true);
  });
  expect(rendered.result.current.approvalRequests).toEqual([]);

  await act(async () => {
    streamCallbacks().onError(new Error("replay failed"));
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  await act(async () => {
    streamCallbacks().onError(new Error("replay failed again"));
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("a replay error reopens an accepted approval still pending in REST metadata", async () => {
  mocks.interrupt = undefined;
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
        restInterrupts: { value: request },
      }),
    { wrapper },
  );
  await act(async () => undefined);

  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        createHitlApprovalResponses(request, { "call-1": "approve" })!,
      ),
    ).toBe(true);
  });
  expect(rendered.result.current.approvalRequests).toEqual([]);

  await act(async () => {
    streamCallbacks().onError(new Error("replay failed"));
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("a replay error preserves answers no longer present in live or REST interrupts", async () => {
  mocks.interrupt = { value: [request, secondRequest] };
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);

  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        createHitlApprovalResponses(request, { "call-1": "approve" })!,
      ),
    ).toBe(true);
  });
  mocks.interrupt = { value: secondRequest };
  rendered.rerender();
  await act(async () => {
    streamCallbacks().onError(new Error("replay failed"));
  });

  expect(rendered.result.current.approvalRequests).toEqual([secondRequest]);
});

test("rejects duplicate, extra, and foreign response identifiers before dispatch", async () => {
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const response = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })![0]!;
  const foreign = {
    ...response,
    request_id: "hitl_approval:ai-1:foreign",
    tool_call_id: "foreign",
  };
  const invalidBatches: HitlApprovalResponse[][] = [
    [response, response],
    [response, foreign],
    [foreign],
    [{ ...response, request_id: "hitl_approval:ai-1:foreign" }],
  ];

  for (const responses of invalidBatches) {
    await act(async () => {
      expect(
        await rendered.result.current.submitHitlApproval(
          "thread-1",
          request,
          responses,
        ),
      ).toBe(false);
    });
  }
  expect(mocks.submit).not.toHaveBeenCalled();
});

test("abort resolves the pending approval and permits an immediate retry", async () => {
  mocks.submit.mockImplementation(async () => undefined);
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);

  await act(async () => {
    await rendered.result.current.thread.stop();
    expect(await submission).toBe(false);
  });
  expect(mocks.stop).toHaveBeenCalledTimes(1);
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-retry" });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);
});

test("finish without creation resolves failure and unlocks another submission", async () => {
  mocks.submit.mockImplementation(async () => undefined);
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "reject",
  })!;
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);

  await act(async () => {
    streamCallbacks().onFinish({ values: {} });
    expect(await submission).toBe(false);
  });
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-retry" });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);
});

test("a stalled acceptance times out and permits a fresh submission", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);

  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await submission).toBe(false);
  });
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-retry" });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);
});

test("late creation after the acceptance deadline clears the stale approval", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);

  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await submission).toBe(false);
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);

  await act(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-late-acceptance",
    });
  });
  expect(rendered.result.current.approvalRequests).toEqual([]);
  expect(rendered.result.current.hasPendingApproval).toBe(false);
});

test("late creation resolves a timed-out request before a different retry", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.interrupt = { value: [request, secondRequest] };
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  let firstSubmission!: Promise<boolean>;
  act(() => {
    firstSubmission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "approve" })!,
    );
  });
  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await firstSubmission).toBe(false);
  });

  const secondResponses = createHitlApprovalResponses(secondRequest, {
    "call-2": "reject",
  })!;
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        secondRequest,
        secondResponses,
      ),
    ).toBe(false);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.stop).toHaveBeenCalledTimes(1);

  await act(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-late-old-request",
    });
  });
  expect(rendered.result.current.approvalRequests).toEqual([secondRequest]);

  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-current-request",
    });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        secondRequest,
        secondResponses,
      ),
    ).toBe(true);
  });
  expect(rendered.result.current.approvalRequests).toEqual([]);
});

test("a different retry waits for metadata when the timed-out request never emits", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.interrupt = { value: [request, secondRequest] };
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    ({ restInterrupts, restInterruptsLoading }) =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
        restInterrupts,
        restInterruptsLoading,
      }),
    {
      initialProps: {
        restInterrupts: { value: [request, secondRequest] },
        restInterruptsLoading: false,
      },
      wrapper,
    },
  );
  await act(async () => undefined);
  let firstSubmission!: Promise<boolean>;
  act(() => {
    firstSubmission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "approve" })!,
    );
  });
  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await firstSubmission).toBe(false);
  });

  const secondResponses = createHitlApprovalResponses(secondRequest, {
    "call-2": "reject",
  })!;
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        secondRequest,
        secondResponses,
      ),
    ).toBe(false);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.stop).toHaveBeenCalledTimes(1);

  rendered.rerender({
    restInterrupts: { value: [secondRequest] },
    restInterruptsLoading: true,
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        secondRequest,
        secondResponses,
      ),
    ).toBe(false);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(mocks.stop).toHaveBeenCalledTimes(1);

  rendered.rerender({
    restInterrupts: { value: [secondRequest] },
    restInterruptsLoading: false,
  });
  await act(async () => undefined);
  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-after-metadata-resolution",
    });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        secondRequest,
        secondResponses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);
  expect(mocks.stop).toHaveBeenCalledTimes(1);
});

test("unmount cancels late timeout reconciliation", async () => {
  mocks.submit.mockImplementation(async () => undefined);
  const { useThreadStream } = await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "approve" })!,
    );
  });

  rendered.unmount();
  await act(async () => {
    expect(await submission).toBe(false);
  });
  await act(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-after-unmount",
    });
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("an error cancels late timeout reconciliation", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      }),
    { wrapper },
  );
  await act(async () => undefined);
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "approve" })!,
    );
  });
  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await submission).toBe(false);
    streamCallbacks().onError(new Error("resume failed"));
  });

  await act(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-after-error",
    });
  });
  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("thread switching cancels late timeout reconciliation", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.submit.mockImplementation(async () => undefined);
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    ({ threadId }) =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId,
      }),
    { initialProps: { threadId: "thread-1" }, wrapper },
  );
  await act(async () => undefined);
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      createHitlApprovalResponses(request, { "call-1": "approve" })!,
    );
  });
  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await submission).toBe(false);
  });

  rendered.rerender({ threadId: "thread-2" });
  await act(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-1",
      run_id: "run-after-switch",
    });
  });
  rendered.rerender({ threadId: "thread-1" });
  await act(async () => undefined);

  expect(rendered.result.current.approvalRequests).toEqual([request]);
  expect(rendered.result.current.hasPendingApproval).toBe(true);
});

test("a never-settling submit is stopped on timeout and supports retry and thread switching", async () => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const { HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS, useThreadStream } =
    await import("@/core/threads/hooks");
  const rendered = renderHook(
    ({ threadId }) =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId,
      }),
    { initialProps: { threadId: "thread-1" }, wrapper },
  );
  mocks.submit.mockImplementation(() => {
    // The SDK enters its real loading state as soon as the resume is queued.
    mocks.isLoading = true;
    rendered.rerender({ threadId: "thread-1" });
    return new Promise<undefined>(() => undefined);
  });
  mocks.stop.mockImplementation(async () => {
    mocks.isLoading = false;
    rendered.rerender({ threadId: "thread-1" });
  });
  await act(async () => undefined);
  const responses = createHitlApprovalResponses(request, {
    "call-1": "approve",
  })!;
  let submission!: Promise<boolean>;
  act(() => {
    submission = rendered.result.current.submitHitlApproval(
      "thread-1",
      request,
      responses,
    );
  });
  await act(async () => undefined);
  expect(rendered.result.current.thread.isLoading).toBe(true);

  await act(async () => {
    await rs.advanceTimersByTimeAsync(HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
    expect(await submission).toBe(false);
  });
  expect(mocks.stop).toHaveBeenCalledTimes(1);
  expect(mocks.toastError).toHaveBeenCalledWith(
    enUS.humanInput.approval.submitTimeout,
  );
  expect(rendered.result.current.thread.isLoading).toBe(false);
  expect(rendered.result.current.hasPendingApproval).toBe(true);

  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({ thread_id: "thread-1", run_id: "run-retry" });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-1",
        request,
        responses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(2);

  rendered.rerender({ threadId: "thread-2" });
  await act(async () => undefined);
  mocks.submit.mockImplementation(async () => {
    streamCallbacks().onCreated({
      thread_id: "thread-2",
      run_id: "run-after-switch",
    });
  });
  await act(async () => {
    expect(
      await rendered.result.current.submitHitlApproval(
        "thread-2",
        request,
        responses,
      ),
    ).toBe(true);
  });
  expect(mocks.submit).toHaveBeenCalledTimes(3);
});

test("older in-flight thread metadata never hides a newly arrived live stream approval", async () => {
  const { useThreadMetadata, useThreadStream } =
    await import("@/core/threads/hooks");
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const threadWrapper = ({ children }: { children: ReactNode }) =>
    createElement(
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
  const threadId = "thread-live-pause";
  mocks.interrupt = undefined;
  let metadataCall = 0;
  let resolveStaleRefetch!: () => void;
  let resolvePostFinishRefetch!: () => void;

  rs.stubGlobal("fetch", async (input: unknown) => {
    const url = String(input);
    if (url.includes("/messages/page")) {
      return new Response(
        JSON.stringify({ data: [], has_more: false, next_before_seq: null }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/runs")) {
      return new Response(JSON.stringify([]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.includes(`/threads/${threadId}`)) {
      metadataCall += 1;
      if (metadataCall === 1) {
        return new Response(
          JSON.stringify({
            thread_id: threadId,
            status: "idle",
            metadata: {},
            values: {},
            interrupts: {},
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (metadataCall === 2) {
        await new Promise<void>((resolve) => {
          resolveStaleRefetch = resolve;
        });
        return new Response(
          JSON.stringify({
            thread_id: threadId,
            status: "idle",
            metadata: {},
            values: {},
            interrupts: {},
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      await new Promise<void>((resolve) => {
        resolvePostFinishRefetch = resolve;
      });
      return new Response(
        JSON.stringify({
          thread_id: threadId,
          status: "interrupted",
          metadata: {},
          values: {},
          interrupts: { task: [{ id: "int-1", value: request }] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });

  const rendered = renderHook(
    () => {
      const metadata = useThreadMetadata(threadId);
      const stream = useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId,
        restInterrupts: metadata.data?.interrupts,
        restInterruptsLoading: metadata.isLoading,
        restInterruptsError: metadata.isError,
        restInterruptsUpdatedAt: metadata.dataUpdatedAt,
      });
      return { metadata, stream };
    },
    { wrapper: threadWrapper },
  );

  await waitFor(() =>
    expect(rendered.result.current.metadata.data?.status).toBe("idle"),
  );

  // Start a metadata refetch BEFORE the live stream pauses on a new approval.
  void queryClient.invalidateQueries({
    queryKey: ["thread", "metadata", threadId],
  });
  await waitFor(() => expect(metadataCall).toBe(2));

  // Stream finishes with a new live approval; onFinish invalidates metadata.
  await act(async () => {
    mocks.interrupt = { value: request };
    streamCallbacks().onCreated({ thread_id: threadId, run_id: "run-pause" });
    streamCallbacks().onFinish({ values: {} }, { run_id: "run-pause" });
  });
  rendered.rerender();

  // Even if the older pre-pause metadata fetch resolves late with interrupts={},
  // the newly arrived live approval must remain visible.
  await act(async () => {
    resolveStaleRefetch();
  });
  await act(async () => undefined);
  expect(rendered.result.current.stream.approvalRequests).toEqual([request]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(true);

  if (resolvePostFinishRefetch) {
    await act(async () => {
      resolvePostFinishRefetch();
    });
  }
});

const workerId = "coord-worker-rapid";
const metadataKey = ["thread", "metadata", workerId, false];

function workerMetadata(approval?: HitlApprovalRequest) {
  return {
    thread_id: workerId,
    status: approval ? "interrupted" : "idle",
    metadata: {},
    values: {},
    interrupts: approval ? { task: [{ id: "int-1", value: approval }] } : {},
  };
}

function workerHistory(
  approval?: HitlApprovalRequest,
  next = ["HitlApprovalMiddleware.after_model"],
) {
  return [
    {
      checkpoint_id: "checkpoint",
      values: { messages: [] },
      next,
      tasks: [
        {
          id: "task",
          interrupts: workerMetadata(approval).interrupts.task ?? [],
        },
      ],
    },
  ];
}

function heldResponse() {
  let release!: (value: Response) => void;
  const promise = new Promise<Response>((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

// Let the SDK load and retain its own checkpoint. Only the HTTP responses are controlled.
async function renderWorker({
  cached,
  history = Response.json(workerHistory(request)),
  metadata,
  runs = [],
  streamRun,
}: {
  cached?: ReturnType<typeof workerMetadata>;
  history?: Response | Promise<Response>;
  metadata: (signal?: AbortSignal | null) => Response | Promise<Response>;
  runs?: unknown[];
  streamRun?: (body: unknown) => Response;
}) {
  mocks.sdk = await rs.importActual<Sdk>("@langchain/langgraph-sdk/react");
  const { useThreadMetadata, useThreadStream } =
    await import("@/core/threads/hooks");
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  if (cached) queryClient.setQueryData(metadataKey, cached);
  const getMetadata = rs.fn(metadata);
  const getHistory = rs.fn(() => history);
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/messages/page")) {
      return Response.json({
        data: [],
        has_more: false,
        next_before_seq: null,
      });
    }
    if (streamRun && url.includes("/runs/stream")) {
      if (typeof init?.body !== "string")
        throw new Error("Expected a JSON body");
      return streamRun(JSON.parse(init.body));
    }
    if (url.includes("/runs")) return Response.json(runs);
    if (url.endsWith("/history")) return getHistory();
    if (url.endsWith(`/threads/${workerId}`)) return getMetadata(init?.signal);
    throw new Error(`Unexpected fetch: ${url}`);
  });

  const rendered = renderHook(
    () => {
      const metadata = useThreadMetadata(workerId);
      const stream = useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: workerId,
        hiddenFromThreadLists: true,
        restInterrupts: metadata.data?.interrupts,
        restInterruptsLoading: metadata.isLoading,
        restInterruptsError: metadata.isError,
        restInterruptsUpdatedAt: metadata.dataUpdatedAt,
      });
      return { metadata, stream };
    },
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>
          <I18nContext.Provider
            value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
          >
            {children}
          </I18nContext.Provider>
        </QueryClientProvider>
      ),
    },
  );
  await waitFor(() => expect(getHistory).toHaveBeenCalledTimes(1));
  return { ...rendered, queryClient, getMetadata, getHistory };
}

test("SDK resumes a persisted legacy approval from REST without pinning the history checkpoint", async () => {
  const ids = [null, "", "", " ", "same", "same"];
  const actions = ids.map((id) => ({
    ...request.actions[0],
    tool_call_id: id,
    request_id: `hitl_approval:ai-1:${id ?? "None"}`,
  }));
  const value = {
    ...request,
    request_id: actions[0]!.request_id,
    actions,
    pending_tool_call_ids: ids,
  };
  const streamRun = rs.fn(
    (_body: unknown) =>
      new Response("event: end\ndata: {}\n\n", {
        headers: {
          "Content-Type": "text/event-stream",
          "Content-Location": `/threads/${workerId}/runs/run-legacy`,
        },
      }),
  );
  const { result } = await renderWorker({
    history: Response.json(workerHistory()),
    metadata: () =>
      Response.json({
        ...workerMetadata(),
        status: "interrupted",
        interrupts: { task: [{ id: "old", value }] },
      }),
    streamRun,
  });
  await waitFor(() =>
    expect(result.current.stream.approvalRequests).toHaveLength(1),
  );
  const legacy = result.current.stream.approvalRequests[0]!;
  const batch = createHitlApprovalResponses(
    legacy,
    Object.fromEntries(
      legacy.actions.map((action) => [action.tool_call_id, "reject"]),
    ),
  )!;
  await act(async () => {
    expect(
      await result.current.stream.submitHitlApproval(workerId, legacy, batch),
    ).toBe(true);
  });
  expect(streamRun).toHaveBeenCalledTimes(1);
  const body = streamRun.mock.calls[0]![0];
  expect(body).toMatchObject({
    command: {
      resume: {
        responses: actions.map(({ request_id, tool_call_id }) => ({
          request_id,
          tool_call_id,
          option_id: "reject",
        })),
      },
    },
  });
  expect(body).not.toHaveProperty("checkpoint_id");
  expect(body).not.toHaveProperty("checkpoint.checkpoint_id");
});

test("fresh thread metadata supersedes stale stream approval after an external resume completes", async () => {
  let serverThread = workerMetadata(request);
  const { result, queryClient, getMetadata } = await renderWorker({
    metadata: () => Response.json(serverThread),
  });
  await waitFor(() => {
    expect(result.current.stream.thread.interrupt).toMatchObject({
      value: request,
    });
    expect(result.current.metadata.data?.status).toBe("interrupted");
  });
  expect(result.current.stream.approvalRequests).toEqual([request]);
  expect(result.current.stream.hasPendingApproval).toBe(true);
  expect(getMetadata).toHaveBeenCalledTimes(1);

  serverThread = workerMetadata();
  invalidateWorkerThreadQueries(queryClient, workerId);
  await waitFor(() =>
    expect(result.current.metadata.data?.status).toBe("idle"),
  );
  expect(result.current.stream.approvalRequests).toEqual([]);
  expect(result.current.stream.hasPendingApproval).toBe(false);

  serverThread = workerMetadata(secondRequest);
  invalidateWorkerThreadQueries(queryClient, workerId);
  await waitFor(() =>
    expect(result.current.metadata.data?.status).toBe("interrupted"),
  );
  expect(result.current.stream.approvalRequests).toEqual([secondRequest]);
  expect(result.current.stream.hasPendingApproval).toBe(true);
});

test("a cancelled metadata GET cannot lend its sequence to cached idle data", async () => {
  const first = heldResponse();
  const second = heldResponse();
  const { result, rerender, queryClient, getMetadata } = await renderWorker({
    cached: workerMetadata(),
    metadata: () => first.promise,
  });
  await waitFor(() =>
    expect(result.current.stream.approvalRequests).toEqual([request]),
  );
  const cached = result.current.metadata.data;
  const updatedAt = result.current.metadata.dataUpdatedAt;
  void queryClient.invalidateQueries({ queryKey: metadataKey });
  await waitFor(() => expect(getMetadata).toHaveBeenCalledTimes(1));
  getMetadata.mockImplementation(() => second.promise);
  const refetch = queryClient.invalidateQueries({ queryKey: metadataKey });
  await waitFor(() => expect(getMetadata).toHaveBeenCalledTimes(2));

  // The transport ignores cancellation. Force a render while the replacement is still pending.
  await act(async () => first.release(Response.json(workerMetadata())));
  rerender();
  expect(result.current.metadata.data).toBe(cached);
  expect(result.current.metadata.dataUpdatedAt).toBe(updatedAt);
  expect(result.current.metadata.isFetching).toBe(true);
  expect(result.current.stream.approvalRequests).toEqual([request]);
  expect(result.current.stream.hasPendingApproval).toBe(true);
  expect(getMetadata.mock.calls[0]?.[0]?.aborted).toBe(true);

  await act(async () => {
    second.release(Response.json(workerMetadata()));
    await refetch;
  });
  await waitFor(() =>
    expect(result.current.stream.hasPendingApproval).toBe(false),
  );
  expect(getMetadata).toHaveBeenCalledTimes(2);
});

test("a refetch error preserves a confirmed resolution even if runs still report waiting", async () => {
  const { result, queryClient, getMetadata } = await renderWorker({
    metadata: () => Response.json(workerMetadata(request)),
    runs: [
      {
        run_id: "run",
        status: "waiting_for_input",
        metadata: { hitl_approval: request },
      },
    ],
  });
  await waitFor(() => {
    expect(result.current.stream.thread.interrupt).toMatchObject({
      value: request,
    });
    expect(result.current.stream.waitingForInputRunIds.has("run")).toBe(true);
    expect(result.current.metadata.isSuccess).toBe(true);
  });
  getMetadata.mockImplementation(() => Response.json(workerMetadata()));
  invalidateWorkerThreadQueries(queryClient, workerId);
  await waitFor(() =>
    expect(result.current.stream.hasPendingApproval).toBe(false),
  );
  const confirmed = result.current.metadata.data;
  getMetadata.mockImplementation(() => new Response(null, { status: 400 }));
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: metadataKey });
  });
  await waitFor(() =>
    expect(result.current.metadata.isRefetchError).toBe(true),
  );
  expect(result.current.metadata.data).toBe(confirmed);
  expect(result.current.stream.approvalRequests).toEqual([]);
  expect(result.current.stream.hasPendingApproval).toBe(false);
});

test("an initial metadata error keeps the paused history fallback", async () => {
  const { result } = await renderWorker({
    metadata: () => new Response(null, { status: 400 }),
    history: Response.json(workerHistory()),
  });
  await waitFor(() => {
    expect(result.current.metadata.isLoadingError).toBe(true);
    expect(result.current.stream.thread.isThreadLoading).toBe(false);
    expect(result.current.stream.isHistoryLoading).toBe(false);
  });
  expect(result.current.stream.approvalRequests).toEqual([]);
  expect(result.current.stream.hasPendingApproval).toBe(true);
});

test("overlapping metadata refetch cannot hide a newer history approval without SSE", async () => {
  const history = heldResponse();
  const check = heldResponse();
  const { result, queryClient, getMetadata } = await renderWorker({
    cached: workerMetadata(),
    history: history.promise,
    metadata: () => Response.json(workerMetadata()),
  });
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: metadataKey });
  });
  expect(getMetadata).toHaveBeenCalledTimes(1);
  getMetadata.mockImplementation(() => check.promise);
  await act(async () =>
    history.release(Response.json(workerHistory(request, ["tools"]))),
  );
  await waitFor(() =>
    expect(result.current.stream.approvalRequests).toEqual([request]),
  );
  expect(result.current.stream.hasPendingApproval).toBe(true);
  await waitFor(() => expect(getMetadata).toHaveBeenCalledTimes(2));
  await act(async () => check.release(Response.json(workerMetadata(request))));
  await waitFor(() =>
    expect(result.current.metadata.data?.status).toBe("interrupted"),
  );
  expect(result.current.stream.approvalRequests).toEqual([request]);
  expect(result.current.stream.hasPendingApproval).toBe(true);

  // A later external resolution still supersedes the pause.
  getMetadata.mockImplementation(() => Response.json(workerMetadata()));
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: metadataKey });
  });
  await waitFor(() =>
    expect(result.current.stream.hasPendingApproval).toBe(false),
  );
  expect(result.current.stream.approvalRequests).toEqual([]);
  expect(getMetadata).toHaveBeenCalledTimes(3);
});

for (const metadataFirst of [true, false]) {
  test(`rechecks a stale pause once after external resume (metadata returns first: ${metadataFirst})`, async () => {
    const history = heldResponse();
    const idle = heldResponse();
    const { result, queryClient, getMetadata, getHistory, rerender } =
      await renderWorker({
        cached: workerMetadata(request),
        history: history.promise,
        metadata: () => idle.promise,
      });
    expect(result.current.stream.approvalRequests).toEqual([request]);
    invalidateWorkerThreadQueries(queryClient, workerId);
    await waitFor(() => expect(getMetadata).toHaveBeenCalledTimes(1));
    getMetadata.mockImplementation(() => Response.json(workerMetadata()));

    if (metadataFirst) {
      await act(async () => idle.release(Response.json(workerMetadata())));
      await waitFor(() =>
        expect(result.current.stream.hasPendingApproval).toBe(false),
      );
    }
    await act(async () =>
      history.release(Response.json(workerHistory(request))),
    );
    await waitFor(() =>
      expect(result.current.stream.thread.interrupt).toMatchObject({
        value: request,
      }),
    );
    if (!metadataFirst) {
      await act(async () => idle.release(Response.json(workerMetadata())));
    }
    await waitFor(() => {
      expect(getMetadata).toHaveBeenCalledTimes(2);
      expect(result.current.metadata.isFetching).toBe(false);
      expect(result.current.stream.hasPendingApproval).toBe(false);
    });
    rerender();
    expect(result.current.stream.approvalRequests).toEqual([]);
    expect(getMetadata).toHaveBeenCalledTimes(2);
    expect(getHistory).toHaveBeenCalledTimes(1);
  });
}

test("a GET already in flight at history receipt cannot count as the recheck", async () => {
  const history = heldResponse();
  const pending = heldResponse();
  const { result, queryClient, getMetadata } = await renderWorker({
    history: history.promise,
    metadata: () => Response.json(workerMetadata()),
  });
  await waitFor(() =>
    expect(result.current.metadata.data?.status).toBe("idle"),
  );
  getMetadata.mockImplementation(() => pending.promise);
  void queryClient.invalidateQueries({ queryKey: metadataKey });
  await waitFor(() => expect(getMetadata).toHaveBeenCalledTimes(2));
  getMetadata.mockImplementation(() => Response.json(workerMetadata()));

  await act(async () => history.release(Response.json(workerHistory(request))));
  await waitFor(() =>
    expect(result.current.stream.approvalRequests).toEqual([request]),
  );
  expect(getMetadata).toHaveBeenCalledTimes(2);
  await act(async () => pending.release(Response.json(workerMetadata())));
  await waitFor(() =>
    expect(result.current.stream.hasPendingApproval).toBe(false),
  );
  expect(getMetadata).toHaveBeenCalledTimes(3);
});

for (const approval of [request, undefined]) {
  test(`a failed overlap recheck preserves the pause without retrying (${approval ? "interrupt" : "node only"})`, async () => {
    const pending = heldResponse();
    const { result, getMetadata, rerender } = await renderWorker({
      history: Response.json(workerHistory(approval)),
      metadata: () => pending.promise,
    });
    await waitFor(() =>
      expect(result.current.stream.thread.isThreadLoading).toBe(false),
    );
    getMetadata.mockImplementation(() => new Response(null, { status: 400 }));
    await act(async () => pending.release(Response.json(workerMetadata())));
    await waitFor(() =>
      expect(result.current.metadata.isRefetchError).toBe(true),
    );
    rerender();
    expect(result.current.stream.approvalRequests).toEqual(
      approval ? [request] : [],
    );
    expect(result.current.stream.hasPendingApproval).toBe(true);
    expect(getMetadata).toHaveBeenCalledTimes(2);
  });
}

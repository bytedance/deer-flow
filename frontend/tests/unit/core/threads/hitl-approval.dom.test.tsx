import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { invalidateWorkerThreadQueries } from "@/core/coordination/hooks";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import {
  createHitlApprovalResponses,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
} from "@/core/messages/human-input";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";

const mocks = rs.hoisted(() => ({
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
  useStream: (options: unknown) => {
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
    config: { recursion_limit: 1000 },
    context: {
      model_name: "paused-model",
      conversation_references: ["authorized-thread"],
    },
  });
  expect("streamSubgraphs" in options!).toBe(false);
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

test("fresh thread metadata supersedes stale stream approval after an external resume completes", async () => {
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
  const threadId = "coord-worker-rapid";
  let serverThread: Record<string, unknown> = {
    thread_id: threadId,
    status: "interrupted",
    metadata: {},
    values: {},
    interrupts: { task: [{ id: "int-1", value: request }] },
  };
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
    if (url.includes(`/threads/${threadId}/history`)) {
      return new Response(
        JSON.stringify([
          {
            values: { messages: [] },
            next: ["HitlApprovalMiddleware.after_model"],
            tasks: [
              { id: "task", interrupts: [{ id: "int-1", value: request }] },
            ],
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes(`/threads/${threadId}`)) {
      return new Response(JSON.stringify(serverThread), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });

  const rendered = renderHook(
    () => {
      const metadata = useThreadMetadata(threadId);
      const stream = useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId,
        hiddenFromThreadLists: true,
        restInterrupts: metadata.data?.interrupts,
        restInterruptsLoading: metadata.isLoading,
        restInterruptsError: metadata.isError,
        restInterruptsUpdatedAt: metadata.dataUpdatedAt,
      });
      return { metadata, stream };
    },
    { wrapper: threadWrapper },
  );

  // Simulate the SDK's initial history read while paused on the first approval.
  const sdkClient = (
    mocks.useStreamOptions as {
      client: {
        threads: {
          getHistory: (id: string, opts?: unknown) => Promise<unknown>;
        };
      };
    }
  ).client;
  await act(async () => {
    await sdkClient.threads.getHistory(threadId, { limit: 1 });
  });
  await waitFor(() =>
    expect(rendered.result.current.metadata.data?.status).toBe("interrupted"),
  );
  expect(rendered.result.current.stream.approvalRequests).toEqual([request]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(true);

  // Worker approval is submitted via REST and completes without an SSE run on
  // this client, leaving useStream's cached interrupt stale on the first pause.
  serverThread = {
    thread_id: threadId,
    status: "idle",
    metadata: {},
    values: {},
    interrupts: {},
  };
  await act(async () => {
    invalidateWorkerThreadQueries(queryClient, threadId);
  });
  await waitFor(() =>
    expect(rendered.result.current.metadata.data?.status).toBe("idle"),
  );
  expect(rendered.result.current.stream.approvalRequests).toEqual([]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(false);

  // If the worker pauses on a second approval without SSE, show only the new one.
  serverThread = {
    thread_id: threadId,
    status: "interrupted",
    metadata: {},
    values: {},
    interrupts: { task: [{ id: "int-2", value: secondRequest }] },
  };
  await act(async () => {
    invalidateWorkerThreadQueries(queryClient, threadId);
  });
  await waitFor(() =>
    expect(rendered.result.current.metadata.data?.status).toBe("interrupted"),
  );
  expect(rendered.result.current.stream.approvalRequests).toEqual([
    secondRequest,
  ]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(true);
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

test("overlapping metadata refetch cannot hide a newer history approval without SSE", async () => {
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
  const threadId = "thread-overlapping-history-metadata";
  mocks.interrupt = undefined;
  let resolveHistory!: () => void;
  let metadataCalls = 0;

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
    if (url.includes(`/threads/${threadId}/history`)) {
      await new Promise<void>((resolve) => {
        resolveHistory = resolve;
      });
      return new Response(
        JSON.stringify([
          {
            values: {},
            next: ["tools"],
            tasks: [{ interrupts: [{ id: "int-new", value: request }] }],
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes(`/threads/${threadId}`)) {
      metadataCalls += 1;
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

  await waitFor(() => expect(metadataCalls).toBe(1));

  // 1) SDK starts /history while the thread is still idle.
  const sdkClient = (
    mocks.useStreamOptions as {
      client: {
        threads: {
          getHistory: (id: string, opts?: unknown) => Promise<unknown>;
        };
      };
    }
  ).client;
  const historyPromise = sdkClient.threads.getHistory(threadId, { limit: 1 });
  await waitFor(() => expect(resolveHistory).toBeTypeOf("function"));

  // 2) While /history is still pending, metadata refetches and reads empty interrupts
  // before the backend pauses on a new HITL approval.
  await act(async () => {
    await queryClient.invalidateQueries({
      queryKey: ["thread", "metadata", threadId],
    });
  });
  await waitFor(() => expect(metadataCalls).toBe(2));

  // 3) Backend pauses on a new HITL approval and /history observes it without any SSE run.
  await act(async () => {
    mocks.interrupt = { value: request };
    resolveHistory();
    await historyPromise;
  });
  rendered.rerender();

  expect(rendered.result.current.stream.approvalRequests).toEqual([request]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(true);

  // 4) A metadata refetch started strictly after /history settled still supersedes
  // the stale history approval once it resolves externally.
  await act(async () => {
    await queryClient.invalidateQueries({
      queryKey: ["thread", "metadata", threadId],
    });
  });
  await waitFor(() => expect(metadataCalls).toBe(3));
  expect(rendered.result.current.stream.approvalRequests).toEqual([]);
  expect(rendered.result.current.stream.hasPendingApproval).toBe(false);
});

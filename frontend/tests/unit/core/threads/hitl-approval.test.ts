import { describe, expect, it } from "@rstest/core";

import {
  createHitlApprovalResponses,
  extractHitlApprovalRequests,
  parseApprovalArgsSummary,
  parseHitlApprovalRequest,
  type HitlApprovalRequest,
} from "@/core/messages/human-input";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import {
  buildHitlApprovalSubmitOptions,
  deriveHitlApprovalState,
} from "@/core/threads/hooks";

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
    {
      tool_call_id: "call-2",
      tool_name: "bash",
      args_summary: JSON.stringify({ command: "pwd" }),
      request_id: "hitl_approval:ai-1:call-2",
    },
  ],
  allowed_decisions: ["approve", "reject"],
  pending_tool_call_ids: ["call-1", "call-2"],
};

describe("parseHitlApprovalRequest", () => {
  it.each([
    null,
    { ...request, kind: "human_input_request" },
    { ...request, version: 2 },
    { ...request, request_id: " " },
    { ...request, actions: [], pending_tool_call_ids: [] },
    { ...request, allowed_decisions: ["approve", "approve"] },
    { ...request, allowed_decisions: ["maybe"] },
    {
      ...request,
      actions: [request.actions[0], request.actions[0]],
    },
    {
      ...request,
      actions: [
        request.actions[0],
        { ...request.actions[1], tool_call_id: "call-1" },
      ],
    },
    {
      ...request,
      actions: [
        request.actions[0],
        { ...request.actions[1], args_summary: null },
      ],
    },
    { ...request, pending_tool_call_ids: ["call-1", "missing"] },
    { ...request, pending_tool_call_ids: ["call-1", "call-1"] },
  ])("rejects malformed request %#", (value) => {
    expect(parseHitlApprovalRequest(value)).toBeNull();
  });
});

describe("HITL approval interrupt state", () => {
  it("recognizes blank v1 IDs without trimming addressable IDs", () => {
    const parse = (id: string) =>
      parseHitlApprovalRequest({
        ...request,
        actions: [{ ...request.actions[0]!, tool_call_id: id }],
        pending_tool_call_ids: [id],
      });
    for (const char of "\u001c\u001d\u001e\u001f\u0085\ufeff\u00a0\u2003\u2028\u2029\u3000") {
      expect(parse(char)?.legacyToolCallIds).toEqual([char]);
      const real = char + "real" + char;
      expect(parse(real)?.actions[0]?.tool_call_id).toBe(real);
    }
    expect(parse("\u200b")?.legacyToolCallIds).toBeUndefined();
  });

  it("preserves original legacy identities from polling through SDK resume", () => {
    const value = {
      ...request,
      actions: request.actions.map((action) => ({
        ...action,
        tool_call_id: null,
        request_id: "same",
      })),
      pending_tool_call_ids: [null, null],
    };
    const state = deriveHitlApprovalState({
      liveInterrupt: { value },
      restInterrupts: { task: [{ value }] },
      historyLoading: false,
      next: [],
      answeredRequestIds: new Set(),
    });
    expect(state.requests).toHaveLength(1);
    const legacy = state.requests[0]!;
    const decisions = (option: "approve" | "reject") =>
      Object.fromEntries(legacy.actions.map((a) => [a.tool_call_id, option]));
    expect(
      createHitlApprovalResponses(legacy, decisions("approve")),
    ).toBeNull();
    const responses = createHitlApprovalResponses(legacy, decisions("reject"))!;
    const options = buildHitlApprovalSubmitOptions({
      threadId: "thread",
      settings: DEFAULT_LOCAL_SETTINGS.context,
      responses,
    });
    expect(options.checkpoint).toBeNull();
    expect(options.command.resume.responses.map((r) => r.tool_call_id)).toEqual(
      [null, null],
    );
    expect(parseHitlApprovalRequest({ ...value, version: 2 })).toBeNull();
    for (const id of ["", " ", 1, false]) {
      const malformed = {
        ...request,
        actions: [{ ...request.actions[0], tool_call_id: id }],
        pending_tool_call_ids: [id],
      };
      if (typeof id === "string") {
        expect(parseHitlApprovalRequest(malformed)?.legacyToolCallIds).toEqual([
          id,
        ]);
        expect(
          parseHitlApprovalRequest({ ...malformed, version: 2 }),
        ).toBeNull();
      } else {
        expect(parseHitlApprovalRequest(malformed)).toBeNull();
        expect(
          parseHitlApprovalRequest({
            ...malformed,
            actions: [...malformed.actions, ...malformed.actions],
            pending_tool_call_ids: [id, id],
          }),
        ).toBeNull();
      }
    }
    expect(
      parseHitlApprovalRequest({ ...value, transport: "live", run_id: "live" }),
    ).toBeNull();
    expect(
      parseHitlApprovalRequest({
        ...value,
        pending_tool_call_ids: [null, "other"],
      }),
    ).toBeNull();
  });

  it("filters static breakpoints and locks the reload window by default", () => {
    expect(extractHitlApprovalRequests({ when: "breakpoint" })).toEqual([]);
    const loading = deriveHitlApprovalState({
      liveInterrupt: { when: "breakpoint" },
      historyLoading: true,
      next: ["HitlApprovalMiddleware.after_model"],
      answeredRequestIds: new Set(),
    });
    expect(loading.requests).toEqual([]);
    expect(loading.hasPendingApproval).toBe(true);

    const loaded = deriveHitlApprovalState({
      liveInterrupt: { when: "breakpoint" },
      historyLoading: false,
      next: ["tools"],
      answeredRequestIds: new Set(),
    });
    expect(loaded.requests).toEqual([]);
    expect(loaded.hasPendingApproval).toBe(false);
  });

  it("stays locked when approval metadata fails for a paused snapshot", () => {
    const failed = deriveHitlApprovalState({
      liveInterrupt: undefined,
      restInterrupts: undefined,
      restInterruptsError: true,
      historyLoading: false,
      next: ["HitlApprovalMiddleware.after_model"],
      answeredRequestIds: new Set(),
    });
    expect(failed.requests).toEqual([]);
    expect(failed.hasPendingApproval).toBe(true);

    const notPaused = deriveHitlApprovalState({
      liveInterrupt: undefined,
      restInterruptsError: true,
      historyLoading: false,
      next: ["tools"],
      answeredRequestIds: new Set(),
    });
    expect(notPaused.hasPendingApproval).toBe(false);
  });

  it("does not show approval waiting for clarification-only history loading", () => {
    const loading = deriveHitlApprovalState({
      liveInterrupt: undefined,
      historyLoading: true,
      next: ["ask_clarification"],
      answeredRequestIds: new Set(),
    });
    expect(loading.requests).toEqual([]);
    expect(loading.hasPendingApproval).toBe(false);
  });

  it("reads live and REST interrupt shapes and honors local answered state", () => {
    const live = deriveHitlApprovalState({
      liveInterrupt: { id: "task-local-id", value: request },
      historyLoading: false,
      next: ["tools"],
      answeredRequestIds: new Set(),
    });
    expect(live.requests).toEqual([request]);
    expect(live.hasPendingApproval).toBe(true);

    const rest = deriveHitlApprovalState({
      liveInterrupt: undefined,
      restInterrupts: { "task-id": [{ id: "interrupt-id", value: request }] },
      historyLoading: false,
      next: ["tools"],
      answeredRequestIds: new Set([request.request_id]),
    });
    expect(rest.requests).toEqual([]);
    expect(rest.hasPendingApproval).toBe(false);
  });

  it("parses the backend's Python-repr string map without truncating replacements", () => {
    expect(
      parseApprovalArgsSummary(
        String.raw`{'path': '/tmp/a.txt', 'old_str': 'old\nsecond', 'new_str': "it's new"}`,
      ),
    ).toEqual({
      path: "/tmp/a.txt",
      old_str: "old\nsecond",
      new_str: "it's new",
    });
  });

  it("refuses to construct a partial response batch", () => {
    expect(
      createHitlApprovalResponses(request, { "call-1": "approve" }),
    ).toBeNull();
    expect(
      createHitlApprovalResponses(request, {
        "call-1": "approve",
        "call-2": "reject",
      }),
    ).toHaveLength(2);
  });
});

describe("HITL approval resume options", () => {
  it("uses the current head, resumable values stream, no hard-coded recursion limit, and paused send context", () => {
    const responses = createHitlApprovalResponses(request, {
      "call-1": "approve",
      "call-2": "approve",
    })!;
    const options = buildHitlApprovalSubmitOptions({
      threadId: "thread-1",
      settings: DEFAULT_LOCAL_SETTINGS.context,
      responses,
      extraContext: {
        model_name: "model-for-paused-turn",
        model_selection_requested: "model-for-paused-turn",
      },
      conversationReferences: ["referenced-thread"],
    });

    expect(options).toMatchObject({
      threadId: "thread-1",
      checkpoint: null,
      command: { resume: { responses } },
      streamMode: ["values"],
      streamResumable: true,
      context: {
        thread_id: "thread-1",
        model_name: "model-for-paused-turn",
        conversation_references: ["referenced-thread"],
      },
    });
    expect("streamSubgraphs" in options).toBe(false);
    expect(
      (options as { config?: Record<string, unknown> }).config?.recursion_limit,
    ).toBeUndefined();
  });
});

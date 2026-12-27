import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, it } from "@rstest/core";

import { getMessageGroups, type MessageGroup } from "@/core/messages/utils";
import {
  collectRenderedSubtasks,
  resolveRenderedSubtask,
} from "@/core/tasks/subtask-render";
import type { Subtask } from "@/core/tasks/types";

function baseTask(overrides: Partial<Subtask> = {}): Subtask {
  return {
    id: "task-1",
    status: "in_progress",
    subagent_type: "researcher",
    description: "Research the topic",
    prompt: "Find sources",
    ...overrides,
  };
}

const groupTaskKey = JSON.stringify(["group-1", "task-1"]);

function subagentGroup(messages: Message[]) {
  return {
    id: "group-1",
    type: "assistant:subagent",
    messages,
  } as const;
}

describe("collectRenderedSubtasks", () => {
  it("limits report evidence to the matching result after its invocation in this group", () => {
    const invocation = {
      type: "ai",
      content: "",
      tool_calls: [
        {
          id: "task-1",
          name: "task",
          args: {},
        },
      ],
    } as unknown as Message;
    const result = {
      type: "tool",
      name: "task",
      tool_call_id: "task-1",
      content: "done",
    } as Message;
    const resultFor = (group: MessageGroup) =>
      collectRenderedSubtasks(
        [group],
        { isLoading: false },
        "failed",
        "Subtask",
      )
        .byGroup.get(0)
        ?.get("task-1")?.resultMessage;
    expect(resultFor(subagentGroup([invocation, result]))).toBe(result);
    const pending = {
      ...result,
      additional_kwargs: { subagent_pending: true },
    };
    expect(resultFor(subagentGroup([invocation, pending, result]))).toBe(
      result,
    );
    for (const messages of [
      [result, invocation],
      [invocation],
      [invocation, { ...result, tool_call_id: "task-2" } as Message],
      [invocation, { ...result, name: "other_tool" } as Message],
      [invocation, { ...result, type: "ai" } as Message],
    ])
      expect(resultFor(subagentGroup(messages))).toBeUndefined();
    expect(
      resultFor({
        id: "other",
        type: "assistant",
        messages: [invocation, result],
      }),
    ).toBeUndefined();
  });
  const dispatch: Message = {
    type: "ai",
    content: "",
    tool_calls: [
      {
        id: "task-1",
        name: "task",
        args: {
          subagent_type: "researcher",
          description: "Research the topic",
          prompt: "Find sources",
        },
      },
    ],
  };

  it("derives an in-progress task while the subagent turn is still streaming", () => {
    const groups: MessageGroup[] = [
      { id: "group-0", type: "human", messages: [] },
      subagentGroup([dispatch]),
    ];

    const rendered = collectRenderedSubtasks(
      groups,
      { isLoading: true },
      "failed",
      "Subtask",
    );

    expect(rendered.byGroup.get(1)?.get("task-1")?.task).toMatchObject({
      id: groupTaskKey,
      status: "in_progress",
      subagent_type: "researcher",
    });
    expect(rendered.updates).toHaveLength(1);
  });

  // Persisted or mid-stream task calls can arrive without an args object.
  it.each([undefined, null])(
    "renders a task call whose args are %s with the subtask label",
    (args) => {
      const groups = [
        subagentGroup([
          {
            type: "ai",
            tool_calls: [{ id: "task-1", name: "task", args }],
            content: "",
          } as unknown as Message,
        ]),
      ];

      const rendered = collectRenderedSubtasks(
        groups,
        { isLoading: true },
        "Subtask failed",
        "Subtask",
      );

      expect(rendered.byGroup.get(0)?.get("task-1")?.task).toMatchObject({
        id: groupTaskKey,
        status: "in_progress",
        description: "Subtask",
      });
    },
  );

  it("marks a task as failed once its turn ended without a tool result", () => {
    const rendered = collectRenderedSubtasks(
      [subagentGroup([dispatch])],
      { isLoading: false },
      "Subtask failed",
      "Subtask",
    );

    expect(rendered.byGroup.get(0)?.get("task-1")?.task).toMatchObject({
      id: groupTaskKey,
      status: "failed",
      error: "Subtask failed",
    });
    expect(rendered.updates).toEqual([]);
  });

  it("keeps a task running only with evidence of the active run", () => {
    const input: Message = { type: "human", content: "Change format" };
    const steer: Message = {
      ...input,
      additional_kwargs: { run_input_id: "input", run_id: "active" },
    };
    const old = { run_id: "old" };
    const status = (messages: Message[], isLoading = true) => {
      const groups = getMessageGroups(messages);
      const rendered = collectRenderedSubtasks(
        groups,
        { isLoading, activeRunId: "active" },
        "failed",
        "Subtask",
      );
      return rendered.byGroup.get(groups.length - 2)?.get("task-1")?.task
        .status;
    };

    expect(status([dispatch, steer])).toBe("in_progress");
    expect(status([dispatch, input])).toBe("failed");
    expect(status([dispatch, { ...steer, ...old }])).toBe("failed");
    expect(status([{ ...dispatch, ...old }, steer])).toBe("failed");
    expect(status([dispatch, steer], false)).toBe("failed");
    const paused = { ...dispatch, ...old };
    const pending: Message = {
      type: "tool",
      name: "task",
      tool_call_id: "task-1",
      content: "",
      additional_kwargs: { subagent_pending: true, run_id: "active" },
    };
    expect(status([paused, pending, steer])).toBe("in_progress");
    expect(status([paused, pending, steer], false)).toBe("failed");
    expect(status([paused, { ...pending, tool_call_id: "other" }, steer])).toBe(
      "failed",
    );
    const prompt = {
      ...input,
      run_id: "active",
      additional_kwargs: { deerflow_seq: 1 },
    };
    expect(status([prompt, dispatch, input])).toBe("in_progress");
    expect(status([{ ...prompt, ...old }, dispatch, input])).toBe("failed");
  });

  it("waits for complete history before attributing untagged steps", () => {
    for (const hasMoreHistory of [undefined, true, false]) {
      const rendered = collectRenderedSubtasks(
        [subagentGroup([{ ...dispatch, run_id: "run" } as Message])],
        { isLoading: false, hasMoreHistory },
        "failed",
        "Subtask",
      );
      expect(
        rendered.byGroup.get(0)?.get("task-1")?.dispatchMessageId,
      ).toBeUndefined();
      expect(rendered.canUseLegacyHistory("run", "task-1")).toBe(
        hasMoreHistory === false,
      );
      expect(rendered.canUseLegacyLive("task-1")).toBe(
        hasMoreHistory === false,
      );
    }
  });

  it("scopes approved step history to each execution, including reused IDs", () => {
    const paused = { ...dispatch, id: "first", run_id: "paused" };
    const result: Message = {
      type: "tool",
      name: "task",
      tool_call_id: "task-1",
      content: "Done",
      additional_kwargs: { subagent_status: "completed" },
    };
    const runs = (otherRun: string, ...slots: Message[]) => {
      const rendered = collectRenderedSubtasks(
        [
          subagentGroup([paused, ...slots]),
          subagentGroup([
            { ...dispatch, id: "second", run_id: otherRun } as Message,
          ]),
        ],
        { isLoading: false, hasMoreHistory: false },
        "failed",
        "Subtask",
      );
      expect(rendered.canUseLegacyLive("task-1")).toBe(false);
      const cards = [0, 1].map(
        (index) => rendered.byGroup.get(index)!.get("task-1")!,
      );
      expect(cards.map((card) => card.dispatchMessageId)).toEqual([
        "first",
        "second",
      ]);
      const ids = cards.map((card) => card.executionRunId);
      for (const id of ids) {
        expect(rendered.canUseLegacyHistory(id, "task-1")).toBe(
          ids[0] !== ids[1],
        );
      }
      return ids;
    };
    const completed = { ...result, run_id: "executing" };
    const pending = {
      ...result,
      additional_kwargs: { subagent_pending: true, run_id: "executing" },
    };
    expect(runs("paused", completed)).toEqual(["executing", "paused"]);
    expect(runs("executing", completed)).toEqual(["executing", "executing"]);
    expect(runs("executing", pending)).toEqual(["executing", "executing"]);
    const unrelated = { ...completed, tool_call_id: "other" };
    expect(runs("executing", unrelated)).toEqual(["paused", "executing"]);
    const stale = { ...pending, run_id: "paused" };
    expect(runs("paused", completed, stale)).toEqual(["executing", "paused"]);
  });

  it("isolates a successful result from a failed call with the same ID in an earlier run", () => {
    const groups = [
      subagentGroup([
        {
          type: "ai",
          id: "first",
          run_id: "run-1",
          content: "",
          tool_calls: [{ id: "task-1", name: "task", args: {} }],
        } as Message,
        {
          type: "tool",
          tool_call_id: "task-1",
          content: "",
          additional_kwargs: {
            subagent_status: "failed",
            subagent_error: "timeout",
            subagent_token_usage: {
              input_tokens: 80,
              output_tokens: 20,
              total_tokens: 100,
            },
          },
        },
      ]),
      subagentGroup([
        {
          type: "ai",
          id: "second",
          run_id: "run-2",
          tool_calls: [
            {
              id: "task-1",
              name: "task",
              args: {
                subagent_type: "researcher",
                description: "Research the topic",
                prompt: "Find sources",
              },
            },
          ],
          content: "",
        } as unknown as Message,
        {
          type: "tool",
          tool_call_id: "task-1",
          content: "ignored by structured status",
          additional_kwargs: {
            subagent_status: "completed",
            subagent_result_brief: "done",
          },
        } as unknown as Message,
      ]),
    ];

    const rendered = collectRenderedSubtasks(
      groups,
      { isLoading: false },
      "failed",
      "Subtask",
    );

    const first = JSON.stringify(["first", "task-1"]);
    const second = JSON.stringify(["second", "task-1"]);
    expect(rendered.updates.map((u) => u.id)).toEqual([first, second]);
    expect(rendered.updates[0]).toMatchObject({
      status: "failed",
      error: "timeout",
      usage: { totalTokens: 100 },
    });
    const task = rendered.updates[1]!;
    expect(task).toMatchObject({
      id: second,
      status: "completed",
      result: "done",
    });
    expect(task.error).toBeUndefined();
    expect(task.usage).toBeUndefined();
    expect(rendered.canUseLegacyLive("task-1")).toBe(false);
    expect(rendered.byGroup.get(1)?.get("task-1")?.executionRunId).toBe(
      "run-2",
    );
  });
});

describe("collectRenderedSubtasks description fallback", () => {
  it.each([
    [undefined, "Use the prompt", "Use the prompt"],
    ["   ", "  Trimmed prompt  ", "Trimmed prompt"],
    [undefined, "", "Localized subtask"],
  ])(
    "preserves the current-main description fallback for %s / %s",
    (description, prompt, expected) => {
      const rendered = collectRenderedSubtasks(
        [
          subagentGroup([
            {
              type: "ai",
              content: "",
              tool_calls: [
                {
                  id: "task-1",
                  name: "task",
                  args: { description, prompt, subagent_type: "researcher" },
                },
              ],
            } as Message,
          ]),
        ],
        { isLoading: true },
        "failed",
        "Localized subtask",
      );
      expect(rendered.byGroup.get(0)?.get("task-1")?.task?.description).toBe(
        expected,
      );
    },
  );
});

describe("resolveRenderedSubtask", () => {
  it("keeps live arguments when a partial snapshot omits them", () => {
    const live = baseTask();
    const fallback = { id: "task-1", status: "in_progress" } as Subtask;
    expect(resolveRenderedSubtask(live, fallback)).toEqual(live);
  });

  it.each(["completed", "failed"] as const)(
    "preserves %s lifecycle and runtime data while refreshing message arguments",
    (status) => {
      const live = baseTask({
        status,
        result: "done",
        error: "failed",
        stopReason: "token_capped",
        modelName: "test-model",
        usage: { inputTokens: 8, outputTokens: 2, totalTokens: 10 },
        steps: [{ kind: "tool", message_index: 1, text: "done" }],
        latestMessage: { id: "live", type: "ai", content: "working" },
      });
      const resolved = resolveRenderedSubtask(
        live,
        baseTask({
          description: "Current title",
          prompt: "Current prompt",
          subagent_type: "general-purpose",
        }),
      );
      expect(resolved).toEqual({
        ...live,
        description: "Current title",
        prompt: "Current prompt",
        subagent_type: "general-purpose",
      });
    },
  );

  it("uses an in-progress fallback before the live task is available", () => {
    const fallbackTask = baseTask({
      status: "in_progress",
      description: "fallback",
    });

    expect(resolveRenderedSubtask(undefined, fallbackTask)).toBe(fallbackTask);
  });

  it("prefers a terminal fallback snapshot over a stale live task", () => {
    const resolved = resolveRenderedSubtask(
      baseTask({
        status: "in_progress",
        modelName: "claude-3-7-sonnet",
        usage: {
          inputTokens: 800,
          outputTokens: 200,
          totalTokens: 1_000,
        },
        latestMessage: { id: "live-1" } as Subtask["latestMessage"],
      }),
      baseTask({
        status: "failed",
        error: "Subtask failed",
      }),
    );

    expect(resolved).toMatchObject({
      status: "failed",
      error: "Subtask failed",
      modelName: "claude-3-7-sonnet",
      usage: {
        inputTokens: 800,
        outputTokens: 200,
        totalTokens: 1_000,
      },
      latestMessage: { id: "live-1" },
    });
  });

  it("uses current message arguments while preserving live runtime state", () => {
    const resolved = resolveRenderedSubtask(
      baseTask({
        status: "in_progress",
        description: "live",
        modelName: "test-model",
        prompt: "old prompt",
      }),
      baseTask({ status: "in_progress", description: "fallback", prompt: "" }),
    );

    expect(resolved).toMatchObject({
      status: "in_progress",
      description: "fallback",
      prompt: "",
      modelName: "test-model",
    });
  });

  it("fills a metadata-only live task from an in-progress fallback", () => {
    const resolved = resolveRenderedSubtask(
      {
        id: "task-1",
        modelName: "claude-3-7-sonnet",
      } as Subtask,
      baseTask({ status: "in_progress", description: "fallback" }),
    );

    expect(resolved).toMatchObject({
      id: "task-1",
      status: "in_progress",
      description: "fallback",
      modelName: "claude-3-7-sonnet",
    });
  });

  it("preserves fields available only on a live task after completion", () => {
    const resolved = resolveRenderedSubtask(
      {
        ...baseTask({ status: "in_progress" }),
        futureLiveMetadata: "preserved",
      } as Subtask & { futureLiveMetadata: string },
      baseTask({ status: "completed", result: "done" }),
    ) as Subtask & { futureLiveMetadata?: string };

    expect(resolved).toMatchObject({
      status: "completed",
      result: "done",
      futureLiveMetadata: "preserved",
    });
  });
});

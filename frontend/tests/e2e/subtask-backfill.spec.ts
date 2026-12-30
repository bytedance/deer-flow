import { createServer, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";

import { expect, test, type Page, type Route } from "@playwright/test";

import {
  mockLangGraphAPI,
  MOCK_RUN_ID,
  MOCK_THREAD_ID,
} from "./utils/mock-api";

const PREVIOUS_RUN_ID = "00000000-0000-0000-0000-000000000077";
const TASK_ID = "call-backfill-subtask";
const TASK_PROMPT = "Research the recovered subtask timeline";
const LIVE_SUFFIX = "Complete live reasoning survives the history response.";
const LIVE_TEXT = `${"Live reasoning. ".repeat(600)}${LIVE_SUFFIX}`;
const EARLIER_TEXT = "Earlier reasoning recovered from persisted history.";
const messages = [
  { type: "human", id: "human-backfill", content: "Continue the research" },
  {
    type: "ai",
    id: "ai-backfill",
    run_id: MOCK_RUN_ID,
    content: "",
    tool_calls: [
      {
        id: TASK_ID,
        name: "task",
        args: { subagent_type: "general-purpose", prompt: TASK_PROMPT },
        type: "tool_call",
      },
    ],
  },
];

async function startSubtaskStream(
  page: Page,
  messages: unknown[],
  history = messages,
) {
  let response: ServerResponse | undefined;
  const send = (event: string, data: unknown) => {
    if (!response) throw new Error("The observer stream has not joined");
    response.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
  };
  const server = createServer((_request, stream) => {
    response = stream;
    stream.writeHead(200, {
      "Access-Control-Allow-Origin": "*",
      "Cache-Control": "no-cache",
      "Content-Type": "text/event-stream",
    });
    send("metadata", { run_id: MOCK_RUN_ID, thread_id: MOCK_THREAD_ID });
    send("values", { messages });
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/stream`;
  const run = {
    run_id: MOCK_RUN_ID,
    thread_id: MOCK_THREAD_ID,
    assistant_id: "lead_agent",
    status: "running",
    metadata: {},
    kwargs: {},
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        title: "Subtask backfill",
        messages: history,
      },
    ],
  });
  await page.route(
    new RegExp(`/api/langgraph/threads/${MOCK_THREAD_ID}/runs(?:\\?|$)`),
    (route) => route.fulfill({ json: [run] }),
  );
  await page.route(
    new RegExp(
      `/api/langgraph/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}(?:\\?|$)`,
    ),
    (route) => route.fulfill({ json: run }),
  );
  await page.route(
    `**/api/langgraph/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}/stream*`,
    (route) => route.continue({ url }),
  );
  return {
    joined: () => response !== undefined,
    send,
    async close() {
      server.closeAllConnections();
      await new Promise<void>((resolve, reject) => {
        server.close((error) => (error ? reject(error) : resolve()));
      });
    },
  };
}

test("late subtask history preserves the full live step at the same index", async ({
  page,
}) => {
  const stream = await startSubtaskStream(page, messages);
  let historyRequest: Route | undefined;
  await page.route(
    `**/api/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}/events*`,
    (route) => {
      historyRequest = route;
    },
  );

  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect.poll(stream.joined).toBe(true);
    await page.getByRole("button", { name: new RegExp(TASK_PROMPT) }).click();
    await expect.poll(() => historyRequest !== undefined).toBe(true);
    const query = new URL(historyRequest!.request().url()).searchParams;
    expect(query.get("task_id")).toBe(TASK_ID);
    expect(query.get("event_types")).toBe("subagent.step");

    stream.send("custom", {
      type: "task_running",
      task_id: TASK_ID,
      message_index: 2,
      message: { type: "ai", id: "subtask-live", content: LIVE_TEXT },
    });
    // The card clamps long reasoning visually. Check its rendered text so
    // truncation by the history payload cannot hide behind the layout clamp.
    const fullStep = page.getByText(LIVE_TEXT, { exact: true });
    await expect(fullStep).toHaveCount(1);

    await historyRequest!.fulfill({
      json: [
        { seq: 1, text: EARLIER_TEXT, truncated: false },
        { seq: 2, text: LIVE_TEXT.slice(0, 8192), truncated: true },
      ].map(({ seq, text, truncated }) => ({
        seq,
        event_type: "subagent.step",
        content: {
          task_id: TASK_ID,
          message_index: seq,
          kind: "ai",
          text,
          truncated,
        },
      })),
    });
    historyRequest = undefined;
    // The newly recovered earlier step proves the response has been applied.
    await expect(page.getByText(EARLIER_TEXT, { exact: true })).toHaveCount(1);
    await expect(fullStep).toHaveCount(1);
    await expect(
      page.getByText(LIVE_TEXT.slice(0, 8192), { exact: true }),
    ).toHaveCount(0);
  } finally {
    await historyRequest?.abort();
    await stream.close();
  }
});

test("refreshes steps after rejoining a run that reuses a task ID", async ({
  page,
}) => {
  const history = [
    {
      ...messages[1],
      id: "previous-call",
      run_id: PREVIOUS_RUN_ID,
      tool_calls: [
        { id: TASK_ID, name: "task", args: { prompt: "Earlier task" } },
      ],
    },
    {
      type: "tool",
      name: "task",
      id: "previous-result",
      run_id: PREVIOUS_RUN_ID,
      tool_call_id: TASK_ID,
      content: "",
      additional_kwargs: { subagent_status: "completed" },
    },
    ...messages,
  ];
  const stream = await startSubtaskStream(page, history);
  const reads: (string | null)[] = [];
  let finished = false;
  await page.route(
    `**/api/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}/events*`,
    (route) => {
      const query = new URL(route.request().url()).searchParams;
      reads.push(query.get("dispatch_message_id"));
      const tools = finished ? ["read_file", "write_file"] : ["read_file"];
      return route.fulfill({
        json: tools.map((tool_name, index) => ({
          seq: index + 1,
          event_type: "subagent.step",
          content: {
            task_id: TASK_ID,
            dispatch_message_id: "ai-backfill",
            message_index: index + 1,
            kind: "tool",
            tool_name,
            text: "ok",
          },
        })),
      });
    },
  );
  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect.poll(stream.joined).toBe(true);
    const card = page.getByRole("button", { name: new RegExp(TASK_PROMPT) });
    // The live stream resumes past the first saved step. Wait for the
    // matching model label so we know the card has processed both frames.
    for (const [id, name, index] of [
      ["previous-call", "other_step", 4],
      ["ai-backfill", "live_step", 3],
    ] as const) {
      stream.send("custom", {
        type: "task_running",
        task_id: TASK_ID,
        dispatch_message_id: id,
        model_name: `model-${id}`,
        message_index: index,
        message: { type: "tool", name, content: "ok" },
      });
    }
    await expect(card).toContainText("model-ai-backfill");
    await card.click();
    await expect(page.getByText("read_file", { exact: true })).toBeVisible();
    expect(reads).toEqual(["ai-backfill"]);
    await expect(page.getByText("live_step", { exact: true })).toBeVisible();
    await expect(page.getByText("other_step", { exact: true })).toHaveCount(0);
    finished = true;
    stream.send("values", {
      messages: [
        ...history,
        {
          type: "tool",
          name: "task",
          id: "final-result",
          run_id: MOCK_RUN_ID,
          tool_call_id: TASK_ID,
          content: "",
          additional_kwargs: {
            subagent_status: "completed",
            subagent_result_brief: "Finished research",
          },
        },
      ],
    });
    await expect(page.getByText("Finished research")).toBeVisible();
    await expect(page.getByText("write_file", { exact: true })).toBeVisible();
    await card.click();
    await card.click();
    await expect(page.getByText("write_file", { exact: true })).toBeVisible();
    expect(reads).toEqual(["ai-backfill", "ai-backfill"]);
  } finally {
    await stream.close();
  }
});

const steer = {
  type: "human",
  id: "steer",
  content: "Change the report format",
  additional_kwargs: { run_input_id: "input", run_id: MOCK_RUN_ID },
};
const nextCall = {
  type: "ai",
  id: "next",
  content: "",
  tool_calls: [{ name: "read_file", id: "read", args: { path: "report.md" } }],
};

function parallelTasks(ids: string[]) {
  const dispatch = {
    type: "ai",
    id: "dispatch",
    content: "",
    tool_calls: ids.map((id) => ({
      name: "task",
      id,
      args: { description: id, prompt: id },
    })),
  };
  const pending = ids.map((id) => ({
    type: "tool",
    name: "task",
    id: "result-" + id,
    tool_call_id: id,
    content: "Waiting for " + id,
    additional_kwargs: { run_id: MOCK_RUN_ID, subagent_pending: true },
  }));
  return { dispatch, pending };
}

function historyPage(rows: unknown[], start: number) {
  return {
    data: rows.map((content, index) => ({
      content,
      seq: start + index,
      run_id: MOCK_RUN_ID,
      metadata: { caller: "lead_agent" },
      created_at: "2026-01-01T00:00:00Z",
    })),
    has_more: start > 1,
    next_before_seq: start > 1 ? start : null,
  };
}

for (const [prefix, hasPending] of [
  [0, true],
  [1, true],
  [2, true],
  [0, false],
  [1, false],
] as const) {
  test(`keeps a task running across Steer (REST rows ${prefix}, pending ${hasPending})`, async ({
    page,
  }) => {
    const { dispatch, pending } = parallelTasks(["Spring essay"]);
    // With one REST row the original prompt still identifies the active run,
    // even if the next input lost its Steer marker.
    const input = prefix === 1 ? { ...steer, additional_kwargs: {} } : steer;
    const snapshot = [
      messages[0],
      dispatch,
      ...(hasPending ? pending : []),
      input,
      nextCall,
    ];
    const stream = await startSubtaskStream(page, snapshot, []);
    await page.route("**/messages/page*", (route) =>
      route.fulfill({ json: historyPage(snapshot.slice(0, prefix), 1) }),
    );
    try {
      await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
      await expect.poll(stream.joined).toBe(true);
      await expect(page.getByText("report.md", { exact: true })).toBeVisible();
      await expect(
        page.getByRole("button", { name: /Spring essay/ }),
      ).toContainText("Running subtask");
      await expect(page.locator("body")).toContainText(
        /Spring essay.*Running subtask.*Change the report format/s,
      );
      await expect(page.getByText("Waiting for Spring essay")).toHaveCount(0);
    } finally {
      await stream.close();
    }
  });
}

test("keeps an approved task running when the dispatch belongs to the paused run", async ({
  page,
}) => {
  const { dispatch, pending } = parallelTasks(["Approved task"]);
  const history = historyPage([messages[0], dispatch, ...pending, steer], 1);
  // Approval pauses the dispatching run. Its successor owns the pending result.
  for (const row of history.data.slice(0, 2)) {
    row.run_id = PREVIOUS_RUN_ID;
  }
  const stream = await startSubtaskStream(
    page,
    [dispatch, ...pending, steer, nextCall],
    [],
  );
  await page.route("**/messages/page*", (route) =>
    route.fulfill({ json: history }),
  );
  const step = {
    task_id: "Approved task",
    dispatch_message_id: dispatch.id,
    message_index: 1,
    kind: "tool",
    tool_name: "lookup_report",
    text: "ok",
  };
  const reads: string[] = [];
  await page.route(
    `**/api/threads/${MOCK_THREAD_ID}/runs/*/events*`,
    (route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.get("event_types") !== "subagent.step")
        return route.fallback();
      expect(url.searchParams.get("dispatch_message_id")).toBe(dispatch.id);
      reads.push(url.pathname);
      const events = [{ seq: 1, event_type: "subagent.step", content: step }];
      return route.fulfill({
        json: url.searchParams.get("task_id") === step.task_id ? events : [],
      });
    },
  );
  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    // The prompt is REST-only and report.md is stream-only.
    await expect(page.getByRole("log")).toContainText(
      /Continue the research.*Approved task.*Running subtask.*Change the report format.*report\.md/s,
    );
    await page.getByRole("button", { name: /Approved task/ }).click();
    await expect(
      page.getByText("lookup_report", { exact: true }),
    ).toBeVisible();
    expect(reads).toEqual([
      `/api/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}/events`,
    ]);
  } finally {
    await stream.close();
  }
});

test("keeps sibling tool output with its task while loading history across Steer", async ({
  page,
}) => {
  await checkMixedDispatch(page, false);
});

test("keeps sibling tool output and a delayed result above Steer", async ({
  page,
}) => {
  await checkMixedDispatch(page, true);
});

async function checkMixedDispatch(page: Page, delayed: boolean) {
  const { dispatch, pending } = parallelTasks(["Write draft"]);
  const read = {
    type: "tool",
    name: "read_file",
    id: "file",
    tool_call_id: "read",
    content: "Raw sibling output",
  };
  const mixed = {
    ...dispatch,
    tool_calls: [...dispatch.tool_calls, ...nextCall.tool_calls],
  };
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        title: "Mixed tools",
        messages: [messages[0], mixed, ...pending, read, steer],
      },
    ],
  });
  const earlier = { type: "ai", id: "prior", content: "Earlier answer" };
  const completed = {
    ...pending[0],
    content: "Draft ready",
    additional_kwargs: { subagent_status: "completed" },
  };
  let previous: Route | undefined;
  await page.route("**/messages/page*", (route) => {
    if (route.request().url().includes("before_seq=")) {
      previous = route;
      return;
    }
    return route.fulfill({
      json: delayed
        ? historyPage([earlier, messages[0], read, steer, completed], 15)
        : historyPage([earlier], 2),
    });
  });
  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect.poll(() => !!previous).toBe(true);
    const chat = page.getByRole("log");
    await expect(chat).toContainText(
      delayed
        ? /Earlier answer.*Continue the research.*Write draft.*Subtask completed.*Change the report format/s
        : /Earlier answer.*Write draft.*Change the report format/s,
    );
    await expect(chat).not.toContainText(read.content);
  } finally {
    await previous?.fulfill({
      json: historyPage(
        [{ type: "human", id: "first", content: "Earlier question" }],
        1,
      ),
    });
  }
}

for (const layout of [
  "consecutive",
  "interleaved",
  "partial checkpoint",
  "sequenced partial checkpoint",
  "no slots",
  "steps first",
  "second first",
  "reused ID",
  "paged Steer",
]) {
  test(`keeps results across Steer between history pages (${layout})`, async ({
    page,
  }) => {
    const ids = ["Spring essay", "Summer essay", "Autumn essay"];
    const { dispatch, pending } = parallelTasks(ids);
    const older = [messages[0], dispatch, ...pending, steer];
    const sequenced = layout === "sequenced partial checkpoint";
    const partialCheckpoint = sequenced || layout === "partial checkpoint";
    const slots =
      layout === "no slots"
        ? []
        : partialCheckpoint
          ? pending.slice(0, 1)
          : pending;
    const checkpointDispatch = sequenced
      ? { ...dispatch, additional_kwargs: { deerflow_seq: 2 } }
      : dispatch;
    const results = pending.map((slot) => ({
      ...slot,
      content: "Finished " + slot.tool_call_id,
      additional_kwargs: {
        subagent_status: "completed",
        subagent_token_usage: {
          input_tokens: 90,
          output_tokens: 10,
          total_tokens: 100,
        },
      },
    }));
    const steps = [
      nextCall,
      ...Array.from({ length: 46 }, (_, i) => ({
        ...nextCall,
        id: "pad-" + i,
        tool_calls: [
          { name: "read_file", id: "read-" + i, args: { path: "file-" + i } },
        ],
      })),
    ];
    let latest: unknown[] = [results[0], ...steps, ...results.slice(1)];
    if (layout === "consecutive") latest = [...results, ...steps];
    if (layout === "steps first") latest = [...steps, ...results];
    if (layout === "second first")
      latest = [results[1], ...steps, results[0], results[2]];
    if (layout === "paged Steer") {
      older.pop();
      latest = [steer, nextCall, ...steps.slice(2), ...results];
    }
    if (layout === "reused ID") {
      // The other dispatch is still on the older page. Its result is
      // adjacent to Spring's but must not overwrite Summer's own result.
      const other = parallelTasks(["Other task"]).dispatch;
      other.tool_calls[0]!.id = ids[1]!;
      older.push({ ...other, id: "other" });
      const failure = {
        ...pending[1],
        id: "other-result",
        additional_kwargs: {
          subagent_status: "failed",
          subagent_error: "Other error",
        },
      };
      latest = [
        results[0],
        failure,
        nextCall,
        ...steps.slice(2),
        ...results.slice(1),
      ];
    }
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    mockLangGraphAPI(page, {
      threads: [
        {
          thread_id: MOCK_THREAD_ID,
          title: "Parallel tasks",
          // The original prompt appears only once the older page is rendered.
          messages: [checkpointDispatch, ...slots, steer, nextCall],
        },
      ],
    });
    let checkpoint: Route | undefined;
    let previous: Route | undefined;
    await page.route("**/history", (route) => {
      checkpoint = route;
    });
    await page.route("**/messages/page*", async (route) => {
      if (route.request().url().includes("before_seq=")) previous = route;
      else await route.fulfill({ json: historyPage(latest, older.length + 1) });
    });
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect(page.getByText("file-45", { exact: true })).toBeVisible();
    await expect.poll(() => !!checkpoint).toBe(true);
    await checkpoint!.fallback();
    const completedBeforeSteer =
      /Spring essay.*Subtask completed.*Summer essay.*Subtask completed.*Autumn essay.*Subtask completed.*Change the report format/s;
    await expect.poll(() => !!previous).toBe(true);
    const body = page.locator("body");
    if (partialCheckpoint || layout === "no slots") {
      await expect(body).toContainText(
        partialCheckpoint
          ? /Spring essay.*Subtask completed.*Summer essay.*Loading\.\.\..*Autumn essay.*Loading\.\.\..*Change the report format/s
          : /Spring essay.*Loading\.\.\..*Summer essay.*Loading\.\.\..*Autumn essay.*Loading\.\.\..*Change the report format/s,
      );
      await expect(page.getByText("Subtask failed")).toHaveCount(0);
      await expect(page.getByRole("button", { name: /essay/ })).toHaveCount(
        slots.length,
      );
    } else {
      await expect(body).toContainText(completedBeforeSteer);
    }
    await previous!.fulfill({ json: historyPage(older, 1) });
    await expect(
      page.getByText("Continue the research", { exact: true }),
    ).toBeVisible();
    await expect(body).toContainText(completedBeforeSteer);
    if (layout === "reused ID") {
      await expect(
        page.getByRole("button", { name: /Other task/ }),
      ).toContainText("Subtask failed");
    }
    expect(errors).toEqual([]);
  });
}

import { afterEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { BotHandoff } from "@/components/workspace/bots/bot-handoff";
import { BotWorkspace } from "@/components/workspace/bots/bot-workspace";
import { getAPIClient } from "@/core/api/api-client";
import { enUS } from "@/core/i18n/locales/en-US";

const navigation = rs.hoisted(() => ({
  desk: null as string | null,
  params: new URLSearchParams(),
  replace: rs.fn(),
}));
rs.mock("next/navigation", () => ({
  useRouter: () => navigation,
  useSearchParams: () => navigation.params,
}));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));
rs.mock("@/core/bots/use-bot-desk-url", () => ({
  useBotDeskUrl: () => navigation.desk,
}));

const url = "http://127.0.0.1:8787";
const bot = {
  bot: "bot-1",
  route: "desk-1",
  display_name: "Reader",
  instructions: "Summarize",
  phase: "stopped",
  config_version: "opened",
};
const original = globalThis.fetch;
const catalog = {
  model: "local-model",
  tools: ["memory_search", "external_write", "bash"],
};
const policy = {
  avatar: "fox",
  model: "host",
  skills: ["plan"],
  tools: ["memory_search"],
};

afterEach(() => {
  cleanup();
  globalThis.fetch = original;
  navigation.replace.mockReset();
  navigation.desk = null;
});

function workspace(query: string, desk = url) {
  return navigableWorkspace(query, desk).client;
}

function navigableWorkspace(query: string, desk = url) {
  const client = new QueryClient();
  const page = () => (
    <QueryClientProvider client={client}>
      <BotWorkspace url={desk} />
    </QueryClientProvider>
  );
  navigation.params = new URLSearchParams(query);
  const view = render(page());
  return {
    client,
    navigate: (next: string) => {
      navigation.params = new URLSearchParams(next);
      view.rerender(page());
    },
  };
}

const ownerDesk = window.location.origin + "/bot-desk/alice";

test("the owner desk gets the session and CSRF token, and shows a held Bot", async () => {
  document.cookie = "csrf_token=synthetic";
  const requests: [string, RequestInit | undefined][] = [];
  globalThis.fetch = async (input, init) => {
    requests.push([String(input), init]);
    return Response.json(
      input === ownerDesk + "/bots" ? [{ ...bot, held: true }] : [],
    );
  };
  workspace("bot=bot-1", ownerDesk);
  await screen.findByText(enUS.bots.held);
  expect(screen.getByText(enUS.bots.ownerDesk)).toBeTruthy();
  await waitFor(() => expect(requests.length).toBeGreaterThan(1));
  for (const [target, init] of requests) {
    expect(target.startsWith(ownerDesk + "/")).toBe(true);
    expect(init?.credentials).toBe("same-origin");
    expect(new Headers(init?.headers).get("X-CSRF-Token")).toBe("synthetic");
  }
  const client = getAPIClient({
    kind: "bot",
    apiUrl: ownerDesk,
    bot: "bot-1",
    route: "desk-1",
    seq: 1,
    runId: "run-1",
  });
  requests.length = 0;
  await expect(
    client.runs.joinStream("bot-other", "run-1").next(),
  ).rejects.toThrow();
  expect(requests).toHaveLength(0);
  globalThis.fetch = async (input) => {
    requests.push([String(input), undefined]);
    return new Response("event: end\ndata: null\n\n", {
      headers: { "Content-Type": "text/event-stream" },
    });
  };
  await client.runs.joinStream("bot-bot-1", "run-1").next();
  expect(requests[0]?.[0]).toBe(ownerDesk + "/stream");
});

test.each([401, 403])(
  "HTTP %i from the owner desk hides Bots that were already shown",
  async (status) => {
    let answer = 200;
    globalThis.fetch = async (input) => {
      if (answer !== 200) return new Response(null, { status: answer });
      return Response.json(
        input === ownerDesk + "/bots"
          ? [bot]
          : [{ seq: 1, text: "private question", reply: "private reply" }],
      );
    };
    const client = workspace("bot=bot-1", ownerDesk);
    await screen.findByText("private reply");
    for (const refusal of [status, 503]) {
      answer = refusal;
      await act(() => client.invalidateQueries({ queryKey: ["bots"] }));
      await screen.findByText(enUS.bots.denied);
      expect(screen.queryByText("private question")).toBeNull();
      expect(screen.queryByText(bot.display_name)).toBeNull();
      expect(screen.queryByText(bot.instructions)).toBeNull();
    }
    answer = 200;
    fireEvent.click(screen.getByText(enUS.bots.retry));
    await screen.findByText("private reply");
    expect(screen.queryByText(enUS.bots.denied)).toBeNull();
  },
);

const deniedRequests = [
  ["/history", 401],
  ["/history", 403],
  ["/options", 401],
  ["/options", 403],
  ["/stream", 401],
  ["/stream", 403],
  ["/send", 401],
  ["/send", 403],
  ["/update", 403],
  ["/delete", 403],
] as const;

test.each(deniedRequests)(
  "%s answering %i hides the Bot until a newer catalog succeeds",
  async (path, status) => {
    let refused = false;
    let catalogAnswer = () => Promise.resolve(Response.json([bot]));
    const streams: string[] = [];
    let refuseStream!: () => void;
    globalThis.fetch = async (input) => {
      const target = String(input).slice(ownerDesk.length);
      if (target === "/bots") return catalogAnswer();
      if (target === "/stream") {
        streams.push(target);
        return new Promise<Response>((resolve) => {
          refuseStream = () => resolve(new Response(null, { status }));
        });
      }
      if (refused && target === path) return new Response(null, { status });
      if (target === "/options") return Response.json(catalog);
      return Response.json([
        {
          seq: 1,
          text: "private question",
          reply: path === "/stream" ? null : "private reply",
          run_id: "run-1",
        },
      ]);
    };
    const editing = ["/options", "/update", "/delete"].includes(path);
    const client = workspace(
      editing ? "bot=bot-1&edit=1" : "bot=bot-1",
      ownerDesk,
    );
    if (editing) await screen.findByDisplayValue(bot.display_name);
    else await screen.findByText("private question");
    let answerStale!: (response: Response) => void;
    catalogAnswer = () =>
      new Promise((resolve) => {
        answerStale = resolve;
      });
    void client.invalidateQueries({ queryKey: ["bots", ownerDesk] });
    await waitFor(() => expect(answerStale).toBeTruthy());
    const olderCatalog = answerStale;
    refused = true;
    if (path === "/history")
      void client.invalidateQueries({ queryKey: ["bot-history", ownerDesk] });
    if (path === "/options")
      void client.invalidateQueries({ queryKey: ["bot-options", ownerDesk] });
    if (path === "/stream") {
      await waitFor(() => expect(streams).toHaveLength(1));
      refuseStream();
    }
    if (path === "/send") {
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: "hello" },
      });
      fireEvent.click(screen.getByRole("button", { name: enUS.bots.send }));
    }
    if (path === "/update") fireEvent.click(screen.getByText(enUS.bots.save));
    if (path === "/delete") {
      fireEvent.click(screen.getByText(enUS.bots.remove));
      fireEvent.click(screen.getByText(enUS.bots.confirm));
    }
    const expectHidden = () => {
      expect(screen.getByText(enUS.bots.denied)).toBeTruthy();
      expect(screen.queryByText(/private/)).toBeNull();
      expect(screen.queryByText(bot.display_name)).toBeNull();
      expect(screen.queryByDisplayValue(bot.display_name)).toBeNull();
      expect(screen.queryByDisplayValue(bot.instructions)).toBeNull();
    };
    await screen.findByText(enUS.bots.denied);
    expectHidden();
    olderCatalog(Response.json([bot]));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
    expectHidden();
    catalogAnswer = async () => new Response(null, { status: 503 });
    await act(() =>
      client.invalidateQueries({ queryKey: ["bots", ownerDesk] }),
    );
    expectHidden();
    if (path === "/stream") {
      await act(() => new Promise<void>((resolve) => setTimeout(resolve, 700)));
      expect(streams).toHaveLength(1);
    }
    refused = false;
    catalogAnswer = async () => Response.json([bot]);
    fireEvent.click(screen.getByText(enUS.bots.retry));
    if (editing) await screen.findByDisplayValue(bot.display_name);
    else await screen.findByText("private question");
    expect(screen.queryByText(enUS.bots.denied)).toBeNull();
  },
);

test("the local desk treats HTTP 403 as an outage and keeps the conversation", async () => {
  let refused = false;
  globalThis.fetch = async (input) => {
    if (refused) return new Response(null, { status: 403 });
    return Response.json(
      input === url + "/bots"
        ? [bot]
        : [{ seq: 1, text: "local question", reply: "local reply" }],
    );
  };
  const client = workspace("bot=bot-1");
  await screen.findByText("local reply");
  refused = true;
  await act(() => client.invalidateQueries());
  await screen.findByText(enUS.bots.offline);
  expect(screen.getByText("local reply")).toBeTruthy();
  expect(screen.queryByText(enUS.bots.denied)).toBeNull();
});

test.each([
  ["/bots", 401],
  ["/bots", 403],
  ["/handoff", 401],
  ["/handoff", 403],
])(
  "handoff drops Bot names and the excerpt when %s answers %i",
  async (path, status) => {
    let refused = false;
    globalThis.fetch = async (input) =>
      refused && input === ownerDesk + path
        ? new Response(null, { status })
        : Response.json([bot]);
    await previewHandoff(ownerDesk);
    refused = true;
    fireEvent.click(screen.getByText(enUS.bots.handoffSend));
    await screen.findByText(enUS.bots.denied);
    expect(screen.queryByText(new RegExp(bot.display_name))).toBeNull();
    expect(screen.queryByText("<b>Approved</b>")).toBeNull();
    expect(screen.queryByText(enUS.bots.retry)).toBeNull();
    expect(screen.queryByText(enUS.bots.handoffSend)).toBeNull();
  },
);

test.each([401, 403])(
  "creation answering %i hides earlier Bots and the draft through an outage",
  async (status) => {
    let catalogAnswer = () => Promise.resolve(Response.json([bot]));
    globalThis.fetch = async (input) => {
      if (input === ownerDesk + "/options") return Response.json(catalog);
      if (input === ownerDesk + "/create")
        return new Response(null, { status });
      return catalogAnswer();
    };
    const { client, navigate } = navigableWorkspace("", ownerDesk);
    await screen.findByText(bot.display_name);
    navigate("create=1");
    fireEvent.change(await screen.findByLabelText(enUS.bots.name), {
      target: { value: "private name" },
    });
    fireEvent.change(screen.getByLabelText(enUS.bots.instructions), {
      target: { value: "private instructions" },
    });
    let answerStale!: (response: Response) => void;
    catalogAnswer = () =>
      new Promise((resolve) => {
        answerStale = resolve;
      });
    void client.invalidateQueries({ queryKey: ["bots", ownerDesk] });
    await waitFor(() => expect(answerStale).toBeTruthy());
    const olderCatalog = answerStale;
    const expectHidden = () => {
      expect(screen.getByText(enUS.bots.denied)).toBeTruthy();
      expect(screen.getByText(enUS.bots.notEnrolled)).toBeTruthy();
      expect(screen.queryByText(bot.display_name)).toBeNull();
      expect(screen.queryByDisplayValue(/private/)).toBeNull();
    };
    fireEvent.click(screen.getByRole("button", { name: enUS.bots.create }));
    await screen.findByText(enUS.bots.denied);
    expectHidden();
    olderCatalog(Response.json([bot]));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
    expectHidden();
    let outages = 0;
    catalogAnswer = async () => {
      outages += 1;
      return new Response(null, { status: 503 });
    };
    navigate("");
    expectHidden();
    await act(() =>
      client.invalidateQueries({ queryKey: ["bots", ownerDesk] }),
    );
    expect(outages).toBe(1);
    expectHidden();
    navigate("create=1");
    expectHidden();
    navigate("");
    catalogAnswer = async () => Response.json([bot]);
    fireEvent.click(screen.getByText(enUS.bots.retry));
    await screen.findByText(bot.display_name);
    expect(screen.queryByText(enUS.bots.denied)).toBeNull();
    navigate("create=1");
    const name = await screen.findByLabelText<HTMLInputElement>(enUS.bots.name);
    expect(name.value).toBe("");
  },
);

test("the local desk keeps the creation draft and Bots when creation answers 403", async () => {
  globalThis.fetch = async (input) => {
    if (input === url + "/options") return Response.json(catalog);
    if (input === url + "/create") return new Response(null, { status: 403 });
    return Response.json([bot]);
  };
  const { navigate } = navigableWorkspace("create=1");
  fireEvent.change(await screen.findByLabelText(enUS.bots.name), {
    target: { value: "Local draft" },
  });
  fireEvent.click(screen.getByRole("button", { name: enUS.bots.create }));
  await screen.findByText(enUS.bots.failed);
  expect(screen.getByDisplayValue("Local draft")).toBeTruthy();
  expect(screen.queryByText(enUS.bots.denied)).toBeNull();
  navigate("");
  expect(screen.getByText(bot.display_name)).toBeTruthy();
});

test("creation keeps the enrollment guidance while the catalog still answers", async () => {
  globalThis.fetch = async (input) => {
    if (input === ownerDesk + "/options") return Response.json(catalog);
    if (input === ownerDesk + "/create")
      return new Response(null, { status: 403 });
    return Response.json([]);
  };
  workspace("create=1", ownerDesk);
  fireEvent.change(await screen.findByLabelText(enUS.bots.name), {
    target: { value: "Reader" },
  });
  fireEvent.click(screen.getByRole("button", { name: enUS.bots.create }));
  await screen.findByText(enUS.bots.notEnrolled);
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
  expect(screen.getByText(enUS.bots.notEnrolled)).toBeTruthy();
  expect(screen.queryByLabelText(enUS.bots.name)).toBeNull();
  expect(navigation.replace).not.toHaveBeenCalled();
});

async function previewHandoff(desk = url) {
  navigation.desk = desk;
  const view = render(<BotHandoff key="one" />);
  fireEvent.click(screen.getByRole("button", { name: enUS.bots.handoff }));
  const excerpt = await screen.findByLabelText<HTMLTextAreaElement>(
    enUS.bots.handoffExcerpt,
  );
  expect(excerpt.value).toBe("");
  fireEvent.change(excerpt, { target: { value: "  <b>Approved</b>  " } });
  const preview = screen.getByRole<HTMLButtonElement>("button", {
    name: enUS.bots.handoffReview,
  });
  expect(preview.disabled).toBe(true);
  fireEvent.change(screen.getByRole("combobox"), {
    target: { value: bot.route },
  });
  fireEvent.click(preview);
  expect(screen.getByText("<b>Approved</b>")).toBeTruthy();
  return view;
}

test("handoff is gated, filters unavailable Bots, and never sends a cancelled draft", async () => {
  const calls: string[] = [];
  globalThis.fetch = async (input) => {
    calls.push(String(input));
    return Response.json([
      bot,
      { ...bot, route: "gone", deleting: true },
      { ...bot, route: "blocked", phase: "blocked" },
    ]);
  };
  const hidden = render(<BotHandoff />);
  expect(screen.queryByRole("button")).toBeNull();
  hidden.unmount();
  await previewHandoff();
  fireEvent.click(screen.getByText(enUS.bots.handoffBack));
  expect(screen.getAllByRole("option")).toHaveLength(2);
  fireEvent.click(screen.getByText(enUS.bots.cancel));
  expect(calls).toEqual([url + "/bots"]);
});

test("handoff freezes the confirmed plain text and retries a lost receipt only on demand", async () => {
  const requests: RequestInit[] = [];
  globalThis.fetch = async (input, init) => {
    if (input === url + "/bots") return Response.json([bot]);
    expect(input).toBe(url + "/handoff");
    requests.push(init ?? {});
    if (requests.length === 1) throw new Error("lost receipt");
    return Response.json({ bot: bot.bot, seq: 1 });
  };
  await previewHandoff();
  expect(requests).toHaveLength(0);
  fireEvent.click(screen.getByText(enUS.bots.handoffSend));
  await screen.findByText(enUS.bots.handoffUnknown);
  expect(requests).toHaveLength(1);
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(requests[0]?.credentials).toBe("omit");
  const body = requests[0]?.body;
  expect(typeof body === "string" && JSON.parse(body)).toEqual({
    id: expect.any(String),
    bot: bot.bot,
    display_name: bot.display_name,
    route: bot.route,
    text: "<b>Approved</b>",
  });
  fireEvent.click(screen.getByText(enUS.bots.retry));
  await screen.findByText(enUS.bots.handoffDone);
  expect(requests).toHaveLength(2);
  expect(requests[1]?.body).toBe(requests[0]?.body);
  expect(navigation.replace).not.toHaveBeenCalled();
});

test.each([400, 409])(
  "handoff treats HTTP %i as a rejection, not a lost receipt",
  async (status) => {
    globalThis.fetch = async (input) =>
      input === url + "/bots"
        ? Response.json([bot])
        : new Response(null, { status });
    await previewHandoff();
    fireEvent.click(screen.getByText(enUS.bots.handoffSend));
    await screen.findByText(enUS.bots.handoffRejected);
    expect(screen.queryByText(enUS.bots.retry)).toBeNull();
  },
);

test("handoff rejects a stale registration without sending to its replacement", async () => {
  let calls = 0;
  globalThis.fetch = async () =>
    Response.json([++calls === 1 ? bot : { ...bot, route: "replacement" }]);
  await previewHandoff();
  fireEvent.click(screen.getByText(enUS.bots.handoffSend));
  await screen.findByText(enUS.bots.handoffChanged);
  expect(calls).toBe(2);
});

test("switching Classic threads aborts a pending handoff and clears the excerpt", async () => {
  let active: AbortSignal | null | undefined;
  globalThis.fetch = async (input, init) => {
    if (input === url + "/bots") return Response.json([bot]);
    active = init?.signal;
    return new Promise<Response>((_, reject) =>
      active?.addEventListener("abort", () => reject(new Error("closed"))),
    );
  };
  const view = await previewHandoff();
  fireEvent.click(screen.getByText(enUS.bots.handoffSend));
  await waitFor(() => expect(active?.aborted).toBe(false));
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: enUS.bots.handoffPending,
    }).disabled,
  ).toBe(true);
  view.rerender(<BotHandoff key="two" />);
  expect(active?.aborted).toBe(true);
  expect(screen.queryByText("<b>Approved</b>")).toBeNull();
});

test("creation trims the profile, sends no session and opens the registered Bot", async () => {
  const requests: RequestInit[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") return Response.json(catalog);
    if (input === url + "/create") {
      requests.push(options ?? {});
      return Response.json(bot);
    }
    return Response.json([]);
  };
  workspace("create=1");
  const submit = await screen.findByRole("button", { name: enUS.bots.create });
  expect(submit.hasAttribute("disabled")).toBe(true);
  fireEvent.change(screen.getByLabelText(enUS.bots.name), {
    target: { value: " Reader " },
  });
  fireEvent.change(screen.getByLabelText(enUS.bots.instructions), {
    target: { value: "Summarize" },
  });
  fireEvent.click(submit);
  await waitFor(() =>
    expect(navigation.replace).toHaveBeenCalledWith(
      "/workspace/bots?bot=bot-1",
    ),
  );
  expect(requests).toHaveLength(1);
  expect(requests[0]?.credentials).toBe("omit");
  expect(requests[0]?.body).toBe(
    JSON.stringify({
      display_name: "Reader",
      instructions: "Summarize",
      policy: {
        avatar: "bot",
        model: "default",
        skills: [],
        tools: ["memory_search"],
      },
    }),
  );
});

test("editing uses the registration route and preserves unmodified settings", async () => {
  const changes: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") return Response.json(catalog);
    if (input === url + "/update") {
      changes.push(String(options?.body));
      return Response.json(bot);
    }
    return Response.json([{ ...bot, policy }]);
  };
  workspace("bot=bot-1&edit=1");
  const field = await screen.findByLabelText<HTMLInputElement>(enUS.bots.name);
  expect(field.value).toBe("Reader");
  expect(screen.getByRole<HTMLSelectElement>("combobox").value).toBe("host");
  fireEvent.click(screen.getByRole("button", { name: "🐱" }));
  fireEvent.click(screen.getByLabelText(enUS.bots.memory_search));
  fireEvent.change(field, { target: { value: "Writer" } });
  fireEvent.click(screen.getByRole("button", { name: enUS.bots.save }));
  await waitFor(() => expect(changes).toHaveLength(1));
  expect(JSON.parse(changes[0]!)).toEqual({
    bot: bot.bot,
    route: bot.route,
    config_version: "opened",
    display_name: "Writer",
    instructions: bot.instructions,
    policy: { ...policy, avatar: "cat", tools: [] },
  });
});

const revoked = {
  ...bot,
  policy: { ...policy, tools: [] },
  config_version: "revoked",
};

function editableDesk(desk: string) {
  const state = {
    row: { ...bot, policy } as Record<string, unknown>,
    updates: [] as Record<string, unknown>[],
    answer: undefined as number | undefined,
    online: true,
  };
  globalThis.fetch = async (input, options) => {
    if (input === desk + "/options") return Response.json(catalog);
    if (input === desk + "/update") {
      const body = JSON.parse(String(options?.body)) as Record<string, unknown>;
      state.updates.push(body);
      const matches = body.config_version === state.row.config_version;
      const status = state.answer ?? (matches ? 200 : 412);
      return status === 200
        ? Response.json(bot)
        : new Response(null, { status });
    }
    return state.online
      ? Response.json([state.row])
      : new Response(null, { status: 503 });
  };
  return state;
}

const saveButton = () =>
  screen.getByRole<HTMLButtonElement>("button", { name: enUS.bots.save });
const grant = () =>
  screen.getByLabelText<HTMLInputElement>(enUS.bots.memory_search);
const nameField = () => screen.getByLabelText<HTMLInputElement>(enUS.bots.name);

test.each([url, ownerDesk])(
  "polling keeps the draft and its version until an explicit reload: %s",
  async (desk) => {
    const state = editableDesk(desk);
    const client = workspace("bot=bot-1&edit=1", desk);
    fireEvent.change(await screen.findByLabelText(enUS.bots.name), {
      target: { value: "Draft" },
    });
    expect(screen.queryByText(enUS.bots.profileChanged)).toBeNull();
    state.row = revoked;
    await act(() => client.invalidateQueries({ queryKey: ["bots", desk] }));
    await screen.findByText(enUS.bots.profileChanged);
    expect(nameField().value).toBe("Draft");
    expect(grant().checked).toBe(true);
    expect(saveButton().disabled).toBe(true);
    fireEvent.submit(saveButton().closest("form")!);
    expect(state.updates).toHaveLength(0);

    state.online = false;
    fireEvent.click(screen.getByText(enUS.bots.reloadProfile));
    await screen.findByText(enUS.bots.offline);
    expect(nameField().value).toBe("Draft");
    expect(saveButton().disabled).toBe(true);

    state.online = true;
    fireEvent.click(screen.getByText(enUS.bots.reloadProfile));
    await waitFor(() => expect(nameField().value).toBe(bot.display_name));
    expect(grant().checked).toBe(false);
    await waitFor(() => expect(saveButton().disabled).toBe(false));
    expect(screen.queryByText(enUS.bots.profileChanged)).toBeNull();
    fireEvent.click(saveButton());
    await waitFor(() => expect(navigation.replace).toHaveBeenCalled());
    expect(state.updates).toMatchObject([
      { config_version: "revoked", policy: { tools: [] } },
    ]);
  },
);

test("a save that the desk calls stale sends the opened version once and offers a reload", async () => {
  const state = editableDesk(url);
  workspace("bot=bot-1&edit=1");
  await screen.findByLabelText(enUS.bots.name);
  state.row = revoked;
  fireEvent.click(saveButton());
  await screen.findByText(enUS.bots.profileChanged);
  expect(screen.queryByText(enUS.bots.saveFailed)).toBeNull();
  await waitFor(() => expect(saveButton().disabled).toBe(true));
  expect(grant().checked).toBe(true);
  expect(state.updates).toMatchObject([
    { config_version: "opened", policy: { tools: ["memory_search"] } },
  ]);
  expect(navigation.replace).not.toHaveBeenCalled();
  await waitFor(() =>
    expect(
      screen.getByText<HTMLButtonElement>(enUS.bots.reloadProfile).disabled,
    ).toBe(false),
  );
  fireEvent.click(screen.getByText(enUS.bots.reloadProfile));
  await waitFor(() => expect(grant().checked).toBe(false));
  expect(state.updates).toHaveLength(1);
});

test.each([409, 200])(
  "a save answering %i is not reported as a conflict",
  async (status) => {
    const state = editableDesk(url);
    state.answer = status;
    workspace("bot=bot-1&edit=1");
    await screen.findByLabelText(enUS.bots.name);
    if (status === 200) state.row = revoked;
    fireEvent.click(saveButton());
    if (status === 200)
      await waitFor(() => expect(navigation.replace).toHaveBeenCalled());
    else await screen.findByText(enUS.bots.saveFailed);
    expect(state.updates).toHaveLength(1);
    expect(screen.queryByText(enUS.bots.profileChanged)).toBeNull();
  },
);

test("a desk without versions shows the settings but never saves them", async () => {
  const state = editableDesk(url);
  state.row = { ...bot, policy, config_version: undefined };
  const client = workspace("bot=bot-1&edit=1");
  await screen.findByText(enUS.bots.versionMissing);
  expect(saveButton().disabled).toBe(true);
  fireEvent.submit(saveButton().closest("form")!);
  state.row = revoked;
  await act(() => client.invalidateQueries({ queryKey: ["bots", url] }));
  await screen.findByText(enUS.bots.profileChanged);
  expect(screen.queryByText(enUS.bots.versionMissing)).toBeNull();
  expect(saveButton().disabled).toBe(true);
  expect(state.updates).toHaveLength(0);
});

test("DeerFlow catalogs filter independently and submit only selected IDs", async () => {
  const changes: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options")
      return Response.json({
        ...catalog,
        models: [
          { id: "vendor/mini", label: "Reader" },
          { id: "vendor/full", label: "Writer" },
        ],
        marketplace: [
          { id: "notes", label: "Notes", description: "Capture decisions" },
          { id: "charts", label: "Charts", description: "Draw graphs" },
        ],
        mcp: [
          { id: "mcp_search", label: "Search", server: "Documents" },
          { id: "mcp_list", label: "List", server: "Calendar" },
        ],
      });
    if (input === url + "/update") {
      changes.push(String(options?.body));
      return Response.json(bot);
    }
    return Response.json([{ ...bot, policy }]);
  };
  workspace("bot=bot-1&edit=1");
  const search = await screen.findByLabelText(enUS.bots.searchModels);
  fireEvent.change(search, { target: { value: "FULL" } });
  expect(screen.queryByRole("option", { name: /Reader/ })).toBeNull();
  fireEvent.change(screen.getByRole("combobox"), {
    target: { value: "deerflow:vendor/full" },
  });
  fireEvent.change(screen.getByLabelText(enUS.capabilities.searchSkills), {
    target: { value: "decisions" },
  });
  expect(screen.queryByText("Charts")).toBeNull();
  fireEvent.click(screen.getByLabelText("Notes"));
  fireEvent.change(screen.getByLabelText(enUS.bots.searchMcp), {
    target: { value: "documents" },
  });
  expect(screen.queryByText("Calendar")).toBeNull();
  fireEvent.click(screen.getByLabelText("Search"));
  expect(
    screen
      .getByRole("link", { name: enUS.bots.marketLink })
      .getAttribute("href"),
  ).toBe("/workspace/capabilities?tab=skills");
  expect(
    screen.getByRole("link", { name: enUS.bots.mcpLink }).getAttribute("href"),
  ).toBe("/workspace/capabilities?tab=plugins");
  fireEvent.click(screen.getByText(enUS.bots.save));
  await waitFor(() => expect(changes).toHaveLength(1));
  expect(JSON.parse(changes[0]!).policy).toEqual({
    ...policy,
    model: "deerflow:vendor/full",
    skills: ["plan", "skill:notes"],
    mcp: ["mcp_search"],
  });
});

test("missing capabilities block save until explicitly removed or replaced", async () => {
  const changes: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") return Response.json(catalog);
    if (input === url + "/update") {
      changes.push(String(options?.body));
      return Response.json(bot);
    }
    return Response.json([
      {
        ...bot,
        policy: {
          ...policy,
          model: "deerflow:gone",
          skills: ["plan", "skill:gone"],
          tools: ["memory_search", "read_file"],
          mcp: ["mcp_gone"],
        },
      },
    ]);
  };
  workspace("bot=bot-1&edit=1");
  const save = await screen.findByRole<HTMLButtonElement>("button", {
    name: enUS.bots.save,
  });
  expect(save.disabled).toBe(true);
  expect(screen.getByRole<HTMLSelectElement>("combobox").value).toBe(
    "deerflow:gone",
  );
  fireEvent.click(screen.getByText(enUS.bots.discardMissing));
  expect(save.disabled).toBe(true);
  fireEvent.change(screen.getByRole("combobox"), {
    target: { value: "fixture" },
  });
  fireEvent.click(save);
  await waitFor(() => expect(changes).toHaveLength(1));
  expect(JSON.parse(changes[0]!).policy).toEqual({
    ...policy,
    model: "fixture",
    mcp: [],
  });
});

test("failed catalog refresh keeps the draft but blocks saving stale grants", async () => {
  let online = true;
  globalThis.fetch = async (input) => {
    if (input === url + "/options")
      return online
        ? Response.json(catalog)
        : new Response(null, { status: 503 });
    return Response.json([{ ...bot, policy }]);
  };
  const client = workspace("bot=bot-1&edit=1");
  const field = await screen.findByLabelText<HTMLInputElement>(enUS.bots.name);
  fireEvent.change(field, { target: { value: "Unsaved" } });
  online = false;
  await client.invalidateQueries({ queryKey: ["bot-options", url] });
  await screen.findByText(enUS.bots.offline);
  const save = screen.getByRole<HTMLButtonElement>("button", {
    name: enUS.bots.save,
  });
  expect(save.disabled).toBe(true);
  online = true;
  fireEvent.click(screen.getByText(enUS.bots.retry));
  await waitFor(() => expect(save.disabled).toBe(false));
  expect(screen.getByLabelText<HTMLInputElement>(enUS.bots.name).value).toBe(
    "Unsaved",
  );
});

test("an active Bot cannot save, and deletion requires explicit confirmation", async () => {
  const deletes: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") return Response.json(catalog);
    if (input === url + "/delete") {
      deletes.push(String(options?.body));
      return Response.json({ deleting: bot.bot });
    }
    return Response.json([{ ...bot, phase: "running" }]);
  };
  workspace("bot=bot-1&edit=1");
  expect(
    (
      await screen.findByRole<HTMLButtonElement>("button", {
        name: enUS.bots.save,
      })
    ).disabled,
  ).toBe(true);
  fireEvent.click(screen.getByText(enUS.bots.remove));
  fireEvent.click(screen.getByText(enUS.bots.cancel));
  expect(deletes).toHaveLength(0);
  fireEvent.click(screen.getByText(enUS.bots.remove));
  fireEvent.click(screen.getByText(enUS.bots.confirm));
  await waitFor(() =>
    expect(navigation.replace).toHaveBeenCalledWith("/workspace/bots"),
  );
  expect(deletes).toEqual([JSON.stringify({ bot: bot.bot, route: bot.route })]);
});

test.each([true, false])(
  "a finished deletion navigates without the catalog, only while its page is open: %s",
  async (open) => {
    let deleted = false;
    let finish!: (response: Response) => void;
    globalThis.fetch = async (input) => {
      if (input === url + "/options") return Response.json(catalog);
      if (input === url + "/delete")
        return new Promise<Response>((resolve) => {
          finish = resolve;
        });
      if (deleted) return new Promise<Response>(() => undefined);
      return Response.json([bot]);
    };
    const client = workspace("bot=bot-1&edit=1");
    fireEvent.click(await screen.findByText(enUS.bots.remove));
    fireEvent.click(screen.getByText(enUS.bots.confirm));
    await waitFor(() => expect(finish).toBeTruthy());
    if (!open) cleanup();
    deleted = true;
    finish(Response.json({ deleting: bot.bot }));
    await waitFor(() => expect(client.isMutating()).toBe(0));
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
    expect(navigation.replace.mock.calls).toEqual(
      open ? [["/workspace/bots"]] : [],
    );
  },
);

test.each([true, false])(
  "blocked profile editing requires a confirmed exit: %s",
  async (editable) => {
    const updates: string[] = [];
    globalThis.fetch = async (input) => {
      if (input === url + "/options") return Response.json(catalog);
      if (input === url + "/bots")
        return Response.json([
          { ...bot, policy, phase: "blocked", editable_blocked: editable },
        ]);
      updates.push(String(input));
      return Response.json(bot);
    };
    workspace("bot=bot-1&edit=1");
    await screen.findByText(
      editable ? enUS.bots.blockedEditable : enUS.bots.blocked,
    );
    expect(screen.queryByText(enUS.bots.sleepFirst)).toBeNull();
    const save = screen.getByRole<HTMLButtonElement>("button", {
      name: enUS.bots.save,
    });
    expect(save.disabled).toBe(!editable);
    fireEvent.click(save);
    await waitFor(() =>
      expect(updates).toEqual(editable ? [url + "/update"] : []),
    );
  },
);

test.each([true, false])(
  "queue retry requires a fresh confirmation and token, receipt: %s",
  async (received) => {
    const requests: string[] = [];
    const blocked = { ...bot, phase: "blocked", editable_blocked: true };
    let token: string | undefined;
    globalThis.fetch = async (input, options) => {
      if (input === url + "/bots")
        return Response.json([{ ...blocked, retry_token: token }]);
      if (input === url + "/retry") {
        requests.push(String(options?.body));
        if (!received) throw new Error("lost receipt");
        return Response.json({ retrying: bot.bot });
      }
      return Response.json([]);
    };
    const client = workspace("bot=bot-1");
    await screen.findByText(enUS.bots.blocked);
    expect(screen.queryByText(enUS.bots.retryBot)).toBeNull();
    token = "first";
    await client.invalidateQueries({ queryKey: ["bots", url] });
    fireEvent.click(await screen.findByText(enUS.bots.retryBot));
    expect(screen.getByText(enUS.bots.retryWarning)).toBeTruthy();
    token = "second";
    await client.invalidateQueries({ queryKey: ["bots", url] });
    fireEvent.click(await screen.findByText(enUS.bots.retryBot));
    fireEvent.click(screen.getByText(enUS.bots.cancel));
    expect(requests).toHaveLength(0);
    fireEvent.click(screen.getByText(enUS.bots.retryBot));
    fireEvent.click(screen.getByText(enUS.bots.retryConfirm));
    await screen.findByText(
      received ? enUS.bots.retryAccepted : enUS.bots.retryUnknown,
    );
    expect(requests).toEqual([
      JSON.stringify({ bot: bot.bot, route: bot.route, retry_token: token }),
    ]);
    expect(screen.queryByText(enUS.bots.retryConfirm)).toBeNull();
  },
);

test("blocked cleanup offers retry without loading conversation or settings", async () => {
  globalThis.fetch = async () =>
    Response.json([{ ...bot, phase: "blocked", deleting: true }]);
  workspace("bot=bot-1&edit=1");
  await screen.findByText(enUS.bots.cleanupFailed);
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.getByText(enUS.bots.remove)).toBeTruthy();
});

test("Classic → Bot A → Bot B → Classic keeps streams and credentials isolated", async () => {
  const second = { ...bot, bot: "bot-2", route: "desk-2" };
  const client = new QueryClient();
  const signals: AbortSignal[] = [];
  const bodies: unknown[] = [];
  const unexpected: string[] = [];
  const classic = getAPIClient({ kind: "classic" });
  const classicReads: Array<RequestCredentials | undefined> = [];
  async function readClassic() {
    const client = getAPIClient({ kind: "classic" });
    expect(client).toBe(classic);
    const events: unknown[] = [];
    for await (const event of client.runs.joinStream("bot-bot-1", "run-1")) {
      events.push(event.data);
    }
    expect(events).toEqual(["classic only", null]);
  }
  let settled = false;
  globalThis.fetch = async (input, options) => {
    const path = new URL(String(input)).pathname;
    if (path.startsWith("/api/langgraph/threads/bot-bot-1/runs/run-1")) {
      classicReads.push(options?.credentials);
      return path.endsWith("/stream")
        ? new Response(
            'event: custom\ndata: "classic only"\n\nevent: end\ndata: null\n\n',
            {
              headers: { "Content-Type": "text/event-stream" },
            },
          )
        : Response.json({ status: "running" });
    }
    expect(options?.credentials).toBe("omit");
    if (input === url + "/bots") return Response.json([bot, second]);
    const request = JSON.parse(String(options?.body)) as { bot: string };
    bodies.push(request);
    if (input === url + "/history") {
      return Response.json([
        {
          seq: 7,
          text: "question",
          reply: settled ? "durable" : null,
          run_id: "run-1",
        },
      ]);
    }
    if (input !== url + "/stream") {
      unexpected.push(String(input));
      throw new Error("unexpected request");
    }
    const signal = options!.signal!;
    signals.push(signal);
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const content of [request.bot, " partial"]) {
          const tuple = [
            { type: "AIMessageChunk", id: "run-1-0", content },
            {},
          ];
          controller.enqueue(
            new TextEncoder().encode(
              "event: messages\ndata: " + JSON.stringify(tuple) + "\n\n",
            ),
          );
        }
        signal.addEventListener("abort", () => controller.close(), {
          once: true,
        });
      },
    });
    return new Response(stream, {
      headers: { "Content-Type": "text/event-stream" },
    });
  };
  const desk = (id: string) => {
    navigation.params = new URLSearchParams({ bot: id });
    return (
      <QueryClientProvider client={client}>
        <BotWorkspace url={url} />
      </QueryClientProvider>
    );
  };
  await readClassic();
  const view = render(desk(bot.bot));
  await screen.findByText("bot-1 partial");
  view.rerender(desk(second.bot));
  expect(screen.queryByText("bot-1 partial")).toBeNull();
  await screen.findByText("bot-2 partial");
  expect(signals[0]?.aborted).toBe(true);
  expect(signals[1]?.aborted).toBe(false);
  expect(bodies).toEqual(
    [bot, second].flatMap(({ bot, route }) => [
      { bot, route },
      { bot, route, seq: 7, run_id: "run-1" },
    ]),
  );
  settled = true;
  await client.invalidateQueries({
    queryKey: ["bot-history", url, second.bot, second.route],
  });
  await screen.findByText("durable");
  expect(screen.queryByText("bot-2 partial")).toBeNull();
  expect(signals[1]?.aborted).toBe(true);
  expect(signals).toHaveLength(2);
  view.unmount();
  await readClassic();
  expect(classicReads).toEqual(Array(4).fill("include"));
  expect(unexpected).toEqual([]);
});

test("a dropped stream replays without duplicates and follows only a pinned timeline", async () => {
  let push!: (text: string) => void;
  let disconnect!: () => void;
  let settled = false;
  const joins: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/bots") return Response.json([bot]);
    if (input === url + "/history")
      return Response.json([
        {
          seq: 1,
          text: "hello",
          run_id: "run-1",
          reply: settled ? "complete" : null,
        },
      ]);
    joins.push(String(input));
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        const emit = (event: string, data: unknown) => {
          controller.enqueue(
            new TextEncoder().encode(
              "event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n",
            ),
          );
        };
        const partial = joins.length > 1;
        emit("metadata", { partial });
        push = (content) =>
          emit("messages", [
            { type: "AIMessageChunk", id: "run-1-0", content },
            { partial },
          ]);
        if (!partial) {
          push("start more");
          disconnect = () => controller.close();
        } else
          options!.signal!.addEventListener("abort", () => controller.close(), {
            once: true,
          });
      },
    });
    return new Response(stream, {
      headers: { "Content-Type": "text/event-stream" },
    });
  };
  const client = workspace("bot=bot-1");
  const panel = (await screen.findByText("start more")).closest<HTMLDivElement>(
    "[aria-live]",
  )!;
  let height = 1000;
  Object.defineProperties(panel, {
    scrollHeight: { get: () => height },
    clientHeight: { value: 300 },
  });
  push(" words");
  await screen.findByText("start more words");
  await waitFor(() => expect(panel.scrollTop).toBe(1000));
  panel.scrollTop = 100;
  fireEvent.scroll(panel);
  height = 1300;
  disconnect();
  await waitFor(() => expect(joins).toHaveLength(2), { timeout: 3000 });
  expect(screen.getByText("start more words")).toBeTruthy();
  push("start");
  await act(() => new Promise<void>((resolve) => setTimeout(resolve, 100)));
  expect(screen.getByText("start more words")).toBeTruthy();
  push(" more words");
  await screen.findByText(enUS.bots.partialReply);
  expect(screen.getByText("start more words")).toBeTruthy();
  expect(panel.scrollTop).toBe(100);
  height = 320;
  panel.scrollTop = 20;
  fireEvent.scroll(panel);
  height = 1300;
  push(" again");
  await screen.findByText("start more words again");
  expect(panel.scrollTop).toBe(20);
  panel.scrollTop = 1000;
  fireEvent.scroll(panel);
  height = 1600;
  push(" here");
  await waitFor(() => expect(panel.scrollTop).toBe(1600));
  settled = true;
  await client.invalidateQueries({
    queryKey: ["bot-history", url, bot.bot, bot.route],
  });
  await screen.findByText("complete");
  expect(screen.queryByText(enUS.bots.partialReply)).toBeNull();
  expect(joins).toEqual([url + "/stream", url + "/stream"]);
});

const replayScenarios = [
  "suffix",
  "renumbered suffix",
  "earlier message",
  "second gap",
  "matching suffix",
];

test.each(replayScenarios)(
  "rejoining with a %s never rolls back the last preview",
  async (replay) => {
    const preview = "Alpha beta gamma delta";
    let settled = false;
    let joins = 0;
    let push!: (id: string, content: string) => void;
    let disconnect!: () => void;
    globalThis.fetch = async (input, options) => {
      if (input === url + "/bots") return Response.json([bot]);
      if (input === url + "/history")
        return Response.json([
          {
            seq: 1,
            text: "hello",
            run_id: "run-1",
            reply: settled ? "saved answer" : null,
          },
        ]);
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const emit = (event: string, data: unknown) => {
            controller.enqueue(
              new TextEncoder().encode(
                "event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n",
              ),
            );
          };
          const partial = ++joins > 1 && replay !== "earlier message";
          emit("metadata", { partial });
          push = (id, content) =>
            emit("messages", [
              { type: "AIMessageChunk", id, content },
              { partial },
            ]);
          if (joins === 1) {
            if (replay !== "suffix") push("run-1-0", "Let me check.");
            push(replay === "suffix" ? "run-1-0" : "run-1-1", preview);
          } else if (joins === 3) {
            push(
              "run-1-0",
              replay === "second gap"
                ? "zeta eta theta"
                : " delta epsilon zeta eta",
            );
          } else {
            push("run-1-0", partial ? " delta" : "Let me check.");
          }
          const close = () => controller.close();
          options!.signal!.addEventListener("abort", close, { once: true });
          disconnect = () => {
            options!.signal!.removeEventListener("abort", close);
            close();
          };
        },
      });
      return new Response(stream, {
        headers: { "Content-Type": "text/event-stream" },
      });
    };
    const client = workspace("bot=bot-1");
    await screen.findByText(preview);
    disconnect();
    await waitFor(() => expect(joins).toBe(2), { timeout: 3000 });
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 100)));
    expect(screen.getByText(preview)).toBeTruthy();
    if (replay === "second gap" || replay === "matching suffix") {
      push("run-1-0", " epsilon zeta");
      await screen.findByText("delta epsilon zeta");
      disconnect();
      await waitFor(() => expect(joins).toBe(3), { timeout: 3000 });
      if (replay === "second gap") {
        await screen.findByText("zeta eta theta");
        expect(screen.getByText("delta epsilon zeta")).toBeTruthy();
      } else {
        await screen.findByText("delta epsilon zeta eta");
        expect(screen.queryByText("delta epsilon zeta")).toBeNull();
      }
      expect(screen.getByText(preview)).toBeTruthy();
    } else if (replay !== "earlier message") {
      expect(screen.getByText(enUS.bots.partialReply)).toBeTruthy();
      push("run-1-0", " continues");
      await screen.findByText("delta continues");
      expect(screen.getByText(preview)).toBeTruthy();
      push("run-1-1", "Second message");
      await screen.findByText("Second message");
      expect(screen.getByText(preview)).toBeTruthy();
    } else {
      push("run-1-1", preview + " more");
      await screen.findByText(preview + " more");
    }
    settled = true;
    await client.invalidateQueries({
      queryKey: ["bot-history", url, bot.bot, bot.route],
    });
    await screen.findByText("saved answer");
    expect(screen.queryByText(preview)).toBeNull();
    expect(screen.queryByText(/epsilon zeta|zeta eta theta/)).toBeNull();
    expect(screen.queryByText("Second message")).toBeNull();
    expect(screen.queryByText(enUS.bots.partialReply)).toBeNull();
  },
);

test("a stable stream gets a fresh retry budget on the next outage", async () => {
  let joins = 0;
  let disconnect!: () => void;
  globalThis.fetch = async (input) => {
    if (input === url + "/bots") return Response.json([bot]);
    if (input === url + "/history")
      return Response.json([
        { seq: 1, text: "hello", run_id: "run-1", reply: null },
      ]);
    if (++joins !== 4) return new Response(null, { status: 409 });
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          new TextEncoder().encode("event: metadata\ndata: {}\n\n"),
        );
        disconnect = () => controller.close();
      },
    });
    return new Response(stream, {
      headers: { "Content-Type": "text/event-stream" },
    });
  };
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  try {
    workspace("bot=bot-1");
    for (let step = 0; step < 12; step++) {
      await act(() => rs.advanceTimersByTimeAsync(3000));
    }
    expect(joins).toBe(4);
    await act(() => rs.advanceTimersByTimeAsync(16000));
    disconnect();
    for (let step = 0; step < 12; step++) {
      await act(() => rs.advanceTimersByTimeAsync(3000));
    }
    expect(joins).toBe(7);
  } finally {
    cleanup();
    rs.useRealTimers();
  }
});

test.each([409, 200])(
  "joins are bounded and never repeated after end (%s)",
  async (status) => {
    const calls: string[] = [];
    globalThis.fetch = async (input) => {
      if (input === url + "/bots") return Response.json([bot]);
      if (input === url + "/history")
        return Response.json([
          { seq: 1, text: "hello", run_id: "run-1", reply: null },
        ]);
      calls.push(String(input));
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            new TextEncoder().encode("event: end\ndata: null\n\n"),
          );
          controller.close();
        },
      });
      return new Response(stream, {
        status,
        headers: { "Content-Type": "text/event-stream" },
      });
    };
    rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    try {
      workspace("bot=bot-1");
      for (let step = 0; step < 12; step++) {
        await act(() => rs.advanceTimersByTimeAsync(3000));
      }
      expect(calls).toEqual(
        Array(status === 200 ? 1 : 4).fill(url + "/stream"),
      );
    } finally {
      cleanup();
      rs.useRealTimers();
    }
  },
);

test("a stale Bot join falls back to durable history without creating a Run", async () => {
  const calls: string[] = [];
  let settled = false;
  globalThis.fetch = async (input) => {
    if (input === url + "/bots") return Response.json([bot]);
    if (input === url + "/history")
      return Response.json([
        {
          seq: 1,
          text: "hello",
          run_id: "run-1",
          reply: settled ? "finished" : null,
        },
      ]);
    calls.push(String(input));
    return new Response(null, { status: 409 });
  };
  const client = workspace("bot=bot-1");
  await waitFor(() => expect(calls).toEqual([url + "/stream"]));
  settled = true;
  await client.invalidateQueries({
    queryKey: ["bot-history", url, bot.bot, bot.route],
  });
  await screen.findByText("finished");
  expect(calls).toEqual([url + "/stream"]);
});

test("an uncertain send keeps the draft and reuses the request ID only on explicit retry", async () => {
  const sends: string[] = [];
  globalThis.fetch = async (input, options) => {
    if (input === url + "/bots") return Response.json([bot]);
    if (input === url + "/send") {
      sends.push(String(options?.body));
      if (sends.length === 1) throw new Error("lost receipt");
      return Response.json({ bot: bot.bot, seq: 1 });
    }
    return Response.json([]);
  };
  workspace("bot=bot-1");
  const field = await screen.findByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(field, { target: { value: "hello" } });
  const send = screen.getByRole("button", { name: enUS.bots.send });
  fireEvent.click(send);
  await screen.findByText(enUS.bots.sendFailed);
  expect(sends).toHaveLength(1);
  expect(field.value).toBe("hello");
  fireEvent.click(send);
  await waitFor(() => expect(field.value).toBe(""));
  expect(sends).toHaveLength(2);
  expect(sends[1]).toBe(sends[0]);
  expect(JSON.parse(sends[0]!)).toMatchObject({
    bot: bot.bot,
    route: bot.route,
    text: "hello",
    id: expect.any(String),
  });
});

test.each([
  ["answer", "excerpt"],
  ["prompt", "excerpt"],
  ["attachment", ""],
  ["hidden", ""],
  ["invisible", ""],
  ["offscreen", ""],
  ["outside", ""],
  ["crossing", ""],
  ["editable", ""],
])(
  "handoff prefill is limited to visible message text: %s",
  async (source, expected) => {
    navigation.desk = url;
    const calls: string[] = [];
    globalThis.fetch = async (input) => {
      calls.push(String(input));
      return Response.json([bot]);
    };
    const messagesRef = { current: null };
    render(
      <>
        <div ref={messagesRef} data-testid="messages">
          <div className="is-user">
            <div>
              <div>
                <span data-testid="attachment">file excerpt</span>
                <div
                  className="break-words whitespace-pre-wrap"
                  data-testid="prompt"
                >
                  user excerpt
                </div>
              </div>
            </div>
          </div>
          <div data-assistant-turn="">
            <div className="is-assistant">
              <div>
                <div className="my-3">
                  <p data-testid="answer">text excerpt</p>
                  <p data-testid="crossing">text excerpt</p>
                  <p hidden data-testid="hidden">
                    text excerpt
                  </p>
                  <p data-testid="invisible">text excerpt</p>
                  <p data-testid="offscreen">text excerpt</p>
                  <p
                    contentEditable
                    suppressContentEditableWarning
                    data-testid="editable"
                  >
                    text excerpt
                  </p>
                </div>
              </div>
            </div>
          </div>
        </div>
        <div className="is-user">
          <div>
            <div>
              <div
                className="break-words whitespace-pre-wrap"
                data-testid="outside"
              >
                text excerpt
              </div>
            </div>
          </div>
        </div>
        <BotHandoff messagesRef={messagesRef} />
      </>,
    );
    const selected = screen.getByTestId(source);
    screen.getByTestId("messages").getBoundingClientRect = () =>
      new DOMRect(0, 0, 200, 200);
    selected.checkVisibility = () => source !== "invisible";
    const range = document.createRange();
    range.setStart(selected.firstChild!, 5);
    const end =
      source === "crossing" ? screen.getByTestId("invisible") : selected;
    range.setEnd(end.firstChild!, 12);
    Object.defineProperty(range, "getClientRects", {
      value: () => [new DOMRect(1, source === "offscreen" ? 300 : 1, 40, 15)],
    });
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    const trigger = screen.getByRole("button", { name: enUS.bots.handoff });
    fireEvent.mouseDown(trigger);
    fireEvent.click(trigger);
    const field = await screen.findByLabelText<HTMLTextAreaElement>(
      enUS.bots.handoffExcerpt,
    );
    expect(field.value).toBe(expected);
    expect(calls).toEqual([url + "/bots"]);
    selection.removeAllRanges();
  },
);

test("catalog outages protect unverified selections through removal and retry", async () => {
  const saved: string[] = [];
  const current = {
    ...policy,
    model: "deerflow:maps",
    skills: ["plan", "skill:notes"],
    mcp: ["mcp_lookup"],
  };
  let online = false;
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") {
      return Response.json({
        ...catalog,
        ...(online
          ? {
              models: [{ id: "maps", label: "Maps" }],
              marketplace: [{ id: "notes", label: "Notes", description: "" }],
              mcp: [{ id: "mcp_lookup", label: "Lookup", server: "notes" }],
            }
          : { unavailable: ["marketplace", "mcp", "models"] }),
      });
    }
    if (input === url + "/update") {
      saved.push(String(options?.body));
      return Response.json(bot);
    }
    return Response.json([
      {
        ...bot,
        policy: { ...current, tools: [...current.tools, "read_file"] },
      },
    ]);
  };
  workspace("bot=bot-1&edit=1");
  const save = await screen.findByRole<HTMLButtonElement>("button", {
    name: enUS.bots.save,
  });
  expect(save.disabled).toBe(true);
  expect(screen.getByRole<HTMLSelectElement>("combobox").value).toBe(
    current.model,
  );
  expect(screen.getByText("read_file")).toBeTruthy();
  fireEvent.click(screen.getByText(enUS.bots.discardMissing));
  expect(screen.queryByText(enUS.bots.discardMissing)).toBeNull();
  expect(screen.queryByText(enUS.bots.missingChoice)).toBeNull();
  expect(
    screen.getByText(/deerflow:maps, skill:notes, mcp_lookup/),
  ).toBeTruthy();
  expect(save.disabled).toBe(true);
  online = true;
  fireEvent.click(screen.getByText(enUS.bots.retry));
  await waitFor(() => expect(save.disabled).toBe(false));
  fireEvent.click(save);
  await waitFor(() => expect(saved).toHaveLength(1));
  expect(JSON.parse(saved[0]!).policy).toEqual(current);
});

test("unverified entries can be removed individually while keeping healthy tools", async () => {
  const saved: string[] = [];
  const current = {
    ...policy,
    skills: ["plan", "skill:notes"],
    mcp: ["mcp_lookup", "mcp_search"],
  };
  globalThis.fetch = async (input, options) => {
    if (input === url + "/options") {
      return Response.json({
        ...catalog,
        unavailable: ["marketplace", "mcp"],
        mcp: [{ id: "mcp_search", label: "Search", server: "docs" }],
      });
    }
    if (input === url + "/update") {
      saved.push(String(options?.body));
      return Response.json(bot);
    }
    return Response.json([{ ...bot, policy: current }]);
  };
  workspace("bot=bot-1&edit=1");
  const save = await screen.findByRole<HTMLButtonElement>("button", {
    name: enUS.bots.save,
  });
  fireEvent.change(screen.getByLabelText(enUS.bots.name), {
    target: { value: "Renamed" },
  });
  expect(screen.queryByText(enUS.bots.discardMissing)).toBeNull();
  for (const id of ["skill:notes", "mcp_lookup"]) {
    expect(save.disabled).toBe(true);
    fireEvent.click(
      screen.getByRole("button", {
        name: enUS.bots.removeUnverified + ": " + id,
      }),
    );
  }
  expect(saved).toHaveLength(0);
  expect(save.disabled).toBe(false);
  fireEvent.click(save);
  await waitFor(() => expect(saved).toHaveLength(1));
  expect(JSON.parse(saved[0]!)).toMatchObject({
    display_name: "Renamed",
    policy: { ...policy, mcp: ["mcp_search"] },
  });
});

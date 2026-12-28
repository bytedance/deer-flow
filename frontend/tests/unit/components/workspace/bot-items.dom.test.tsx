import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { StrictMode } from "react";

import { BotWorkspace } from "@/components/workspace/bots/bot-workspace";
import { enUS } from "@/core/i18n/locales/en-US";

const navigation = rs.hoisted(() => ({
  params: new URLSearchParams(),
  replace: rs.fn(),
}));
rs.mock("next/navigation", () => ({
  useRouter: () => navigation,
  useSearchParams: () => navigation.params,
}));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));

const text = enUS.bots;
const localDesk = "http://127.0.0.1:8787";
const ownerDesk = window.location.origin + "/bot-desk/alice";
const bot = {
  bot: "bot-1",
  route: "desk-1",
  display_name: "Reader",
  instructions: "",
  phase: "stopped",
  config_version: "opened",
};
const planned = {
  id: "a".repeat(32),
  title: "Ship 1.4",
  state: "planned",
  prompt: null as string | null,
  revision: 1,
  created_at: 1,
  updated_at: 1,
};
type Sent = { path: string; body: string; init?: RequestInit };
const original = globalThis.fetch;
let bots: Record<string, unknown>[];
let sent: Sent[];
let onItems: () => Promise<Response> | Response;
let onItem: (body: Record<string, unknown>) => Promise<Response> | Response;

beforeEach(() => {
  bots = [bot];
  sent = [];
  onItems = () => Response.json({ items: [planned] });
  onItem = () => new Response(null, { status: 500 });
  globalThis.fetch = async (input, init) => {
    const target = input as string;
    const path = target.slice(target.lastIndexOf("/"));
    if (path === "/bots") return Response.json(bots);
    if (path === "/history") return Response.json([]);
    const body = init?.body as string;
    sent.push({ path, body, init });
    return path === "/items"
      ? onItems()
      : onItem(JSON.parse(body) as Record<string, unknown>);
  };
});

afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
  globalThis.fetch = original;
});

function failure(status: number, error: string, outcome = "unchanged") {
  return Response.json({ error, outcome, message: "the reason" }, { status });
}

function open(desk = localDesk) {
  const client = new QueryClient();
  const page = (target: string) => (
    <StrictMode>
      <QueryClientProvider client={client}>
        <BotWorkspace key={target} url={target} />
      </QueryClientProvider>
    </StrictMode>
  );
  navigation.params = new URLSearchParams("bot=bot-1");
  const view = render(page(desk));
  return {
    refresh: async () => {
      await act(() => client.invalidateQueries({ queryKey: ["bots", desk] }));
      await settle();
    },
    invalidateAll: () => act(() => client.invalidateQueries()),
    show: (query: string, target = desk) => {
      navigation.params = new URLSearchParams(query);
      view.rerender(page(target));
    },
    leave: view.unmount,
  };
}

const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const press = (name: string) => fireEvent.click(button(name));
const settle = () =>
  act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));
const paths = () => sent.map(({ path }) => path);
const changes = () => sent.filter(({ path }) => path === "/item");

async function loaded(desk?: string) {
  const view = open(desk);
  fireEvent.click(await screen.findByRole("button", { name: text.items }));
  press(text.itemsLoad);
  await screen.findByRole("button", { name: text.itemsReload });
  return view;
}

function deferred() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((settled) => {
    resolve = settled;
  });
  return { promise, resolve };
}

function create(title: string) {
  fireEvent.change(screen.getByLabelText(text.itemTitle), {
    target: { value: title },
  });
  press(text.itemCreate);
}

test("only the load button asks for Items, once per click", async () => {
  const view = open();
  const trigger = await screen.findByRole("button", { name: text.items });
  expect(screen.queryByRole("button", { name: text.itemsLoad })).toBeNull();
  fireEvent.click(trigger);
  expect(screen.getByText(text.itemsWake)).toBeTruthy();
  const wakeups = async () => {
    window.dispatchEvent(new Event("focus"));
    document.dispatchEvent(new Event("visibilitychange"));
    act(() => onlineManager.setOnline(false));
    act(() => onlineManager.setOnline(true));
    window.dispatchEvent(new Event("online"));
    await view.invalidateAll();
    await settle();
  };
  await wakeups();
  expect(sent).toHaveLength(0);
  fireEvent.click(button(text.itemsLoad));
  fireEvent.click(button(text.itemsLoad));
  await screen.findByText("Ship 1.4");
  await wakeups();
  fireEvent.click(trigger);
  fireEvent.click(trigger);
  expect(screen.getByText("Ship 1.4")).toBeTruthy();
  expect(paths()).toEqual(["/items"]);
  expect(JSON.parse(sent[0]!.body)).toEqual({
    bot: "bot-1",
    route: "desk-1",
    config_version: "opened",
  });
  expect(sent[0]!.init?.credentials).toBe("omit");
});

test("the owner desk gets the session and the CSRF token", async () => {
  document.cookie = "csrf_token=synthetic";
  onItem = ({ title }) =>
    Response.json({ item: { ...planned, id: "b".repeat(32), title } });
  await loaded(ownerDesk);
  create("Second");
  await screen.findByText("Second");
  expect(paths()).toEqual(["/items", "/item"]);
  for (const { init } of sent) {
    expect(init?.credentials).toBe("same-origin");
    expect(new Headers(init?.headers).get("X-CSRF-Token")).toBe("synthetic");
  }
});

test("open Items, questions and closed Items are listed as plain text", async () => {
  onItems = () =>
    Response.json({
      items: [
        planned,
        {
          ...planned,
          id: "b".repeat(32),
          title: "Release",
          state: "needs_you",
          prompt: "<b>Ship now?</b>",
        },
        { ...planned, id: "c".repeat(32), title: "Old", state: "done" },
      ],
    });
  await loaded();
  const asked = screen.getByRole("region", { name: text.itemsAsked });
  expect(within(asked).getByText("<b>Ship now?</b>")).toBeTruthy();
  expect(
    within(asked)
      .getAllByRole("button")
      .map((entry) => entry.textContent),
  ).toEqual([
    text.itemMoves.in_progress,
    text.itemMoves.waiting,
    text.itemMoves.canceled,
  ]);
  const closed = screen.getByRole("region", { name: text.itemsClosed });
  expect(within(closed).getByText("Old")).toBeTruthy();
  expect(within(closed).queryByRole("button")).toBeNull();
});

test("moves send the shown revision, and closing needs a confirmation", async () => {
  onItem = ({ state, revision, prompt }) =>
    Response.json({
      item: {
        ...planned,
        state,
        prompt: prompt ?? null,
        revision: Number(revision) + 1,
      },
    });
  await loaded();
  press(text.itemMoves.needs_you);
  expect(button(text.itemAsk).disabled).toBe(true);
  fireEvent.change(screen.getByLabelText(text.itemPrompt), {
    target: { value: " Ship now? " },
  });
  press(text.itemAsk);
  await screen.findByText("Ship now?");
  press(text.itemMoves.in_progress);
  await screen.findByText(text.itemStates.in_progress);
  expect(screen.queryByText("Ship now?")).toBeNull();
  press(text.itemMoves.done);
  expect(changes()).toHaveLength(2);
  press(`${text.itemConfirm}: ${text.itemStates.done}`);
  await screen.findByRole("region", { name: text.itemsClosed });
  const bodies = changes().map(
    ({ body }) => JSON.parse(body) as Record<string, unknown>,
  );
  expect(bodies.map(({ key: _key, ...body }) => body)).toEqual(
    [
      { revision: 1, state: "needs_you", prompt: "Ship now?" },
      { revision: 2, state: "in_progress" },
      { revision: 3, state: "done" },
    ].map((body) => ({
      bot: "bot-1",
      route: "desk-1",
      config_version: "opened",
      action: "move",
      id: planned.id,
      ...body,
    })),
  );
  expect(new Set(bodies.map(({ key }) => key)).size).toBe(3);
  expect(paths().filter((path) => path === "/items")).toHaveLength(1);
});

test("an unknown result is repeated only on request, with the same body", async () => {
  onItem = () => {
    throw new TypeError("cut");
  };
  const view = await loaded();
  create("Second");
  await screen.findByText(text.itemUnknown);
  expect(screen.getByText(`${text.itemCreate}: Second`)).toBeTruthy();
  act(() => onlineManager.setOnline(false));
  act(() => onlineManager.setOnline(true));
  window.dispatchEvent(new Event("online"));
  await view.invalidateAll();
  await settle();
  expect(changes()).toHaveLength(1);
  expect(button(text.itemMoves.waiting).disabled).toBe(true);
  onItem = () => failure(503, "unavailable");
  press(text.itemRetry);
  await waitFor(() => expect(changes()).toHaveLength(2));
  await screen.findByText(text.itemUnknown);
  expect(screen.queryByText(text.itemUnsent)).toBeNull();
  const second = { ...planned, id: "b".repeat(32), title: "Second" };
  const moved = { ...second, state: "waiting", revision: 2 };
  onItem = () => Response.json({ item: second });
  onItems = () => Response.json({ items: [planned, moved] });
  press(text.itemRetry);
  await screen.findByText(text.itemStates.waiting);
  expect(new Set(changes().map(({ body }) => body)).size).toBe(1);
  expect(paths()).toEqual(["/items", "/item", "/item", "/item", "/items"]);
  create("Second");
  await waitFor(() => expect(changes()).toHaveLength(4));
  expect(changes()[3]!.body).not.toBe(changes()[0]!.body);
});

test("giving up on an unknown creation clears its title", async () => {
  await loaded();
  create("Second");
  await screen.findByText(text.itemUnknown);
  press(text.itemDismiss);
  expect(screen.queryByDisplayValue("Second")).toBeNull();
  expect(button(text.itemCreate).disabled).toBe(true);
  expect(changes()).toHaveLength(1);
});

test("a retry that meets a newer version drops the unknown change", async () => {
  await loaded();
  press(text.itemMoves.waiting);
  await screen.findByText(text.itemUnknown);
  onItem = () => failure(412, "stale_selection");
  press(text.itemRetry);
  await screen.findByText(text.itemsChanged);
  await settle();
  expect(screen.queryByText("Ship 1.4")).toBeNull();
  expect(screen.queryByText(text.itemRetry)).toBeNull();
  expect(paths()).toEqual(["/items", "/item", "/item"]);
});

test("a session that cannot be verified keeps the Bot and the change", async () => {
  onItem = () => failure(503, "session", "unknown");
  await loaded(ownerDesk);
  press(text.itemMoves.waiting);
  await screen.findByText(text.itemUnknown);
  expect(screen.getByText("Ship 1.4")).toBeTruthy();
  expect(screen.queryByText(text.denied)).toBeNull();
  expect(button(text.itemRetry).disabled).toBe(false);
});

test("a change that was not sent stays available for an explicit retry", async () => {
  onItem = () => failure(503, "unavailable");
  await loaded();
  create("Second");
  await screen.findByText(text.itemUnsent);
  press(text.itemDismiss);
  expect(screen.queryByText(text.itemUnsent)).toBeNull();
  expect(screen.getByDisplayValue("Second")).toBeTruthy();
  expect(paths()).toEqual(["/items", "/item"]);
});

test.each([
  [409, 2],
  [404, 2],
  [422, 1],
])(
  "a refusal with %i is never repeated and leads to %i listings",
  async (status, listings) => {
    onItem = () => failure(status, "refused");
    await loaded();
    onItems = () =>
      Response.json({
        items: [{ ...planned, state: "in_progress", revision: 5 }],
      });
    press(text.itemMoves.waiting);
    await screen.findByText(new RegExp("the reason"));
    await settle();
    expect(screen.getByText(text.itemRefused)).toBeTruthy();
    expect(screen.queryByText(text.itemRetry)).toBeNull();
    expect(changes()).toHaveLength(1);
    expect(paths().filter((path) => path === "/items")).toHaveLength(listings);
    if (listings === 2)
      expect(screen.getByText(text.itemStates.in_progress)).toBeTruthy();
  },
);

test("a failed reload keeps the list and says that it may be old", async () => {
  await loaded();
  onItems = () => failure(503, "unavailable");
  press(text.itemsReload);
  await screen.findByText(text.itemsOutdated);
  expect(screen.getByText("Ship 1.4")).toBeTruthy();
});

test.each([
  [412, "stale_selection", text.itemsChanged],
  [409, "unknown_bot", text.itemsChanged],
  [403, "owner", text.itemsOwner],
])(
  "HTTP %i %s clears the Items and drops the change",
  async (status, error, message) => {
    onItem = () => failure(status, error);
    await loaded(ownerDesk);
    press(text.itemMoves.waiting);
    await screen.findByText(message);
    await settle();
    expect(screen.queryByText("Ship 1.4")).toBeNull();
    expect(screen.queryByText(text.itemRetry)).toBeNull();
    expect(screen.queryByText(text.denied)).toBeNull();
    expect(paths()).toEqual(["/items", "/item"]);
  },
);

test.each([
  [401, "/items"],
  [403, "/items"],
  [401, "/item"],
  [403, "/item"],
])(
  "a session refused with %i by %s hides the whole Bot on the owner desk",
  async (status, path) => {
    await loaded(ownerDesk);
    const refuse = () => failure(status, "session", "unknown");
    if (path === "/items") {
      onItems = refuse;
      press(text.itemsReload);
    } else {
      onItem = refuse;
      press(text.itemMoves.waiting);
    }
    await screen.findByText(text.denied);
    expect(screen.queryByText("Ship 1.4")).toBeNull();
    expect(screen.queryByText("Reader")).toBeNull();
  },
);

test("the local desk treats a bare 403 as an outage", async () => {
  await loaded();
  onItems = () => new Response(null, { status: 403 });
  press(text.itemsReload);
  await screen.findByText(text.itemsOutdated);
  expect(screen.getByText("Ship 1.4")).toBeTruthy();
  expect(screen.queryByText(text.denied)).toBeNull();
});

test.each([
  ["a new configuration version", { config_version: "saved" }],
  ["a revoked owner", { held: true }],
])(
  "%s drops an unconfirmed change and wakes nothing",
  async (_name, update) => {
    const view = await loaded(ownerDesk);
    press(text.itemMoves.waiting);
    await screen.findByText(text.itemUnknown);
    bots = [{ ...bot, ...update }];
    await view.refresh();
    await screen.findByText(text.itemsChanged);
    expect(screen.queryByText("Ship 1.4")).toBeNull();
    expect(screen.queryByText(text.itemRetry)).toBeNull();
    await settle();
    expect(paths()).toEqual(["/items", "/item"]);
    press(text.itemsLoad);
    await screen.findByText("Ship 1.4");
    expect(screen.queryByText(text.itemsChanged)).toBeNull();
    if ("held" in update) {
      bots = [bot];
      await view.refresh();
      expect(screen.getByText("Ship 1.4")).toBeTruthy();
    }
    expect(paths()).toEqual(["/items", "/item", "/items"]);
  },
);

test.each(["version", "Bot", "account", "logout"])(
  "a change of %s aborts a pending change and ignores its late answer",
  async (kind) => {
    const other = { ...bot, bot: "bot-2", route: "desk-2" };
    bots = [bot, other];
    const view = await loaded(ownerDesk);
    const late = deferred();
    onItem = () => late.promise;
    create("Private title");
    await waitFor(() => expect(changes()).toHaveLength(1));
    if (kind === "version") {
      bots = [{ ...bot, config_version: "saved" }, other];
      await view.refresh();
    } else if (kind === "Bot") view.show("bot=bot-2");
    else if (kind === "account")
      view.show("bot=bot-1", window.location.origin + "/bot-desk/bob");
    else view.leave();
    await waitFor(() => expect(changes()[0]!.init?.signal?.aborted).toBe(true));
    late.resolve(
      Response.json({
        item: { ...planned, id: "b".repeat(32), title: "Private title" },
      }),
    );
    await settle();
    expect(screen.queryByText("Private title")).toBeNull();
    expect(screen.queryByDisplayValue("Private title")).toBeNull();
    expect(screen.queryByText("Ship 1.4")).toBeNull();
    expect(paths()).toEqual(["/items", "/item"]);
  },
);

test("a late listing of an earlier version is not shown", async () => {
  const late = deferred();
  onItems = () => late.promise;
  const view = open();
  fireEvent.click(await screen.findByRole("button", { name: text.items }));
  press(text.itemsLoad);
  bots = [{ ...bot, config_version: "saved" }];
  await view.refresh();
  late.resolve(Response.json({ items: [planned] }));
  await screen.findByText(text.itemsChanged);
  await settle();
  expect(screen.queryByText("Ship 1.4")).toBeNull();
  expect(paths()).toEqual(["/items"]);
});

test("a desk without versions and a blocked Bot get no Item request", async () => {
  bots = [{ ...bot, config_version: undefined }];
  const view = open();
  fireEvent.click(await screen.findByRole("button", { name: text.items }));
  expect(screen.getByText(text.itemsVersionMissing)).toBeTruthy();
  bots = [{ ...bot, phase: "blocked" }];
  await view.refresh();
  expect(button(text.itemsLoad).disabled).toBe(true);
  expect(sent).toHaveLength(0);
});

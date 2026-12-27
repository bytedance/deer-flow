import { afterEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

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

const url = "http://127.0.0.1:8787";
const bot = {
  bot: "bot-1",
  route: "desk-1",
  display_name: "Reader",
  instructions: "Summarize",
  phase: "stopped",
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
});

function workspace(query: string) {
  navigation.params = new URLSearchParams(query);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <BotWorkspace url={url} />
    </QueryClientProvider>,
  );
}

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
    display_name: "Writer",
    instructions: bot.instructions,
    policy: { ...policy, avatar: "cat", tools: [] },
  });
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

test("blocked cleanup offers retry without loading conversation or settings", async () => {
  globalThis.fetch = async () =>
    Response.json([{ ...bot, phase: "blocked", deleting: true }]);
  workspace("bot=bot-1&edit=1");
  await screen.findByText(enUS.bots.cleanupFailed);
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.getByText(enUS.bots.remove)).toBeTruthy();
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
    route: bot.route,
    text: "hello",
    id: expect.any(String),
  });
});

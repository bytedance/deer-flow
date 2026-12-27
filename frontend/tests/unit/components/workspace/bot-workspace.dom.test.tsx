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
    JSON.stringify({ display_name: "Reader", instructions: "Summarize" }),
  );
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

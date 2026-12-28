import { afterEach, describe, expect, test } from "@rstest/core";

import { type Bot } from "@/core/bots/api";
import {
  changeItem,
  createRequest,
  isClosed,
  type Item,
  ITEM_MOVES,
  type ItemError,
  itemScope,
  listItems,
  mergeItem,
  moveRequest,
  readItemFailure,
} from "@/core/bots/items";

const url = "http://127.0.0.1:8787";
const scope = { bot: "bot-1", route: "desk-1", config_version: "opened" };
const item: Item = {
  id: "a".repeat(32),
  title: "Ship 1.4",
  state: "planned",
  prompt: null,
  revision: 1,
  created_at: 1,
  updated_at: 1,
};
const original = globalThis.fetch;
const signal = () => new AbortController().signal;

afterEach(() => {
  globalThis.fetch = original;
});

function answer(status: number, body?: unknown) {
  return body === undefined
    ? new Response(null, { status })
    : Response.json(body, { status });
}

describe("request bodies", () => {
  test("carry the opened version, a fresh key and only the documented fields", () => {
    const created = createRequest(scope, "Ship 1.4");
    expect(created).toEqual({
      ...scope,
      action: "create",
      key: created.key,
      title: "Ship 1.4",
    });
    const asked = moveRequest(scope, item, "needs_you", "Ship now?");
    expect(asked).toEqual({
      ...scope,
      action: "move",
      key: asked.key,
      id: item.id,
      revision: 1,
      state: "needs_you",
      prompt: "Ship now?",
    });
    expect("prompt" in moveRequest(scope, item, "waiting", "stray")).toBe(
      false,
    );
    expect(createRequest(scope, "Ship 1.4").key).not.toBe(created.key);
    expect(Object.isFrozen(created)).toBe(true);
  });

  test("need a config version", () => {
    const bot = { ...scope, phase: "stopped" } as Bot;
    expect(itemScope(bot)).toEqual(scope);
    expect(itemScope({ ...bot, config_version: undefined })).toBeNull();
  });
});

test("moves mirror the transitions of the unit", () => {
  expect(
    Object.fromEntries(
      Object.entries(ITEM_MOVES).map(([from, to]) => [from, [...to].sort()]),
    ),
  ).toEqual({
    planned: ["canceled", "in_progress", "needs_you", "waiting"],
    in_progress: ["canceled", "done", "needs_you", "waiting"],
    waiting: ["canceled", "in_progress", "needs_you"],
    needs_you: ["canceled", "in_progress", "waiting"],
    done: [],
    canceled: [],
  });
  expect(isClosed({ ...item, state: "done" })).toBe(true);
  expect(isClosed(item)).toBe(false);
});

test.each([
  [
    409,
    { error: "refused", outcome: "unchanged", message: "stale" },
    "refused",
    "unchanged",
    "stale",
  ],
  [
    409,
    { error: "unknown_bot", outcome: "unknown" },
    "unknown_bot",
    "unknown",
    undefined,
  ],
  [403, { error: "owner", outcome: "unknown" }, "owner", "unknown", undefined],
  [
    503,
    { error: "unavailable", outcome: "unchanged" },
    "unavailable",
    "unchanged",
    undefined,
  ],
  [
    409,
    { error: "refused", outcome: "unchanged", message: {} },
    "refused",
    "unchanged",
    undefined,
  ],
  [503, { error: "unavailable" }, null, "unknown", undefined],
  [503, { error: "novel", outcome: "unchanged" }, null, "unknown", undefined],
  [500, undefined, null, "unknown", undefined],
  [404, undefined, null, "unchanged", undefined],
] as const)(
  "HTTP %i with %j reads as %s and %s",
  async (status, body, code, outcome, reason) => {
    const error = await readItemFailure(answer(status, body));
    expect(error).toMatchObject({ status, code, outcome });
    expect(error.reason).toBe(reason);
  },
);

test.each([
  ["a cut connection", () => Promise.reject(new TypeError("cut"))],
  ["a body that is not JSON", async () => new Response("<html>")],
  ["a malformed Item", async () => answer(200, { item: { id: item.id } })],
  [
    "another Item",
    async () =>
      answer(200, {
        item: { ...item, id: "b".repeat(32), state: "waiting", revision: 2 },
      }),
  ],
])("%s leaves a change unknown", async (_name, respond) => {
  globalThis.fetch = respond;
  const failed = await changeItem(
    url,
    moveRequest(scope, item, "waiting"),
    signal(),
  ).catch((error: unknown) => error as ItemError);
  expect(failed).toMatchObject({ code: null, outcome: "unknown" });
});

test("a listing posts the scope only", async () => {
  const sent: unknown[] = [];
  globalThis.fetch = async (input, init) => {
    sent.push([input, init?.method, JSON.parse(init?.body as string)]);
    return answer(200, { items: [item] });
  };
  await expect(listItems(url, scope, signal())).resolves.toEqual([item]);
  expect(sent).toEqual([[url + "/items", "POST", scope]]);
});

test("a repeated first result never replaces a later revision", () => {
  const later: Item = { ...item, state: "in_progress", revision: 3 };
  expect(mergeItem([later], { ...item, revision: 2 })).toEqual([later]);
  expect(mergeItem([item], later)).toEqual([later]);
  expect(mergeItem([], item)).toEqual([item]);
});

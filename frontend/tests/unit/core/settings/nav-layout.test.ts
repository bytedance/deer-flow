import { expect, test } from "@rstest/core";

import {
  DEFAULT_NAV_LAYOUT,
  encodeNavLayoutCookie,
  mergeNavLayout,
  moveNavItem,
  parseNavLayout,
  parseNavLayoutCookie,
  reconcileCommittedOrder,
  resolveNavLayout,
  type NavGateContext,
  type NavItemShape,
} from "@/core/settings/nav-layout";

const ctx: NavGateContext = {
  user: null,
  staticMode: false,
  agentsEnabled: true,
};

const items: NavItemShape[] = [
  {
    key: "new-chat",
    configurable: false,
    fixedPosition: "first",
    defaultGroup: "primary",
    order: -10,
  },
  {
    key: "chats",
    configurable: true,
    defaultGroup: "primary",
    order: 10,
  },
  {
    key: "search",
    configurable: true,
    defaultGroup: "primary",
    order: 0,
  },
  {
    key: "agents",
    configurable: true,
    defaultGroup: "primary",
    order: 20,
  },
  {
    key: "scheduled-tasks",
    configurable: true,
    defaultGroup: "primary",
    order: 30,
  },
  {
    key: "usage",
    configurable: true,
    defaultGroup: "primary",
    order: 40,
  },
  {
    key: "capabilities",
    configurable: true,
    defaultGroup: "primary",
    order: 50,
  },
];

function keys(list: NavItemShape[]): string[] {
  return list.map((item) => item.key);
}

test("the default layout pins new chat first and keeps the shipped product order", () => {
  const { primary, more } = resolveNavLayout(items, DEFAULT_NAV_LAYOUT, ctx);

  expect(keys(primary)).toEqual([
    "new-chat",
    "search",
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ]);
  expect(more).toEqual([]);
});

test("moving an item into more removes it from the primary group", () => {
  const layout = {
    version: 1 as const,
    primary: ["chats", "search", "agents", "scheduled-tasks", "capabilities"],
    more: ["usage"],
  };

  const { primary, more } = resolveNavLayout(items, layout, ctx);

  expect(keys(primary)).toEqual([
    "new-chat",
    "chats",
    "search",
    "agents",
    "scheduled-tasks",
    "capabilities",
  ]);
  expect(keys(more)).toEqual(["usage"]);
});

test("unknown keys are ignored instead of breaking the layout", () => {
  const layout = {
    version: 1 as const,
    primary: ["search", "ghost"],
    more: ["also-ghost"],
  };

  const { primary, more } = resolveNavLayout(items, layout, ctx);

  expect(keys(primary)).toEqual([
    "new-chat",
    "search",
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ]);
  expect(more).toEqual([]);
});

test("items missing from the layout are inserted at their default order", () => {
  const layout = { version: 1 as const, primary: ["search"], more: [] };

  const { primary } = resolveNavLayout(items, layout, ctx);

  expect(keys(primary)).toEqual([
    "new-chat",
    "search",
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ]);
});

test("a fixed item stays first even when the layout lists it elsewhere", () => {
  const layout = {
    version: 1 as const,
    primary: ["search"],
    more: ["new-chat"],
  };

  const { primary, more } = resolveNavLayout(items, layout, ctx);

  expect(keys(primary)[0]).toBe("new-chat");
  expect(keys(primary)).toHaveLength(7);
  expect(keys(more)).not.toContain("new-chat");
});

test("gated items are filtered out of both groups", () => {
  const gated = items.map((item) =>
    item.key === "usage" ? { ...item, isEnabled: () => false } : item,
  );

  const { primary, more } = resolveNavLayout(
    gated,
    { version: 1, primary: ["search"], more: ["usage"] },
    ctx,
  );

  expect(keys(primary)).not.toContain("usage");
  expect(keys(more)).not.toContain("usage");
});

test("a disabled item stays visible and follows the saved layout", () => {
  const gated = items.map((item) =>
    item.key === "agents" ? { ...item, isDisabled: () => true } : item,
  );

  const { primary, more } = resolveNavLayout(
    gated,
    { version: 1, primary: ["search"], more: ["agents"] },
    ctx,
  );

  expect(keys(primary)).toEqual([
    "new-chat",
    "search",
    "chats",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ]);
  expect(keys(more)).toEqual(["agents"]);
});

test("mergeNavLayout keeps a hidden entry next to its visible neighbor", () => {
  const saved = {
    version: 1 as const,
    primary: ["chats", "usage", "search"],
    more: [],
  };

  // Usage is hidden for this viewer; reordering the visible entries must not
  // drop its saved position.
  expect(mergeNavLayout(saved, ["search", "chats"], [])).toEqual({
    version: 1,
    primary: ["search", "chats", "usage"],
    more: [],
  });
});

test("mergeNavLayout keeps a leading hidden entry beside its following neighbor", () => {
  const saved = {
    version: 1 as const,
    primary: ["usage", "chats", "search"],
    more: [],
  };

  expect(mergeNavLayout(saved, ["search", "chats"], [])).toEqual({
    version: 1,
    primary: ["search", "usage", "chats"],
    more: [],
  });
});

test("mergeNavLayout keeps unknown keys from another version", () => {
  const saved = {
    version: 1 as const,
    primary: ["chats", "ghost", "search"],
    more: [],
  };

  expect(mergeNavLayout(saved, ["search", "chats"], [])).toEqual({
    version: 1,
    primary: ["search", "chats", "ghost"],
    more: [],
  });
});

test("mergeNavLayout appends a hidden entry with no visible neighbor", () => {
  const saved = {
    version: 1 as const,
    primary: ["ghost", "also-ghost"],
    more: [],
  };

  expect(mergeNavLayout(saved, ["search"], [])).toEqual({
    version: 1,
    primary: ["search", "ghost", "also-ghost"],
    more: [],
  });
});

test("mergeNavLayout keeps hidden entries in both groups", () => {
  const saved = {
    version: 1 as const,
    primary: ["chats"],
    more: ["usage", "capabilities"],
  };

  expect(mergeNavLayout(saved, ["chats"], ["capabilities"])).toEqual({
    version: 1,
    primary: ["chats"],
    more: ["usage", "capabilities"],
  });
});

test("mergeNavLayout does not duplicate an entry moved to the other group", () => {
  const saved = {
    version: 1 as const,
    primary: ["chats", "usage"],
    more: [],
  };

  expect(mergeNavLayout(saved, ["chats"], ["usage"])).toEqual({
    version: 1,
    primary: ["chats"],
    more: ["usage"],
  });
});

test("mergeNavLayout keeps the dialog order when nothing is hidden", () => {
  const saved = {
    version: 1 as const,
    primary: ["chats", "search"],
    more: [],
  };

  expect(mergeNavLayout(saved, ["search", "chats"], [])).toEqual({
    version: 1,
    primary: ["search", "chats"],
    more: [],
  });
});

test("mergeNavLayout keeps each group within the Gateway's entry limit", () => {
  const hiddenPrimary = Array.from(
    { length: 50 },
    (_, index) => `ghost-${index}`,
  );
  const hiddenMore = Array.from(
    { length: 50 },
    (_, index) => `more-ghost-${index}`,
  );
  const saved = {
    version: 1 as const,
    primary: hiddenPrimary,
    more: hiddenMore,
  };

  const merged = mergeNavLayout(saved, ["search", "chats"], ["usage"]);

  expect(merged.primary).toHaveLength(50);
  expect(merged.primary.slice(0, 2)).toEqual(["search", "chats"]);
  expect(merged.more).toHaveLength(50);
  expect(merged.more[0]).toBe("usage");
});

test("mergeNavLayout drops hidden saved keys the Gateway would reject", () => {
  const overlong = "k".repeat(65);
  const saved = {
    version: 1 as const,
    primary: ["chats", overlong, "\ud800", "search"],
    more: [overlong, "\udfff"],
  };

  expect(mergeNavLayout(saved, ["search", "chats"], [])).toEqual({
    version: 1,
    primary: ["search", "chats"],
    more: [],
  });
});

test("parseNavLayout falls back to the default for malformed values", () => {
  expect(parseNavLayout(null)).toEqual(DEFAULT_NAV_LAYOUT);
  expect(parseNavLayout({ version: 2, primary: ["search"], more: [] })).toEqual(
    DEFAULT_NAV_LAYOUT,
  );
  expect(parseNavLayout({ version: 1, primary: "nope", more: [] })).toEqual(
    DEFAULT_NAV_LAYOUT,
  );
});

test("parseNavLayout keeps valid entries and drops invalid ones item by item", () => {
  expect(
    parseNavLayout({
      version: 1,
      primary: [
        "search",
        42,
        "search",
        null,
        "usage",
        "k".repeat(65),
        "\ud800",
        "😀",
      ],
      more: ["capabilities", {}, "capabilities", "\udfff"],
    }),
  ).toEqual({
    version: 1,
    primary: ["search", "usage", "😀"],
    more: ["capabilities"],
  });
});

test("parseNavLayout returns a copy so callers cannot mutate the default", () => {
  const parsed = parseNavLayout(DEFAULT_NAV_LAYOUT);
  parsed.primary.push("mutated");

  expect(DEFAULT_NAV_LAYOUT.primary).not.toContain("mutated");
});

test("parseNavLayout keeps a key in the first group that lists it", () => {
  expect(
    parseNavLayout({
      version: 1,
      primary: ["search"],
      more: ["search", "usage"],
    }),
  ).toEqual({ version: 1, primary: ["search"], more: ["usage"] });
});

test("moveNavItem moves an entry to the end of the other group", () => {
  const layout = {
    version: 1 as const,
    primary: ["search", "usage"],
    more: [],
  };

  expect(moveNavItem(layout, "usage", "more")).toEqual({
    version: 1,
    primary: ["search"],
    more: ["usage"],
  });
});

test("moveNavItem moves an entry back at the requested index", () => {
  const layout = {
    version: 1 as const,
    primary: ["search", "agents"],
    more: ["usage", "capabilities"],
  };

  expect(moveNavItem(layout, "capabilities", "primary", 1)).toEqual({
    version: 1,
    primary: ["search", "capabilities", "agents"],
    more: ["usage"],
  });
});

test("moveNavItem reorders within one group", () => {
  const layout = {
    version: 1 as const,
    primary: ["search", "agents", "usage"],
    more: [],
  };

  expect(moveNavItem(layout, "usage", "primary", 0)).toEqual({
    version: 1,
    primary: ["usage", "search", "agents"],
    more: [],
  });
});

test("moveNavItem clamps an out-of-range index and appends unknown keys", () => {
  const layout = { version: 1 as const, primary: ["search"], more: [] };

  expect(moveNavItem(layout, "search", "primary", 99)).toEqual({
    version: 1,
    primary: ["search"],
    more: [],
  });
  expect(moveNavItem(layout, "capabilities", "primary", -1)).toEqual({
    version: 1,
    primary: ["search", "capabilities"],
    more: [],
  });
});

test("moveNavItem never mutates the input layout", () => {
  const layout = { version: 1 as const, primary: ["search"], more: [] };
  moveNavItem(layout, "search", "more");

  expect(layout).toEqual({ version: 1, primary: ["search"], more: [] });
});

test("holds a saved-layout change while a drag is active", () => {
  const committed = { key: "a", primary: ["chats", "search"], more: [] };
  const saved = { key: "b", primary: ["chats", "agents"], more: ["search"] };

  expect(reconcileCommittedOrder({ committed, saved, holding: true })).toEqual({
    state: committed,
    applied: false,
  });
});

test("applies a saved-layout change once the drag is released", () => {
  const committed = { key: "a", primary: ["chats", "search"], more: [] };
  const saved = { key: "b", primary: ["chats", "agents"], more: ["search"] };

  expect(reconcileCommittedOrder({ committed, saved, holding: false })).toEqual(
    { state: saved, applied: true },
  );
});

test("keeps the committed order when the saved layout has not changed", () => {
  const committed = { key: "a", primary: ["chats", "search"], more: [] };
  const saved = { key: "a", primary: ["chats", "agents"], more: ["search"] };

  expect(reconcileCommittedOrder({ committed, saved, holding: false })).toEqual(
    { state: committed, applied: false },
  );
});

test("round-trips a saved layout through the cookie value", () => {
  const layout = {
    version: 1 as const,
    primary: ["chats", "search"],
    more: ["usage"],
  };

  expect(parseNavLayoutCookie(encodeNavLayoutCookie(layout))).toEqual(layout);
});

test("tolerates a missing or malformed nav layout cookie", () => {
  expect(parseNavLayoutCookie(undefined)).toBeUndefined();
  expect(parseNavLayoutCookie("")).toBeUndefined();
  expect(parseNavLayoutCookie("%7Bnot-json")).toBeUndefined();
  // A layout written by a future version (or with a malformed current-version
  // shape) is unreadable, not the shipped menu; the caller keeps it intact.
  expect(
    parseNavLayoutCookie(
      encodeURIComponent(JSON.stringify({ version: 2, primary: [], more: [] })),
    ),
  ).toBeUndefined();
  expect(
    parseNavLayoutCookie(
      encodeURIComponent(
        JSON.stringify({ version: 1, primary: "search", more: [] }),
      ),
    ),
  ).toBeUndefined();
  for (const malformed of [
    { version: 1, primary: [42], more: [] },
    { version: 1, primary: [""], more: [] },
    { version: 1, primary: ["k".repeat(65)], more: [] },
    { version: 1, primary: ["\ud800"], more: [] },
    { version: 1, primary: ["search"], more: ["search"] },
    { version: 1, primary: ["k"], more: [], extra: true },
    {
      version: 1,
      primary: Array.from({ length: 51 }, (_, index) => `k${index}`),
      more: [],
    },
  ]) {
    expect(
      parseNavLayoutCookie(encodeURIComponent(JSON.stringify(malformed))),
    ).toBeUndefined();
  }
});

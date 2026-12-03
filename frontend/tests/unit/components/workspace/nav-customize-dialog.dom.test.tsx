import { closestCenter, type DroppableContainer } from "@dnd-kit/core";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";

const mocks = rs.hoisted(() => ({
  agentsEnabled: { value: true },
  user: { value: null as { permissions: string[] } | null },
  setSettings: rs.fn(),
  // null renders en-US; a test may switch to another locale.
  translations: { value: null as Translations | null },
  settings: {
    value: {
      navLayout: {
        version: 1 as const,
        primary: [
          "search",
          "agents",
          "scheduled-tasks",
          "usage",
          "capabilities",
        ],
        more: [] as string[],
      },
    },
  },
}));

rs.mock("next/navigation", () => ({
  usePathname: () => "/workspace/chats",
}));
rs.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => false }));
rs.mock("@/core/i18n/hooks", () => ({
  useI18n: () => ({ t: mocks.translations.value ?? enUS }),
}));
rs.mock("@/components/workspace/nav-gate", () => ({
  useNavGateContext: () => ({
    user: mocks.user.value,
    staticMode: false,
    agentsEnabled: mocks.agentsEnabled.value,
  }),
}));
rs.mock("@/core/settings/hooks", () => ({
  useLocalSettings: () => [mocks.settings.value, mocks.setSettings],
}));

import {
  buildDragAccessibility,
  collisionGapIndex,
  groupBoundedCollision,
  mergeDescriptionIds,
  NavCustomizeDialog,
  navDragLabel,
} from "@/components/workspace/nav-customize-dialog";
import type { Translations } from "@/core/i18n";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";
import { moveNavItem } from "@/core/settings/nav-layout";

const runsReader = { permissions: ["runs:read"] };

function renderDialog() {
  return render(<NavCustomizeDialog open onOpenChange={() => undefined} />);
}

function group(name: "primary" | "more"): HTMLElement {
  const element = document.querySelector<HTMLElement>(`[data-group="${name}"]`);
  if (!element) throw new Error(`missing ${name} group`);
  return element;
}

beforeEach(() => {
  mocks.agentsEnabled.value = true;
  mocks.user.value = null;
  mocks.translations.value = null;
  mocks.settings.value = {
    navLayout: {
      version: 1,
      primary: ["search", "agents", "scheduled-tasks", "usage", "capabilities"],
      more: [],
    },
  };
});

afterEach(() => {
  cleanup();
  rs.resetAllMocks();
});

test("shows the menu and More groups with new chat locked first", () => {
  renderDialog();

  expect(within(group("primary")).getByText(enUS.sidebar.newChat)).toBeTruthy();
  expect(
    within(group("primary")).getByText(enUS.sidebar.pinnedHint),
  ).toBeTruthy();
  expect(within(group("primary")).getByText(enUS.sidebar.chats)).toBeTruthy();
  expect(
    within(group("more")).getByText(enUS.sidebar.emptyMoreGroup),
  ).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeTruthy();
});

test("only lists entries the current user can see", () => {
  renderDialog();

  expect(within(group("primary")).queryByText(enUS.usage.title)).toBeNull();
  expect(
    screen.queryByRole("button", {
      name: enUS.sidebar.moveToMore(enUS.usage.title),
    }),
  ).toBeNull();
});

test("moves an entry into More and persists the layout", () => {
  mocks.user.value = runsReader;
  renderDialog();

  fireEvent.click(
    screen.getByRole("button", {
      name: enUS.sidebar.moveToMore(enUS.usage.title),
    }),
  );

  expect(mocks.setSettings).toHaveBeenCalledWith("navLayout", {
    version: 1,
    primary: ["search", "chats", "agents", "scheduled-tasks", "capabilities"],
    more: ["usage"],
  });
  expect(within(group("more")).getByText(enUS.usage.title)).toBeTruthy();
  expect(within(group("primary")).queryByText(enUS.usage.title)).toBeNull();
});

test("moves an entry back to the menu at the end and persists", () => {
  mocks.user.value = runsReader;
  mocks.settings.value = {
    navLayout: {
      version: 1,
      primary: ["search", "agents", "scheduled-tasks", "capabilities"],
      more: ["usage"],
    },
  };
  renderDialog();

  fireEvent.click(
    screen.getByRole("button", {
      name: enUS.sidebar.moveToMenu(enUS.usage.title),
    }),
  );

  expect(mocks.setSettings).toHaveBeenCalledWith("navLayout", {
    version: 1,
    primary: [
      "search",
      "chats",
      "agents",
      "scheduled-tasks",
      "capabilities",
      "usage",
    ],
    more: [],
  });
  expect(within(group("primary")).getByText(enUS.usage.title)).toBeTruthy();
});

test("renders entries already stored in More under that group", () => {
  mocks.user.value = runsReader;
  mocks.settings.value = {
    navLayout: {
      version: 1,
      primary: ["agents", "scheduled-tasks", "capabilities"],
      more: ["search", "usage"],
    },
  };
  renderDialog();

  expect(
    within(group("more")).getByText(enUS.workspaceSearch.open),
  ).toBeTruthy();
  expect(within(group("more")).getByText(enUS.usage.title)).toBeTruthy();
  expect(
    within(group("primary")).queryByText(enUS.workspaceSearch.open),
  ).toBeNull();
});

test("keeps a disabled entry visible and movable", () => {
  mocks.agentsEnabled.value = false;
  renderDialog();

  expect(within(group("primary")).getByText(enUS.sidebar.agents)).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: enUS.sidebar.dragToReorder(enUS.sidebar.agents),
    }),
  ).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", {
      name: enUS.sidebar.moveToMore(enUS.sidebar.agents),
    }),
  );

  expect(mocks.setSettings).toHaveBeenCalledWith("navLayout", {
    version: 1,
    primary: ["search", "chats", "scheduled-tasks", "usage", "capabilities"],
    more: ["agents"],
  });
  expect(within(group("more")).getByText(enUS.sidebar.agents)).toBeTruthy();
});

test("greys out a feature-disabled entry and explains it", () => {
  mocks.agentsEnabled.value = false;
  renderDialog();

  const label = within(group("primary")).getByText(enUS.sidebar.agents);
  expect(label.className).toContain("text-muted-foreground/50");
  expect(screen.getByText(enUS.sidebar.featureDisabledTooltip)).toBeTruthy();
  expect(
    screen.getByRole("button", {
      name: enUS.sidebar.dragToReorder(enUS.sidebar.agents),
    }),
  ).toBeTruthy();
  // The grip stays keyboard-draggable while the feature is disabled, so its
  // description lists dnd-kit's keyboard instructions next to the reason.
  // The move button has no drag instructions and keeps only the reason.
  // The grip stays keyboard-draggable while the feature is disabled, so its
  // description keeps the disabled reason. The merge with dnd-kit's own
  // instruction id is covered by `mergeDescriptionIds` below; the test runner
  // loads `@dnd-kit/sortable` against its own copy of `@dnd-kit/core`, so the
  // instruction id is empty here while the browser gets both.
  const gripDescriptions = (
    screen
      .getByRole("button", {
        name: enUS.sidebar.dragToReorder(enUS.sidebar.agents),
      })
      .getAttribute("aria-describedby") ?? ""
  )
    .split(" ")
    .filter(Boolean);
  expect(gripDescriptions).toContain("agents-dialog-disabled-reason");
  for (const id of gripDescriptions) {
    expect(document.getElementById(id)).toBeTruthy();
  }
  expect(
    document.getElementById("agents-dialog-disabled-reason")?.textContent,
  ).toBe(enUS.sidebar.featureDisabledTooltip);
  // The move button has no drag instructions and keeps only the reason.
  expect(
    screen
      .getByRole("button", {
        name: enUS.sidebar.moveToMore(enUS.sidebar.agents),
      })
      .getAttribute("aria-describedby"),
  ).toBe("agents-dialog-disabled-reason");
});

test("merges dnd-kit instructions with the disabled reason", () => {
  expect(
    mergeDescriptionIds("DndDescribedBy-0", "agents-dialog-disabled-reason"),
  ).toBe("DndDescribedBy-0 agents-dialog-disabled-reason");
  expect(mergeDescriptionIds("", "agents-dialog-disabled-reason")).toBe(
    "agents-dialog-disabled-reason",
  );
  expect(mergeDescriptionIds(undefined, undefined)).toBeUndefined();
});

test("renders the drag instructions in the current locale", () => {
  mocks.translations.value = zhCN;
  renderDialog();

  expect(screen.getByText(zhCN.sidebar.dragInstructions)).toBeTruthy();
  expect(screen.queryByText(enUS.sidebar.dragInstructions)).toBeNull();
  expect(
    screen
      .getByRole("button", {
        name: zhCN.sidebar.dragToReorder(zhCN.workspaceSearch.open),
      })
      .getAttribute("aria-roledescription"),
  ).toBe(zhCN.sidebar.dragRoleDescription);
});

test("maps drag ids to the labels the dialog shows", () => {
  expect(navDragLabel(zhCN, "search")).toBe(zhCN.workspaceSearch.open);
  expect(navDragLabel(zhCN, "primary")).toBe(zhCN.sidebar.menuGroup);
  expect(navDragLabel(zhCN, "more")).toBe(zhCN.sidebar.moreGroup);
  expect(navDragLabel(zhCN, "unknown-entry")).toBe("unknown-entry");
});

test("announces entries and groups by the labels the dialog shows", () => {
  const { announcements, screenReaderInstructions } =
    buildDragAccessibility(zhCN);
  type Active = Parameters<typeof announcements.onDragStart>[0]["active"];
  type Over = NonNullable<
    Parameters<typeof announcements.onDragEnd>[0]["over"]
  >;
  const search = { id: "search" } as unknown as Active & Over;
  const menu = { id: "primary" } as unknown as Over;
  const moreRow = {
    id: "usage",
    data: { current: { group: "more" } },
  } as unknown as Over;
  const searchLabel = zhCN.workspaceSearch.open;

  expect(screenReaderInstructions.draggable).toBe(
    zhCN.sidebar.dragInstructions,
  );
  expect(announcements.onDragStart({ active: search })).toBe(
    zhCN.sidebar.dragAnnounceStart(searchLabel),
  );
  expect(announcements.onDragOver({ active: search, over: menu })).toBe(
    zhCN.sidebar.dragAnnounceOver(searchLabel, zhCN.sidebar.menuGroup),
  );
  // Until the row leaves its slot dnd-kit reports it as `over` itself.
  expect(
    announcements.onDragOver({ active: search, over: search }),
  ).toBeUndefined();
  expect(announcements.onDragOver({ active: search, over: null })).toBe(
    zhCN.sidebar.dragAnnounceOver(searchLabel, null),
  );
  expect(announcements.onDragEnd({ active: search, over: search })).toBe(
    zhCN.sidebar.dragAnnounceEndInPlace(searchLabel),
  );
  // A row target names its group, not the neighbouring row the collision
  // picked for the preview.
  expect(announcements.onDragEnd({ active: search, over: moreRow })).toBe(
    zhCN.sidebar.dragAnnounceEnd(searchLabel, zhCN.sidebar.moreGroup),
  );
  expect(announcements.onDragEnd({ active: search, over: menu })).toBe(
    zhCN.sidebar.dragAnnounceEnd(searchLabel, zhCN.sidebar.menuGroup),
  );
  expect(announcements.onDragEnd({ active: search, over: null })).toBe(
    zhCN.sidebar.dragAnnounceEnd(searchLabel, null),
  );
  expect(announcements.onDragCancel({ active: search, over: null })).toBe(
    zhCN.sidebar.dragAnnounceCancel(searchLabel),
  );
});

test("adds a gated entry when the gate resolves after the dialog opens", () => {
  const view = renderDialog();

  expect(within(group("primary")).queryByText(enUS.usage.title)).toBeNull();

  mocks.user.value = runsReader;
  view.rerender(<NavCustomizeDialog open onOpenChange={() => undefined} />);

  expect(within(group("primary")).getByText(enUS.usage.title)).toBeTruthy();
});

test("keeps a hidden entry in the saved layout when moving another row", () => {
  mocks.settings.value = {
    navLayout: {
      version: 1,
      primary: ["usage", "search", "agents", "scheduled-tasks", "capabilities"],
      more: [],
    },
  };
  renderDialog();

  fireEvent.click(
    screen.getByRole("button", {
      name: enUS.sidebar.moveToMore(enUS.sidebar.agents),
    }),
  );

  expect(mocks.setSettings).toHaveBeenCalledWith("navLayout", {
    version: 1,
    primary: ["usage", "search", "chats", "scheduled-tasks", "capabilities"],
    more: ["agents"],
  });
});

type CollisionArgs = Parameters<typeof groupBoundedCollision>[0];

function rect(left: number, top: number, width: number, height: number) {
  return {
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
  };
}

function droppable(id: string, group?: "primary" | "more") {
  return {
    id,
    data: { current: group ? { group } : {} },
  } as unknown as DroppableContainer;
}

// Groups sit one above the other; "chats" is a row in the menu group and
// "usage" a row in More. The rows are 300px wide, so x = 330 is outside both.
function collisionArgs(
  pointerCoordinates: { x: number; y: number } | null,
): CollisionArgs {
  return {
    active: { id: "chats" },
    collisionRect: rect(0, 340, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, 100, 300, 200)],
      ["more", rect(0, 340, 300, 120)],
      ["chats", rect(0, 100, 300, 40)],
      ["usage", rect(0, 340, 300, 40)],
    ]),
    droppableContainers: [
      droppable("primary"),
      droppable("more"),
      droppable("chats", "primary"),
      droppable("usage", "more"),
    ],
    pointerCoordinates,
  } as unknown as CollisionArgs;
}

// More holds two rows from the reviewer's probe: usage 104-144 and agents
// 150-190. The collision rect tracks the pointer (center y 142), so its
// distance to the More center (150) is 8 and to the usage center (124) is 18:
// closestCenter alone would pick the group.
function twoRowCollisionArgs(pointerCoordinates: { x: number; y: number }) {
  return {
    active: { id: "chats" },
    collisionRect: rect(0, 122, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, 0, 300, 80)],
      ["more", rect(0, 100, 300, 100)],
      ["chats", rect(0, 0, 300, 40)],
      ["usage", rect(0, 104, 300, 40)],
      ["agents", rect(0, 150, 300, 40)],
    ]),
    droppableContainers: [
      droppable("primary"),
      droppable("more"),
      droppable("chats", "primary"),
      droppable("usage", "more"),
      droppable("agents", "more"),
    ],
    pointerCoordinates,
  } as unknown as CollisionArgs;
}

test("cancels a pointer release outside both groups", () => {
  expect(groupBoundedCollision(collisionArgs({ x: 330, y: 360 }))).toEqual([]);
});

test("cancels a pointer release above a scrolled dialog's clipped group", () => {
  // The dialog's scrollport starts at y = 52, but the scrolled menu group's
  // measured rect starts at y = -21. The pointer at y = 37 is inside the
  // group's full rect but on the dialog overlay, where the browser clips the
  // group away.
  const scrollport = document.createElement("div");
  scrollport.style.overflowY = "auto";
  scrollport.getBoundingClientRect = () =>
    ({
      left: 0,
      top: 52,
      right: 300,
      bottom: 468,
      width: 300,
      height: 416,
      x: 0,
      y: 52,
      toJSON: () => ({}),
    }) as DOMRect;
  const groupNode = document.createElement("ul");
  scrollport.appendChild(groupNode);
  document.body.appendChild(scrollport);

  const args = {
    active: { id: "capabilities" },
    collisionRect: rect(0, 17, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, -21, 300, 320)],
      ["more", rect(0, 320, 300, 120)],
    ]),
    droppableContainers: [
      {
        id: "primary",
        node: { current: groupNode },
        data: { current: {} },
      },
      droppable("more"),
    ],
    pointerCoordinates: { x: 150, y: 37 },
  } as unknown as CollisionArgs;

  expect(groupBoundedCollision(args)).toEqual([]);

  // A pointer inside the visible scrollport still targets the group.
  args.pointerCoordinates = { x: 150, y: 60 };
  expect(groupBoundedCollision(args).map((c) => c.id)).toEqual(["primary"]);
});

test("keeps keyboard drags on closestCenter", () => {
  const args = collisionArgs(null);
  expect(groupBoundedCollision(args).map((collision) => collision.id)).toEqual(
    closestCenter(args).map((collision) => collision.id),
  );
});

test("targets the row under the pointer", () => {
  const ids = groupBoundedCollision(collisionArgs({ x: 150, y: 120 })).map(
    (collision) => collision.id,
  );

  expect(ids).toEqual(["chats"]);
});

test("prefers the row under the pointer over its enclosing group", () => {
  const ids = groupBoundedCollision(
    twoRowCollisionArgs({ x: 150, y: 142 }),
  ).map((collision) => collision.id);

  expect(ids).toEqual(["usage"]);
});

test("inserts above the first row when the pointer is in the top padding", () => {
  // Inside the More group (starts at 100) but above the first row (104).
  const ids = groupBoundedCollision(
    twoRowCollisionArgs({ x: 150, y: 101 }),
  ).map((collision) => collision.id);

  expect(ids).toEqual(["usage"]);
});

test("appends a cross-group bottom-padding drop through the group", () => {
  // Below the last row's midpoint but still inside the More group. The
  // dragged row lives in the menu, so there is no native preview to align;
  // the group target appends and carries no slot.
  const collisions = groupBoundedCollision(
    twoRowCollisionArgs({ x: 150, y: 195 }),
  );

  expect(collisions.map((collision) => collision.id)).toEqual(["more"]);
  expect(collisionGapIndex(collisions)).toBeUndefined();
});

test("targets an empty group", () => {
  const args = collisionArgs({ x: 150, y: 360 });
  args.droppableContainers = args.droppableContainers.filter(
    (container) => container.id !== "usage",
  );

  expect(groupBoundedCollision(args).map((collision) => collision.id)).toEqual([
    "more",
  ]);
});

// The shipped menu order: search, chats, agents, scheduled-tasks, usage,
// capabilities. Rows are 40px tall with a 6px gap, so the gap between Chats
// (44-84) and Agents (90-130) sits at 84-90.
function menuCollisionArgs(
  activeId: string,
  pointerCoordinates: { x: number; y: number },
) {
  const keys = [
    "search",
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ];
  return {
    active: { id: activeId },
    collisionRect: rect(0, pointerCoordinates.y - 20, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, 0, 300, 280)],
      ["more", rect(0, 300, 300, 60)],
      ...keys.map((key, index) => [key, rect(0, index * 46, 300, 40)] as const),
    ]),
    droppableContainers: [
      droppable("primary"),
      droppable("more"),
      ...keys.map((key) => droppable(key, "primary")),
    ],
    pointerCoordinates,
  } as unknown as CollisionArgs;
}

test("keeps a downward same-group gap drop where the pointer was released", () => {
  // Search dragged into the gap between Chats and Agents: the collision
  // targets the preceding row (chats) so dnd-kit's sortable preview inserts
  // there, and the gap slot excludes Search, which moveNavItem removes
  // before inserting.
  const collisions = groupBoundedCollision(
    menuCollisionArgs("search", { x: 150, y: 87 }),
  );
  expect(collisions.map((collision) => collision.id)).toEqual(["chats"]);

  const index = collisionGapIndex(collisions);
  expect(index).toBe(1);
  const next = moveNavItem(
    {
      version: 1,
      primary: [
        "search",
        "chats",
        "agents",
        "scheduled-tasks",
        "usage",
        "capabilities",
      ],
      more: [],
    },
    "search",
    "primary",
    index,
  );
  expect(next.primary).toEqual([
    "chats",
    "search",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ]);
});

test("keeps an upward same-group gap drop before the following row", () => {
  // Agents dragged into the gap between Search and Chats: the dragged row
  // sits below the gap, so removing it does not shift the slot.
  const collisions = groupBoundedCollision(
    menuCollisionArgs("agents", { x: 150, y: 42 }),
  );
  expect(collisions.map((collision) => collision.id)).toEqual(["chats"]);
  expect(collisionGapIndex(collisions)).toBe(1);
});

test("previews a same-group bottom-padding drop on the last row", () => {
  // Search dragged past the last row's midpoint but still inside the menu
  // group. Naming the group would leave dnd-kit without a sortable index, so
  // the rows would not shift; the last row is the target and the saved slot
  // stays the end.
  const collisions = groupBoundedCollision(
    menuCollisionArgs("search", { x: 150, y: 275 }),
  );
  expect(collisions.map((collision) => collision.id)).toEqual(["capabilities"]);
  expect(collisionGapIndex(collisions)).toBe(5);

  const next = moveNavItem(
    {
      version: 1,
      primary: [
        "search",
        "chats",
        "agents",
        "scheduled-tasks",
        "usage",
        "capabilities",
      ],
      more: [],
    },
    "search",
    "primary",
    collisionGapIndex(collisions),
  );
  expect(next.primary).toEqual([
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
    "search",
  ]);
});

test("carries no gap slot for a drop directly on a row", () => {
  const collisions = groupBoundedCollision(
    menuCollisionArgs("search", { x: 150, y: 110 }),
  );
  expect(collisions.map((collision) => collision.id)).toEqual(["agents"]);
  expect(collisionGapIndex(collisions)).toBeUndefined();
});

test("resolves a cross-group gap slot excluding the dragged row", () => {
  // Chats (menu) dragged into the gap between usage (304-344) and
  // capabilities (350-390) inside More.
  const args = {
    active: { id: "chats" },
    collisionRect: rect(0, 327, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, 0, 300, 140)],
      ["more", rect(0, 300, 300, 100)],
      ["chats", rect(0, 44, 300, 40)],
      ["usage", rect(0, 304, 300, 40)],
      ["capabilities", rect(0, 350, 300, 40)],
    ]),
    droppableContainers: [
      droppable("primary"),
      droppable("more"),
      droppable("chats", "primary"),
      droppable("usage", "more"),
      droppable("capabilities", "more"),
    ],
    pointerCoordinates: { x: 150, y: 347 },
  } as unknown as CollisionArgs;

  const collisions = groupBoundedCollision(args);
  expect(collisions.map((collision) => collision.id)).toEqual(["capabilities"]);
  expect(collisionGapIndex(collisions)).toBe(1);
});

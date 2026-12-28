import { KeyboardCode } from "@dnd-kit/core";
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
  groupBoundedCollision,
  NavCustomizeDialog,
  verticalSortableKeyboardCoordinates,
} from "@/components/workspace/nav-customize-dialog";
import type { Translations } from "@/core/i18n";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";

import {
  type CollisionArgs,
  droppable,
  keyboardArgs,
  rect,
} from "./nav-customize-dialog.collision-helpers";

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
  // description keeps the disabled reason. The merge with dnd-kit's own
  // instruction id is covered by `mergeDescriptionIds` in the node suite; the
  // test runner loads `@dnd-kit/sortable` against its own copy of
  // `@dnd-kit/core`, so the instruction id is empty here while the browser
  // gets both.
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

  try {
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
  } finally {
    // The document is shared by every test in this file, so the synthetic
    // scrollport must not survive into the next one.
    scrollport.remove();
  }
});

test("omits populated group containers on ArrowUp and ArrowDown while keeping empty groups", () => {
  const key = (code: string) =>
    ({ code, preventDefault: rs.fn() }) as unknown as KeyboardEvent;

  // ArrowUp on the first row of a populated primary group must not jump onto
  // `primary`'s padding above New chat.
  expect(
    verticalSortableKeyboardCoordinates(
      key(KeyboardCode.Up),
      keyboardArgs({
        activeId: "search",
        primaryRows: ["search", "chats"],
        moreRows: [],
      }),
    ),
  ).toBeUndefined();

  // ArrowDown from the last row of primary lands on an empty More group.
  expect(
    verticalSortableKeyboardCoordinates(
      key(KeyboardCode.Down),
      keyboardArgs({
        activeId: "chats",
        primaryRows: ["search", "chats"],
        moreRows: [],
      }),
    ),
  ).toEqual({ x: 401, y: 282 });

  // ArrowDown into a populated More group lands directly on its first row
  // instead of stopping 4px early on the group's padding.
  expect(
    verticalSortableKeyboardCoordinates(
      key(KeyboardCode.Down),
      keyboardArgs({
        activeId: "chats",
        primaryRows: ["search", "chats"],
        moreRows: ["usage", "agents"],
      }),
    ),
  ).toEqual({ x: 405, y: 286 });

  // ArrowUp from the first row of More lands on an empty primary group.
  expect(
    verticalSortableKeyboardCoordinates(
      key(KeyboardCode.Up),
      keyboardArgs({
        activeId: "usage",
        primaryRows: [],
        moreRows: ["usage"],
      }),
    ),
  ).toEqual({ x: 401, y: 100 });
});

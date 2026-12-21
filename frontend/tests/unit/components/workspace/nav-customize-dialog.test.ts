import { closestCenter, KeyboardCode } from "@dnd-kit/core";
import { expect, rs, test } from "@rstest/core";

import {
  buildDragAccessibility,
  collisionGapIndex,
  groupBoundedCollision,
  mergeDescriptionIds,
  navDragLabel,
  restrictToVerticalAxis,
  verticalSortableKeyboardCoordinates,
} from "@/components/workspace/nav-customize-dialog";
import { zhCN } from "@/core/i18n/locales/zh-CN";
import { moveNavItem } from "@/core/settings/nav-layout";

import {
  collisionArgs,
  droppable,
  keyboardArgs,
  menuCollisionArgs,
  rect,
  twoRowCollisionArgs,
} from "./nav-customize-dialog.collision-helpers";

test("merges dnd-kit instructions with the disabled reason", () => {
  expect(
    mergeDescriptionIds("DndDescribedBy-0", "agents-dialog-disabled-reason"),
  ).toBe("DndDescribedBy-0 agents-dialog-disabled-reason");
  expect(mergeDescriptionIds("", "agents-dialog-disabled-reason")).toBe(
    "agents-dialog-disabled-reason",
  );
  expect(mergeDescriptionIds(undefined, undefined)).toBeUndefined();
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

test("cancels a pointer release outside both groups", () => {
  expect(groupBoundedCollision(collisionArgs({ x: 330, y: 360 }))).toEqual([]);
});

test("keeps keyboard drags on closestCenter", () => {
  const args = collisionArgs(null);
  expect(groupBoundedCollision(args).map((collision) => collision.id)).toEqual(
    closestCenter(args).map((collision) => collision.id),
  );
});

test("prefers a tied keyboard row over its enclosing group", () => {
  // More holds three rows from the reviewer's probe: usage 100-140, agents
  // 146-186 and search 192-232. The group's center (166) is the agents row's
  // center, so closestCenter ties them and sorts the group first; the row
  // win keeps the arrow key's slot instead of appending to More.
  const args = {
    active: { id: "chats" },
    collisionRect: rect(0, 146, 300, 40),
    droppableRects: new Map([
      ["primary", rect(0, 0, 300, 80)],
      ["more", rect(0, 100, 300, 132)],
      ["usage", rect(0, 100, 300, 40)],
      ["agents", rect(0, 146, 300, 40)],
      ["search", rect(0, 192, 300, 40)],
    ]),
    droppableContainers: [
      droppable("primary"),
      droppable("more"),
      droppable("usage", "more"),
      droppable("agents", "more"),
      droppable("search", "more"),
    ],
    pointerCoordinates: null,
  } as Parameters<typeof groupBoundedCollision>[0];

  const ids = groupBoundedCollision(args).map((collision) => collision.id);
  expect(ids.slice(0, 2)).toEqual(["agents", "more"]);
});

test("keeps an empty group as a keyboard target", () => {
  const args = collisionArgs(null);
  args.droppableContainers = args.droppableContainers.filter(
    (container) => container.id !== "usage",
  );

  expect(groupBoundedCollision(args).map((collision) => collision.id)[0]).toBe(
    "more",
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
  } as Parameters<typeof groupBoundedCollision>[0];

  const collisions = groupBoundedCollision(args);
  expect(collisions.map((collision) => collision.id)).toEqual(["capabilities"]);
  expect(collisionGapIndex(collisions)).toBe(1);
});

function keyEvent(code: string) {
  const preventDefault = rs.fn();
  return {
    event: { code, preventDefault } as unknown as KeyboardEvent,
    preventDefault,
  };
}

test("ignores ArrowLeft and ArrowRight even when padded groups sit to the left", () => {
  const primaryRows = [
    "search",
    "chats",
    "agents",
    "scheduled-tasks",
    "usage",
    "capabilities",
  ];
  for (const activeId of ["chats", "usage"]) {
    for (const code of [KeyboardCode.Left, KeyboardCode.Right]) {
      const { event, preventDefault } = keyEvent(code);
      const next = verticalSortableKeyboardCoordinates(
        event,
        keyboardArgs({ activeId, primaryRows, moreRows: [] }),
      );
      expect(next).toBeUndefined();
      expect(preventDefault).toHaveBeenCalledTimes(1);
    }
  }
});

test("restricts dragged row transforms to the vertical axis", () => {
  const result = restrictToVerticalAxis({
    transform: { x: 120, y: 48, scaleX: 1, scaleY: 1 },
  } as Parameters<typeof restrictToVerticalAxis>[0]);
  expect(result).toEqual({ x: 0, y: 48, scaleX: 1, scaleY: 1 });
});

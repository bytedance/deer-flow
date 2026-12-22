import type {
  CollisionDetection,
  DroppableContainer,
  KeyboardCoordinateGetter,
} from "@dnd-kit/core";

// The dialog's collision function takes dnd-kit's collision-detection args;
// the tests build the same shape by hand instead of mounting a drag.
export type CollisionArgs = Parameters<CollisionDetection>[0];

export function rect(left: number, top: number, width: number, height: number) {
  return {
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
  };
}

export function droppable(id: string, group?: "primary" | "more") {
  return {
    id,
    data: { current: group ? { group } : {} },
  } as unknown as DroppableContainer;
}

// Groups sit one above the other; "chats" is a row in the menu group and
// "usage" a row in More. The rows are 300px wide, so x = 330 is outside both.
export function collisionArgs(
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
export function twoRowCollisionArgs(pointerCoordinates: {
  x: number;
  y: number;
}) {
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

// The shipped menu order: search, chats, agents, scheduled-tasks, usage,
// capabilities. Rows are 40px tall with a 6px gap, so the gap between Chats
// (44-84) and Agents (90-130) sits at 84-90.
export function menuCollisionArgs(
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

export type CoordinateGetterArgs = Parameters<KeyboardCoordinateGetter>[1];

// Matches the dialog's 4px group padding (`p-1`): each group container sits
// 4px left of its rows (`401` vs `405`), and `primary` starts above the locked
// New chat row (`top: 100` vs first configurable row at `top: 150`).
export function keyboardArgs(options: {
  activeId: string;
  primaryRows: string[];
  moreRows: string[];
}): CoordinateGetterArgs {
  const rects = new Map<string, ReturnType<typeof rect>>();
  const containers = new Map<string, DroppableContainer>();
  const addContainer = (
    id: string,
    box: ReturnType<typeof rect>,
    group?: "primary" | "more",
    index?: number,
  ) => {
    rects.set(id, box);
    containers.set(id, {
      id,
      disabled: false,
      node: {
        current:
          typeof document !== "undefined" ? document.createElement("div") : {},
      },
      data: {
        current: group
          ? { group, sortable: { containerId: group, index: index ?? 0 } }
          : {},
      },
    } as unknown as DroppableContainer);
  };

  const primaryHeight = Math.max(48, 50 + options.primaryRows.length * 46);
  addContainer("primary", rect(401, 100, 308, primaryHeight));
  options.primaryRows.forEach((key, index) => {
    addContainer(key, rect(405, 150 + index * 46, 300, 40), "primary", index);
  });

  const moreTop = 100 + primaryHeight + 40;
  const moreHeight = Math.max(48, 8 + options.moreRows.length * 46);
  addContainer("more", rect(401, moreTop, 308, moreHeight));
  options.moreRows.forEach((key, index) => {
    addContainer(
      key,
      rect(405, moreTop + 4 + index * 46, 300, 40),
      "more",
      index,
    );
  });

  const activeRect = rects.get(options.activeId)!;
  const droppableContainers = Object.assign(containers, {
    getEnabled: () => Array.from(containers.values()),
  });

  return {
    active: options.activeId,
    currentCoordinates: { x: activeRect.left, y: activeRect.top },
    context: {
      active: { id: options.activeId },
      collisionRect: activeRect,
      droppableRects: rects,
      droppableContainers,
      over: { id: options.activeId },
      scrollableAncestors: [],
    },
  } as unknown as CoordinateGetterArgs;
}

import type { CollisionDetection, DroppableContainer } from "@dnd-kit/core";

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

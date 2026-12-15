"use client";

import {
  closestCenter,
  DndContext,
  KeyboardCode,
  KeyboardSensor,
  PointerSensor,
  useDndContext,
  useDroppable,
  useSensor,
  useSensors,
  type Announcements,
  type ClientRect,
  type Collision,
  type CollisionDescriptor,
  type CollisionDetection,
  type DragEndEvent,
  type DragOverEvent,
  type DragStartEvent,
  type KeyboardCoordinateGetter,
  type Modifier,
  type Over,
  type ScreenReaderInstructions,
  type UniqueIdentifier,
} from "@dnd-kit/core";
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  ArrowLeftIcon,
  ArrowRightIcon,
  GripVerticalIcon,
  LockIcon,
} from "lucide-react";
import {
  type ComponentProps,
  type RefObject,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useNavGateContext } from "@/components/workspace/nav-gate";
import type { Translations } from "@/core/i18n";
import { useI18n } from "@/core/i18n/hooks";
import { useLocalSettings } from "@/core/settings/hooks";
import {
  mergeNavLayout,
  moveNavItem,
  reconcileCommittedOrder,
  resolveNavLayout,
  type CommittedNavOrder,
  type NavGroup,
} from "@/core/settings/nav-layout";
import { cn } from "@/lib/utils";

import { NAV_ITEMS, type NavItemDefinition } from "./nav-registry";

const NAV_ITEMS_BY_KEY = new Map(NAV_ITEMS.map((item) => [item.key, item]));

/** The group an over target belongs to, whether it is a row or the group. */
function navDragGroup(over: Over | null | undefined): NavGroup | undefined {
  if (!over) return undefined;
  const overId = String(over.id);
  if (overId === "primary" || overId === "more") return overId;
  return over.data.current?.group as NavGroup | undefined;
}

/** An id as the dialog renders it: an entry label or a group heading. */
export function navDragLabel(
  t: Translations,
  id: UniqueIdentifier | null | undefined,
): string {
  const key = String(id ?? "");
  if (key === "primary") return t.sidebar.menuGroup;
  if (key === "more") return t.sidebar.moreGroup;
  return NAV_ITEMS_BY_KEY.get(key)?.label(t) ?? key;
}

function pointInRect(
  point: { x: number; y: number },
  rect: { left: number; right: number; top: number; bottom: number },
): boolean {
  return (
    point.x >= rect.left &&
    point.x <= rect.right &&
    point.y >= rect.top &&
    point.y <= rect.bottom
  );
}

function intersectRects(
  a: { left: number; right: number; top: number; bottom: number },
  b: { left: number; right: number; top: number; bottom: number },
): { left: number; right: number; top: number; bottom: number } | null {
  const left = Math.max(a.left, b.left);
  const right = Math.min(a.right, b.right);
  const top = Math.max(a.top, b.top);
  const bottom = Math.min(a.bottom, b.bottom);
  if (left >= right || top >= bottom) return null;
  return { left, right, top, bottom };
}

// The dialog scrolls when the groups overflow its height cap. A group's
// measured rect extends beyond the scrollport after a scroll: its top can
// be above the dialog while the browser paints the overlay there. Clip the
// group bounds to the nearest scrollable ancestor's visible rect before
// accepting the pointer, so a release on the clipped part cancels the drag
// like any other release outside the groups. Without a scrollable ancestor
// the full rect is used unchanged.
function visibleGroupRect(
  node: HTMLElement | null | undefined,
  rect: ClientRect,
): { left: number; right: number; top: number; bottom: number } | null {
  let parent = node?.parentElement ?? null;
  while (parent) {
    const style = getComputedStyle(parent);
    if (/(auto|scroll|hidden|clip)/.test(style.overflowY)) {
      return intersectRects(rect, parent.getBoundingClientRect());
    }
    parent = parent.parentElement;
  }
  return rect;
}

// Pointer drops only count inside the two group lists. closestCenter on its
// own always returns the nearest measured droppable, so releasing on the
// dialog backdrop would still target a row and save the move. Inside a group
// the row under the pointer wins over the enclosing group: the group's center
// can be nearer than a row's center near the row's far edge. Space between
// rows maps to the insertion position the pointer's height implies, so a drop
// in the padding (or on the locked New chat row) lands next to the pointer
// instead of at the end. Past the last row a same-group drop names the last
// row so the native preview shifts the siblings, and a cross-group drop keeps
// the group target, which appends; an empty group has no row to name and also
// keeps the group. Keyboard drags carry no pointer coordinates; they keep the
// full closestCenter so the arrow keys can still cross groups, but a row that
// ties with its enclosing group wins so the arrow key's slot is saved.
//
// A gap hit carries `gapIndex` in the collision data: the slot the pointer's
// height implies, already excluding the dragged row. The row id alone cannot
// express it, because a same-group drop must insert after the dragged row is
// removed, and the following row's index shifts down by one when the drag
// moves downward. The events expose the collision list, so the handlers read
// the slot from there instead of recomputing the row's index. A downward
// same-group gap names the preceding row as the collision target: dnd-kit's
// native sortable preview inserts against that id, so the preview moves the
// rows the same way the saved slot does instead of showing the entry after
// the following row and then jumping back on drop.
export type NavCollision = Collision & { data?: { gapIndex?: number } };

// Keyboard drags have no pointer, so dnd-kit's closestCenter picks the
// droppable whose center is nearest the lifted row. A group with an odd row
// count has the same center as its middle row, so the row and its enclosing
// group tie and the group can sort first; dropping on the group appends,
// which moves the row one slot past where the keyboard put it. Prefer the row
// on a tie. A group that is strictly nearest (below the last row) or has no
// rows to tie with (an emptied list) keeps the group target, so those
// keyboard drops still append.
function closestCenterPreferTiedRow(
  args: Parameters<CollisionDetection>[0],
): Collision[] {
  const collisions = closestCenter(args);
  const first = collisions[0] as CollisionDescriptor | undefined;
  if (!first) return collisions;
  const groupId = String(first.id);
  if (groupId !== "primary" && groupId !== "more") return collisions;
  const tiedRow = collisions.find((collision) => {
    const candidate = collision as CollisionDescriptor;
    const group = candidate.data.droppableContainer.data.current?.group;
    return group === groupId && candidate.data.value <= first.data.value + 0.5;
  });
  if (!tiedRow) return collisions;
  return [tiedRow, ...collisions.filter((collision) => collision !== tiedRow)];
}

export const groupBoundedCollision: CollisionDetection = (args) => {
  const pointer = args.pointerCoordinates;
  if (!pointer) return closestCenterPreferTiedRow(args);
  const group = (["primary", "more"] as const).find((id) => {
    const rect = args.droppableRects.get(id);
    if (!rect) return false;
    const container = args.droppableContainers.find((c) => c.id === id);
    const visible = visibleGroupRect(container?.node?.current, rect);
    return visible != null && pointInRect(pointer, visible);
  });
  if (!group) return [];
  const rows: { id: UniqueIdentifier; rect: ClientRect }[] = [];
  for (const container of args.droppableContainers) {
    if (container.data.current?.group !== group) continue;
    const rect = args.droppableRects.get(container.id);
    if (rect) rows.push({ id: container.id, rect });
  }
  rows.sort((a, b) => a.rect.top - b.rect.top);
  const containing = rows.find((row) => pointInRect(pointer, row.rect));
  if (containing) return [{ id: containing.id }];
  // The first row whose midpoint is below the pointer receives the drop.
  // Past the last midpoint, or with no rows at all, the group appends.
  const index = rows.filter(
    (row) => (row.rect.top + row.rect.bottom) / 2 < pointer.y,
  ).length;
  const activeIndex = rows.findIndex((row) => row.id === args.active.id);
  const next = rows[index];
  if (!next) {
    // Bottom padding. Naming the last row gives dnd-kit a sortable index to
    // preview, which appends visually too; the saved slot stays at the end.
    // A cross-group drop has no native preview to align, and an empty group
    // has no row to name, so both keep the group target.
    const last = rows[rows.length - 1];
    if (activeIndex === -1 || !last) return [{ id: group }];
    return [{ id: last.id, data: { gapIndex: rows.length - 1 } }];
  }
  const downward = activeIndex !== -1 && activeIndex < index;
  const gapIndex = downward ? index - 1 : index;
  // `downward` implies index >= 1, so the preceding row exists.
  const target = (downward ? rows[index - 1] : next) ?? next;
  return [{ id: target.id, data: { gapIndex } }];
};

/** Locks dragged rows to the vertical axis in this single-column list. */
export const restrictToVerticalAxis: Modifier = ({ transform }) => ({
  ...transform,
  x: 0,
});

const DRAG_MODIFIERS: Modifier[] = [restrictToVerticalAxis];

/**
 * Keyboard coordinate getter for this single-column vertical list.
 *
 * `sortableKeyboardCoordinates` treats the padded group `<ul>` containers
 * (whose left edge sits 4px left of every row) as valid ArrowLeft targets and
 * jumps to a container's top, moving rows across unrelated positions. Restrict
 * keyboard movement to Up/Down, and omit a group container while it has rows so
 * ArrowUp from the first row cannot jump onto the group's padding above New
 * chat (and ArrowDown into a populated More group lands directly on its first
 * row). An empty group keeps its container target so keyboard users can still
 * move entries into it.
 */
const HORIZONTAL_KEYS = new Set<string>([
  KeyboardCode.Left,
  KeyboardCode.Right,
]);
const VERTICAL_KEYS = new Set<string>([KeyboardCode.Up, KeyboardCode.Down]);

export const verticalSortableKeyboardCoordinates: KeyboardCoordinateGetter = (
  event,
  args,
) => {
  if (HORIZONTAL_KEYS.has(event.code)) {
    event.preventDefault();
    return undefined;
  }
  if (!VERTICAL_KEYS.has(event.code)) {
    return undefined;
  }
  const { droppableContainers } = args.context;
  const enabled = droppableContainers.getEnabled();
  const populatedGroups = new Set<string>();
  for (const container of enabled) {
    const group = container.data.current?.group;
    if (group === "primary" || group === "more") {
      populatedGroups.add(group);
    }
  }
  const filteredContainers = new Proxy(droppableContainers, {
    get(target, prop) {
      if (prop === "getEnabled") {
        return () =>
          enabled.filter(
            (container) => !populatedGroups.has(String(container.id)),
          );
      }
      const value: unknown = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
  return sortableKeyboardCoordinates(event, {
    ...args,
    context: {
      ...args.context,
      droppableContainers: filteredContainers,
    },
  });
};

/**
 * Joins the ids an element points at with `aria-describedby`, dropping empty
 * entries so a caller without one does not render an empty attribute.
 */
export function mergeDescriptionIds(
  ...ids: (string | null | undefined)[]
): string | undefined {
  return ids.filter(Boolean).join(" ") || undefined;
}

/** The gap slot a collision carries, if it came from a pointer gap hit. */
export function collisionGapIndex(
  collisions: Collision[] | null | undefined,
): number | undefined {
  const first = collisions?.[0] as NavCollision | undefined;
  const gapIndex = first?.data?.gapIndex;
  return typeof gapIndex === "number" ? gapIndex : undefined;
}

/**
 * dnd-kit's default instructions and announcements name items by their DOM id
 * ("Draggable item search was moved over droppable area primary."), so they
 * stay in English and expose internal keys. Build both from the dialog's own
 * labels so the live region follows the locale and reads like the headings.
 */
export function buildDragAccessibility(t: Translations): {
  screenReaderInstructions: ScreenReaderInstructions;
  announcements: Announcements;
} {
  const labelForId = (id: UniqueIdentifier | null | undefined) =>
    navDragLabel(t, id);
  const groupLabelFor = (over: Over | null): string | null => {
    const group = navDragGroup(over);
    if (group === "primary") return t.sidebar.menuGroup;
    if (group === "more") return t.sidebar.moreGroup;
    return over ? labelForId(over.id) : null;
  };
  return {
    screenReaderInstructions: { draggable: t.sidebar.dragInstructions },
    announcements: {
      onDragStart: ({ active }) =>
        t.sidebar.dragAnnounceStart(labelForId(active.id)),
      onDragOver: ({ active, over }) => {
        // Until the dragged row leaves its slot dnd-kit reports the row
        // itself as `over`, which would read "Moved Search over Search".
        if (over?.id === active.id) return undefined;
        return t.sidebar.dragAnnounceOver(
          labelForId(active.id),
          over ? labelForId(over.id) : null,
        );
      },
      onDragEnd: ({ active, over }) => {
        if (over?.id === active.id) {
          return t.sidebar.dragAnnounceEndInPlace(labelForId(active.id));
        }
        // A gap hit targets a neighbouring row for the preview, while
        // handleDragEnd saves the gap slot; announce the destination group
        // rather than claiming a row that may be one slot away.
        return t.sidebar.dragAnnounceEnd(
          labelForId(active.id),
          groupLabelFor(over),
        );
      },
      onDragCancel: ({ active }) =>
        t.sidebar.dragAnnounceCancel(labelForId(active.id)),
    },
  };
}

function SortableRow({
  item,
  group,
  disabled,
  disabledReason,
  indicator,
  onMove,
}: {
  item: NavItemDefinition;
  group: NavGroup;
  disabled: boolean;
  disabledReason: string;
  indicator: boolean;
  onMove: () => void;
}) {
  const { t } = useI18n();
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({
    id: item.key,
    data: { group },
    // The default role description is the English word "sortable"; localize
    // it like the grip label and the keyboard instructions.
    attributes: { roleDescription: t.sidebar.dragRoleDescription },
  });
  const Icon = item.icon;
  const label = item.label(t);
  const moveLabel =
    group === "primary"
      ? t.sidebar.moveToMore(label)
      : t.sidebar.moveToMenu(label);
  // A disabled feature is still movable, so only the label is greyed and
  // explained; the drag handle and the move button stay operative.
  const description = (
    <>
      <Icon
        className={cn(
          "size-4 shrink-0",
          disabled ? "text-muted-foreground/50" : "text-muted-foreground",
        )}
      />
      <span
        className={cn(
          "flex-1 truncate text-sm",
          disabled && "text-muted-foreground/50",
        )}
      >
        {label}
      </span>
    </>
  );

  return (
    <li
      ref={setNodeRef}
      style={{
        transform: CSS.Transform.toString(transform),
        transition,
      }}
      className={cn(
        "bg-background flex items-center gap-2 rounded-md border px-2 py-1.5",
        isDragging && "z-10 opacity-70 shadow-md",
        indicator && "shadow-[inset_0_2px_0_var(--primary)]",
      )}
    >
      <button
        type="button"
        className="text-muted-foreground cursor-grab touch-none"
        aria-label={t.sidebar.dragToReorder(label)}
        {...attributes}
        {...listeners}
        // The grip stays draggable while the feature is disabled, so keep
        // dnd-kit's keyboard instructions next to the disabled reason instead
        // of replacing them.
        aria-describedby={mergeDescriptionIds(
          attributes["aria-describedby"],
          disabled ? `${item.key}-dialog-disabled-reason` : undefined,
        )}
      >
        <GripVerticalIcon className="size-4" />
      </button>
      {disabled ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <div
              className="flex min-w-0 flex-1 cursor-help items-center gap-2"
              aria-label={label}
              aria-describedby={`${item.key}-dialog-disabled-reason`}
            >
              {description}
            </div>
          </TooltipTrigger>
          <TooltipContent side="top">{disabledReason}</TooltipContent>
        </Tooltip>
      ) : (
        <div className="flex min-w-0 flex-1 items-center gap-2">
          {description}
        </div>
      )}
      {disabled && (
        <span id={`${item.key}-dialog-disabled-reason`} className="sr-only">
          {disabledReason}
        </span>
      )}
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={moveLabel}
            aria-describedby={
              disabled ? `${item.key}-dialog-disabled-reason` : undefined
            }
            data-nav-move={item.key}
            onClick={onMove}
          >
            {group === "primary" ? <ArrowRightIcon /> : <ArrowLeftIcon />}
          </Button>
        </TooltipTrigger>
        <TooltipContent side="left">{moveLabel}</TooltipContent>
      </Tooltip>
    </li>
  );
}

function LockedRow({ item }: { item: NavItemDefinition }) {
  const { t } = useI18n();
  const Icon = item.icon;
  return (
    <li className="text-muted-foreground flex items-center gap-2 rounded-md border border-dashed px-2 py-1.5">
      <LockIcon className="size-4 shrink-0" aria-hidden />
      <Icon className="size-4 shrink-0" />
      <span className="shrink-0 text-sm">{item.label(t)}</span>
      {item.fixedPosition === "first" && (
        <span className="min-w-0 flex-1 text-right text-xs">
          {t.sidebar.pinnedHint}
        </span>
      )}
    </li>
  );
}

function GroupList({
  group,
  ids,
  indicatorAtEnd,
  children,
}: {
  group: NavGroup;
  ids: string[];
  indicatorAtEnd: boolean;
  children: React.ReactNode;
}) {
  const { setNodeRef, isOver } = useDroppable({ id: group });
  return (
    <ul
      ref={setNodeRef}
      data-group={group}
      className={cn(
        "flex min-h-10 flex-col gap-1.5 rounded-md p-1",
        isOver && "bg-accent/60",
        indicatorAtEnd && "shadow-[inset_0_-2px_0_var(--primary)]",
      )}
    >
      <SortableContext items={ids} strategy={verticalListSortingStrategy}>
        {children}
      </SortableContext>
    </ul>
  );
}

// The dialog fades and zooms in for 200ms. dnd-kit measures the droppables
// when a drag starts, and a CSS transform does not notify its resize
// observer, so a drag begun during the open animation keeps the mid-animation
// rects and a release can be judged against the wrong group bounds. Re-measure
// once the open animation finishes so the rest of that drag compares against
// the settled layout.
function MeasureDroppablesAfterOpenAnimation({
  contentRef,
}: {
  contentRef: RefObject<HTMLDivElement | null>;
}) {
  // Keep the context object together: destructuring the method and calling it
  // later would detach it from the store it belongs to.
  const dnd = useDndContext();
  useEffect(() => {
    const content = contentRef.current;
    if (!content) return;
    const handleAnimationEnd = (event: AnimationEvent) => {
      if (event.target !== content) return;
      dnd.measureDroppableContainers(
        Array.from(dnd.droppableContainers.keys()),
      );
    };
    content.addEventListener("animationend", handleAnimationEnd);
    return () => {
      content.removeEventListener("animationend", handleAnimationEnd);
    };
  }, [contentRef, dnd]);
  return null;
}

function CustomizeDialogBody({
  onCloseAutoFocus,
}: {
  onCloseAutoFocus?: ComponentProps<typeof DialogContent>["onCloseAutoFocus"];
}) {
  const { t } = useI18n();
  const gate = useNavGateContext();
  const [settings, setSettings] = useLocalSettings();

  const resolved = resolveNavLayout(NAV_ITEMS, settings.navLayout, gate);
  // Disabled entries are still configurable: the user may want to place a
  // feature before it is turned on. Only fixed entries (New chat) are locked.
  const isSortable = (item: NavItemDefinition) => item.configurable;
  const lockedRows = resolved.primary.filter((item) => !isSortable(item));
  const basePrimary = resolved.primary
    .filter(isSortable)
    .map((item) => item.key);
  const baseMore = resolved.more.filter(isSortable).map((item) => item.key);

  // Committed order inside the dialog. It starts from the saved layout and
  // follows it when the gate or another tab changes it, but a local move must
  // render before the settings write comes back.
  const [lists, setLists] = useState({
    primary: basePrimary,
    more: baseMore,
  });
  const listsRef = useRef(lists);
  const dragStartRef = useRef<{
    activeId: string;
    sourceGroup: NavGroup;
  } | null>(null);
  const baseKey = `${basePrimary.join("\u0000")}\u0001${baseMore.join("\u0000")}`;
  const lastBaseKeyRef = useRef(baseKey);
  const latestBaseRef = useRef<CommittedNavOrder>({
    key: baseKey,
    primary: basePrimary,
    more: baseMore,
  });
  const applyLists = (next: { primary: string[]; more: string[] }) => {
    listsRef.current = next;
    setLists(next);
  };
  useEffect(() => {
    const saved: CommittedNavOrder = {
      key: baseKey,
      primary: basePrimary,
      more: baseMore,
    };
    latestBaseRef.current = saved;
    const next = reconcileCommittedOrder({
      committed: { key: lastBaseKeyRef.current, ...listsRef.current },
      saved,
      holding: dragStartRef.current !== null,
    });
    lastBaseKeyRef.current = next.state.key;
    if (next.applied) {
      applyLists({ primary: next.state.primary, more: next.state.more });
    }
  });

  // An arrow-button move unmounts the row from one group and mounts it in the
  // other, so the browser drops focus and the dialog container takes it back.
  // Restore focus to the moved row's button once it has rendered.
  const pendingFocusRef = useRef<string | null>(null);
  useEffect(() => {
    const key = pendingFocusRef.current;
    if (!key) return;
    pendingFocusRef.current = null;
    document.querySelector<HTMLElement>(`[data-nav-move="${key}"]`)?.focus();
  });

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor, {
      coordinateGetter: verticalSortableKeyboardCoordinates,
    }),
  );

  // The live region names entries and groups the way the dialog renders them
  // instead of announcing ids such as "search" and "primary". `t` is stable
  // per locale, so the announcements identity stays put across drop-indicator
  // renders.
  const dragAccessibility = useMemo(() => buildDragAccessibility(t), [t]);

  const save = (primary: string[], more: string[]) => {
    setSettings("navLayout", mergeNavLayout(settings.navLayout, primary, more));
  };

  const move = (key: string, target: NavGroup) => {
    const current = listsRef.current;
    const next = moveNavItem(
      { version: 1, primary: current.primary, more: current.more },
      key,
      target,
    );
    pendingFocusRef.current = key;
    applyLists(next);
    save(next.primary, next.more);
  };

  // A drag never reorders the committed lists; it only moves a drop indicator
  // in the target group. The saved order is the position under that indicator.
  const [dropTarget, setDropTarget] = useState<{
    group: NavGroup;
    index: number;
  } | null>(null);
  const dropTargetRef = useRef<typeof dropTarget>(null);

  const applyDropTarget = (next: typeof dropTarget) => {
    dropTargetRef.current = next;
    setDropTarget(next);
  };

  const clearDrag = () => {
    dragStartRef.current = null;
    applyDropTarget(null);
  };

  const applyPendingBase = (): boolean => {
    const pending = reconcileCommittedOrder({
      committed: { key: lastBaseKeyRef.current, ...listsRef.current },
      saved: latestBaseRef.current,
      holding: false,
    });
    if (!pending.applied) return false;
    lastBaseKeyRef.current = pending.state.key;
    applyLists({
      primary: pending.state.primary,
      more: pending.state.more,
    });
    return true;
  };

  const handleDragStart = ({ active }: DragStartEvent) => {
    const activeId = String(active.id);
    const current = listsRef.current;
    const sourceGroup = current.primary.includes(activeId)
      ? "primary"
      : current.more.includes(activeId)
        ? "more"
        : undefined;
    if (!sourceGroup) return;
    dragStartRef.current = { activeId, sourceGroup };
    applyDropTarget(null);
  };

  const handleDragOver = ({ over, collisions }: DragOverEvent) => {
    const start = dragStartRef.current;
    if (!start) return;
    if (!over) {
      applyDropTarget(null);
      return;
    }
    const target = navDragGroup(over);
    // Same-group dragging keeps the native sortable transform; only a
    // cross-group drag needs a drop indicator of its own. Leaving both groups
    // clears the indicator, and the drop is discarded on release.
    if (!target || target === start.sourceGroup) {
      applyDropTarget(null);
      return;
    }

    const overId = String(over.id);
    const current = listsRef.current;
    const targetList = target === "primary" ? current.primary : current.more;
    // A gap hit already resolved the slot excluding the dragged row; a row
    // hit inserts at that row's index, which moveNavItem applies after the
    // removal.
    const index =
      overId === target
        ? targetList.length
        : (collisionGapIndex(collisions) ?? targetList.indexOf(overId));
    if (index === -1) return;

    const currentTarget = dropTargetRef.current;
    applyDropTarget(
      currentTarget?.group === target && currentTarget.index === index
        ? currentTarget
        : { group: target, index },
    );
  };

  const handleDragCancel = () => {
    clearDrag();
    // For a same-group drag `dropTarget` is already null, so clearing it can
    // skip the render whose effect would reconcile a layout change that landed
    // mid-drag. Apply any pending base explicitly.
    applyPendingBase();
  };

  const handleDragEnd = ({ over, collisions }: DragEndEvent) => {
    const start = dragStartRef.current;
    const target = dropTargetRef.current;
    const current = listsRef.current;
    clearDrag();
    // Run before the `!over` exit too: releasing outside both groups leaves
    // `dropTarget` null as well, so the effect may not run to reconcile.
    if (applyPendingBase()) {
      // The saved layout changed while the drag was active (another tab or a
      // gate change). Apply it and drop this move instead of writing the
      // pre-drag order over it.
      return;
    }
    if (!start || !over) return;

    if (target) {
      // The indicator showed this slot, so this is exactly the order to save.
      const next = moveNavItem(
        { version: 1, primary: current.primary, more: current.more },
        start.activeId,
        target.group,
        target.index,
      );
      applyLists(next);
      save(next.primary, next.more);
      return;
    }

    // Same-group: dnd-kit only moved the row visually; apply the final order.
    const overId = String(over.id);
    const overGroup = navDragGroup(over);
    if (!overGroup) return;
    // Released over the group itself (its padding below the last row):
    // append to the end of that group. A gap hit carries the slot excluding
    // the dragged row, so a downward drop lands where the pointer was
    // released instead of one position too far down.
    const overIndex =
      overId === overGroup
        ? undefined
        : (collisionGapIndex(collisions) ??
          (overGroup === "primary" ? current.primary : current.more).indexOf(
            overId,
          ));
    if (overIndex === -1) return;
    const next = moveNavItem(
      { version: 1, primary: current.primary, more: current.more },
      start.activeId,
      overGroup,
      overIndex,
    );
    applyLists(next);
    save(next.primary, next.more);
  };

  const primaryIds = lists.primary;
  const moreIds = lists.more;

  const renderRow = (key: string, group: NavGroup, indicator = false) => {
    const item = NAV_ITEMS_BY_KEY.get(key);
    if (!item) return null;
    const disabled = item.isDisabled?.(gate) === true;
    return (
      <SortableRow
        key={key}
        item={item}
        group={group}
        disabled={disabled}
        disabledReason={
          item.disabledReason?.(t) ?? t.sidebar.featureDisabledTooltip
        }
        indicator={indicator}
        onMove={() => move(key, group === "primary" ? "more" : "primary")}
      />
    );
  };

  const contentRef = useRef<HTMLDivElement>(null);

  return (
    <DialogContent
      ref={contentRef}
      className="flex max-h-[80vh] flex-col sm:max-w-md"
      onCloseAutoFocus={onCloseAutoFocus}
      onEscapeKeyDown={(event) => {
        // Radix dismisses on Escape during the document capture phase, before
        // dnd-kit's keyboard sensor sees the key. While a drag is active, let
        // the sensor cancel the drag and keep the editor open; the next
        // Escape, with no drag in progress, dismisses the dialog.
        if (dragStartRef.current) event.preventDefault();
      }}
    >
      <DialogHeader className="shrink-0">
        <DialogTitle>{t.sidebar.customize}</DialogTitle>
        <DialogDescription>{t.sidebar.customizeDescription}</DialogDescription>
      </DialogHeader>
      {/* The scrollport is the list body, not the dialog, so the shared close
          button stays put while the rows scroll. */}
      <div
        className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto"
        data-slot="customize-scroll"
      >
        <DndContext
          sensors={sensors}
          modifiers={DRAG_MODIFIERS}
          collisionDetection={groupBoundedCollision}
          accessibility={dragAccessibility}
          onDragStart={handleDragStart}
          onDragOver={handleDragOver}
          onDragEnd={handleDragEnd}
          onDragCancel={handleDragCancel}
        >
          <MeasureDroppablesAfterOpenAnimation contentRef={contentRef} />
          <div className="flex flex-col gap-4">
            <section>
              <h3 className="text-muted-foreground mb-2 text-xs font-medium tracking-wide uppercase">
                {t.sidebar.menuGroup}
              </h3>
              <GroupList
                group="primary"
                ids={primaryIds}
                indicatorAtEnd={
                  dropTarget?.group === "primary" &&
                  dropTarget.index >= primaryIds.length
                }
              >
                {lockedRows.map((item) => (
                  <LockedRow key={item.key} item={item} />
                ))}
                {primaryIds.map((key, index) =>
                  renderRow(
                    key,
                    "primary",
                    dropTarget?.group === "primary" &&
                      dropTarget.index === index,
                  ),
                )}
              </GroupList>
            </section>
            <section>
              <h3 className="text-muted-foreground mb-2 text-xs font-medium tracking-wide uppercase">
                {t.sidebar.moreGroup}
              </h3>
              <GroupList
                group="more"
                ids={moreIds}
                indicatorAtEnd={
                  dropTarget?.group === "more" &&
                  dropTarget.index >= moreIds.length
                }
              >
                {moreIds.map((key, index) =>
                  renderRow(
                    key,
                    "more",
                    dropTarget?.group === "more" && dropTarget.index === index,
                  ),
                )}
                {moreIds.length === 0 && (
                  <li className="text-muted-foreground rounded-md border border-dashed px-3 py-4 text-center text-xs">
                    {t.sidebar.emptyMoreGroup}
                  </li>
                )}
              </GroupList>
            </section>
          </div>
        </DndContext>
      </div>
    </DialogContent>
  );
}

export function NavCustomizeDialog({
  open,
  onOpenChange,
  returnFocusRef,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  returnFocusRef?: RefObject<HTMLButtonElement | null>;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {open && (
        <CustomizeDialogBody
          // The dialog has no DialogTrigger: it opens from a dropdown item
          // that unmounts, so Radix's default close focus lands on the body.
          // Hand focus back to the button that opened the menu.
          onCloseAutoFocus={(event) => {
            const button = returnFocusRef?.current;
            if (!button) return;
            event.preventDefault();
            button.focus();
          }}
        />
      )}
    </Dialog>
  );
}

"use client";

import { AtSign, Bot, ChevronDown, ChevronRight } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  needsAttention,
  workerDisplayTitle,
  type TaskStatus,
  type TaskSummary,
} from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";
import { formatTimeAgo } from "@/core/utils/datetime";
import { cn } from "@/lib/utils";

import { useWorkerPanel } from "./context";

const dotColors: Record<
  TaskStatus | "waiting" | "authorization_required",
  string
> = {
  queued: "bg-blue-400",
  running: "bg-blue-500 motion-safe:animate-pulse",
  waiting: "bg-amber-500",
  authorization_required: "bg-amber-500",
  succeeded: "bg-emerald-500",
  failed: "bg-destructive",
  cancelling: "bg-amber-500",
  cancelled: "bg-muted-foreground/55",
};

export function workerStatus(item: TaskSummary) {
  const { status } = item.task;
  if (
    item.authorization_required &&
    (status === "queued" || status === "running" || status === "cancelling")
  ) {
    return "authorization_required";
  }
  return status === "running" && item.waiting_for_input ? "waiting" : status;
}

export function WorkerStatusDot({
  status,
}: {
  status: keyof typeof dotColors;
}) {
  return (
    <span
      aria-hidden
      className={cn("size-1.5 shrink-0 rounded-full", dotColors[status])}
    />
  );
}

export function useWorkerStatusLabel(status: keyof typeof dotColors) {
  const { t } = useI18n();
  if (status === "authorization_required")
    return t.coordinationTasks.authorizationRequired;
  return status === "waiting"
    ? t.coordinationTasks.waiting
    : t.coordinationTasks.status[status];
}

function WorkerRow({ item }: { item: TaskSummary }) {
  const { openTask, canReference, referenceTask } = useWorkerPanel();
  const { locale, t } = useI18n();
  const status = workerStatus(item);
  const label = useWorkerStatusLabel(status);
  const title = workerDisplayTitle(item, t.pages.untitled);
  return (
    <div className="group flex items-center">
      <button
        type="button"
        className="hover:bg-muted focus-visible:ring-ring flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs focus-visible:ring-2"
        onClick={() => openTask(item.task.id)}
        title={title}
        aria-label={`${title} · ${label}`}
      >
        <span className="relative shrink-0">
          <Bot className="text-muted-foreground size-3.5" />
          <span className="bg-background absolute -right-1 -bottom-0.5 flex rounded-full p-px">
            <WorkerStatusDot status={status} />
          </span>
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate">{title}</span>
          {status === "authorization_required" && (
            <span className="text-muted-foreground block">{label}</span>
          )}
        </span>
        <time
          className="text-muted-foreground shrink-0 text-[10px]"
          dateTime={item.task.updated_at}
        >
          {formatTimeAgo(item.task.updated_at, locale)}
        </time>
      </button>
      {canReference && (
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="shrink-0 focus-visible:opacity-100 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100"
          title={t.coordinationTasks.referenceWorker(title)}
          aria-label={t.coordinationTasks.referenceWorker(title)}
          onClick={() => referenceTask(item.task.id)}
        >
          <AtSign className="size-3.5" />
        </Button>
      )}
    </div>
  );
}

export function SessionRelationsCard() {
  const { t } = useI18n();
  const { tasks } = useWorkerPanel();
  const [collapsed, setCollapsed] = useState(false);
  const [showPrevious, setShowPrevious] = useState<boolean>();
  if (!tasks.length) return null;
  const active = tasks.filter(needsAttention);
  const previous = tasks.filter((item) => !needsAttention(item));
  const previousOpen = showPrevious ?? previous.length <= 5;

  return (
    <aside
      className={cn(
        "bg-background/95 absolute top-16 right-3 z-20 hidden rounded-2xl border shadow-sm backdrop-blur xl:@min-[72rem]:block",
        !collapsed &&
          "w-64 max-w-[calc((100cqw_-_var(--container-width-md))_/_2_-_1.25rem)]",
      )}
    >
      <button
        type="button"
        className="focus-visible:ring-ring flex w-full items-center justify-between gap-3 rounded-2xl px-3 py-2.5 text-xs font-medium focus-visible:ring-2"
        aria-expanded={!collapsed}
        onClick={() => setCollapsed(!collapsed)}
      >
        {t.coordinationTasks.relations}
        {collapsed ? (
          <ChevronRight className="text-muted-foreground size-3.5" />
        ) : (
          <ChevronDown className="text-muted-foreground size-3.5" />
        )}
      </button>
      {!collapsed && (
        <div className="max-h-[max(6rem,calc(50dvh-14rem))] overflow-y-auto px-1.5 pb-1.5">
          {active.map((item) => (
            <WorkerRow key={item.task.id} item={item} />
          ))}
          {previous.length > 0 && (
            <div className={cn(active.length > 0 && "mt-1 border-t pt-1")}>
              <button
                type="button"
                className="text-muted-foreground hover:bg-muted focus-visible:ring-ring flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs focus-visible:ring-2"
                aria-expanded={previousOpen}
                onClick={() => setShowPrevious(!previousOpen)}
              >
                <Bot className="size-3.5" />
                <span className="flex-1">{t.coordinationTasks.previous}</span>
                {previousOpen ? (
                  <ChevronDown className="size-3.5" />
                ) : (
                  <ChevronRight className="size-3.5" />
                )}
              </button>
              {previousOpen &&
                previous.map((item) => (
                  <WorkerRow key={item.task.id} item={item} />
                ))}
            </div>
          )}
        </div>
      )}
    </aside>
  );
}

export function ThreadWorkersTrigger() {
  const { t } = useI18n();
  const { tasks, open, selectedTaskId, openTask, close } = useWorkerPanel();
  if (!tasks.length) return null;
  const active = tasks.filter(needsAttention);
  const defaultTask =
    tasks.find((item) => item.task.id === selectedTaskId) ??
    active[0] ??
    tasks[0]!;
  return (
    <Button
      type="button"
      variant="ghost"
      size={active.length ? "sm" : "icon-sm"}
      aria-label={t.coordinationTasks.relations}
      title={t.coordinationTasks.relations}
      aria-expanded={open}
      onClick={open ? close : () => openTask(defaultTask.task.id)}
    >
      <Bot />
      {active.length > 0 && (
        <span className="text-muted-foreground text-xs tabular-nums">
          {active.length}
        </span>
      )}
    </Button>
  );
}

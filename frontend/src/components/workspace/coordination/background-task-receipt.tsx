"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Bot } from "lucide-react";
import { useEffect } from "react";

import {
  COORDINATION_TASKS_QUERY_KEY,
  type BackgroundTaskReceipt,
} from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";

import { useMaybeWorkerPanel } from "./context";
import {
  useWorkerStatusLabel,
  workerStatus,
  WorkerStatusDot,
} from "./session-relations-card";

export function BackgroundTaskReceiptCard({
  receipt,
}: {
  receipt: BackgroundTaskReceipt;
}) {
  const { t } = useI18n();
  const panel = useMaybeWorkerPanel();
  const task = panel?.tasks.find((item) => item.task.id === receipt.taskId);
  const status = task ? workerStatus(task) : receipt.status;
  const label = useWorkerStatusLabel(status);
  const queryClient = useQueryClient();
  const claimMissingReceipt = panel?.claimMissingReceipt;
  useEffect(() => {
    if (!task && claimMissingReceipt?.(receipt.taskId))
      void queryClient.invalidateQueries({
        queryKey: COORDINATION_TASKS_QUERY_KEY,
      });
  }, [queryClient, claimMissingReceipt, receipt.taskId, task]);

  const content = (
    <>
      <Bot className="text-muted-foreground size-4 shrink-0" />
      <span className="min-w-0 flex-1 truncate text-left font-medium">
        {task?.task.title ?? receipt.title}
      </span>
      <span className="text-muted-foreground flex shrink-0 items-center gap-1.5">
        <WorkerStatusDot status={status} />
        {label}
      </span>
    </>
  );
  const classes =
    "bg-background flex max-w-full items-center gap-2 rounded-xl border px-3 py-2 text-xs";
  if (!panel) return <div className={classes}>{content}</div>;
  return (
    <button
      type="button"
      className={`${classes} hover:bg-muted focus-visible:ring-ring focus-visible:ring-2`}
      onClick={() => panel.openTask(receipt.taskId)}
    >
      {content}
      <span className="text-primary shrink-0">{t.coordinationTasks.view}</span>
    </button>
  );
}

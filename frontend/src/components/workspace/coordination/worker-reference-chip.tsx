"use client";

import { Bot } from "lucide-react";
import Link from "next/link";

import { workerDisplayTitle, type WorkerReference } from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";
import { pathOfThread } from "@/core/threads/utils";
import { cn } from "@/lib/utils";

import { useMaybeWorkerPanel } from "./context";
import { workerStatus, WorkerStatusDot } from "./session-relations-card";

const CHIP_CLASS =
  "border-border bg-muted text-foreground inline-flex h-6 max-w-60 shrink-0 items-center gap-1 rounded-md border px-1.5 text-xs leading-none font-medium shadow-xs";

export function WorkerReferenceChip({
  reference,
}: {
  reference: WorkerReference;
}) {
  const { t } = useI18n();
  const workerPanel = useMaybeWorkerPanel();
  const item = workerPanel?.tasks.find(
    ({ task }) => task.id === reference.taskId,
  );
  const fallbackTitle = reference.title || t.pages.untitled;
  const title = item ? workerDisplayTitle(item, fallbackTitle) : fallbackTitle;
  const body = (
    <>
      <Bot className="text-muted-foreground size-3 shrink-0" />
      {item && <WorkerStatusDot status={workerStatus(item)} />}
      <span className="min-w-0 truncate">{title}</span>
    </>
  );
  if (workerPanel) {
    return (
      <button
        type="button"
        className={cn(
          CHIP_CLASS,
          "hover:bg-accent cursor-pointer transition-colors",
        )}
        data-testid="worker-reference-chip"
        title={title}
        onClick={() => workerPanel.openTask(reference.taskId)}
      >
        {body}
      </button>
    );
  }
  if (reference.workerThreadId) {
    return (
      <Link
        className={cn(CHIP_CLASS, "hover:bg-accent transition-colors")}
        data-testid="worker-reference-chip"
        href={pathOfThread(reference.workerThreadId)}
        title={title}
      >
        {body}
      </Link>
    );
  }
  return (
    <span
      className={CHIP_CLASS}
      data-testid="worker-reference-chip"
      title={title}
    >
      {body}
    </span>
  );
}

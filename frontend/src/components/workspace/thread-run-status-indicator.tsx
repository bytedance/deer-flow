import { Clock3, MessageCircleQuestionMark } from "lucide-react";
import type { ReactNode } from "react";

import type { ThreadExecutionStatus } from "@/core/threads/types";
import { cn } from "@/lib/utils";

export function ThreadRunStatusIndicator({
  status,
  label,
}: {
  status: Exclude<ThreadExecutionStatus, "stopped"> | "scheduled";
  label: string;
}) {
  let icon: ReactNode;
  switch (status) {
    case "scheduled":
      icon = (
        <Clock3
          aria-hidden="true"
          strokeWidth={1.75}
          className="text-muted-foreground size-[13px]"
        />
      );
      break;
    case "queued":
    case "running":
      icon = (
        <svg
          aria-hidden="true"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          className="text-muted-foreground size-3 motion-safe:animate-spin"
        >
          <circle cx="8" cy="8" r="6.5" strokeOpacity=".28" />
          <path d="M8 1.5a6.5 6.5 0 0 1 6.5 6.5" strokeLinecap="round" />
        </svg>
      );
      break;
    case "completed":
    case "failed":
      icon = (
        <span
          aria-hidden="true"
          className={cn(
            "size-2 rounded-full",
            status === "completed" ? "bg-run-completed" : "bg-destructive",
          )}
        />
      );
      break;
    case "waiting":
      icon = (
        <MessageCircleQuestionMark
          aria-hidden="true"
          className="text-run-attention size-3.5"
        />
      );
      break;
  }
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className="inline-grid size-4 shrink-0 place-items-center"
    >
      {icon}
    </span>
  );
}

import { ChevronDownIcon, Minimize2Icon } from "lucide-react";

import { useI18n } from "@/core/i18n/hooks";

import { MarkdownContent } from "./markdown-content";

export function SummaryMarkerCard({
  compactedMessageCount,
  summary,
}: {
  compactedMessageCount: number;
  summary: string;
}) {
  const { t } = useI18n();
  const label = t.conversation.summaryMarker(compactedMessageCount);

  if (!summary) {
    return (
      <div
        className="border-border bg-muted/30 text-muted-foreground flex w-full items-center gap-2 rounded-lg border px-3 py-2 text-sm"
        role="status"
      >
        <Minimize2Icon className="size-4 shrink-0" />
        <span>{label}</span>
      </div>
    );
  }

  return (
    <details className="border-border bg-muted/30 group w-full rounded-lg border px-3 py-2">
      <summary className="text-muted-foreground flex cursor-pointer list-none items-center gap-2 text-sm [&::-webkit-details-marker]:hidden">
        <Minimize2Icon className="size-4 shrink-0" />
        <span className="flex-1">{label}</span>
        <span className="text-xs group-open:hidden">
          {t.conversation.showSummary}
        </span>
        <span className="hidden text-xs group-open:inline">
          {t.conversation.hideSummary}
        </span>
        <ChevronDownIcon className="size-4 transition-transform group-open:rotate-180" />
      </summary>
      <MarkdownContent
        className="border-border text-foreground mt-2 border-t pt-3 text-sm"
        content={summary}
        isLoading={false}
      />
    </details>
  );
}

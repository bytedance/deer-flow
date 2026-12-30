import { ArchiveIcon, MessagesSquareIcon, SearchIcon } from "lucide-react";

import { useI18n } from "@/core/i18n/hooks";
import type { WorkspaceSearchHit } from "@/core/search/api";

export function SearchHitContent({ hit }: { hit: WorkspaceSearchHit }) {
  const { t } = useI18n();
  return (
    <>
      {hit.type === "thread" ? (
        <MessagesSquareIcon className="mt-0.5 size-4" />
      ) : (
        <SearchIcon className="mt-0.5 size-4" />
      )}
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="truncate font-medium">
            {hit.title.trim() ? hit.title : t.workspaceSearch.untitled}
          </span>
          {hit.archived && (
            <span className="text-muted-foreground flex shrink-0 items-center gap-1 text-xs">
              <ArchiveIcon className="size-3" />
              {t.workspaceSearch.archived}
            </span>
          )}
        </div>
        {hit.type === "message" && (
          <p className="text-muted-foreground mt-1 line-clamp-2 text-sm">
            {hit.snippet.map((segment, index) =>
              segment.matched ? (
                <mark
                  key={index}
                  className="bg-foreground/10 text-foreground rounded-sm font-medium"
                >
                  {segment.text}
                </mark>
              ) : (
                <span key={index}>{segment.text}</span>
              ),
            )}
          </p>
        )}
        <div className="text-muted-foreground mt-1 flex gap-2 text-xs">
          {hit.type === "message" && (
            <span>
              {hit.role === "user"
                ? t.workspaceSearch.user
                : t.workspaceSearch.assistant}
            </span>
          )}
          <span>
            {hit.updated_at
              ? new Date(hit.updated_at).toLocaleDateString()
              : ""}
          </span>
        </div>
      </div>
    </>
  );
}

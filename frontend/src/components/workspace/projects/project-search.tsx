"use client";

import { useQuery } from "@tanstack/react-query";
import { FileTextIcon, SearchIcon } from "lucide-react";
import Link from "next/link";
import { useState, type ReactNode } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from "@/components/ui/input-group";
import { SearchHitContent } from "@/components/workspace/search-hit-content";
import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission } from "@/core/auth/permissions";
import { useI18n } from "@/core/i18n/hooks";
import {
  PROJECTS_QUERY_KEY,
  searchProjectDocuments,
  urlOfProjectDocumentContent,
} from "@/core/projects/api";
import { pathOfSearchHit } from "@/core/search/api";
import { useWorkspaceSearch } from "@/core/search/hooks";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import { cn } from "@/lib/utils";

function SearchError({ retry }: { retry: () => void }) {
  const { t } = useI18n();
  return (
    <div role="alert" className="flex flex-wrap items-center gap-2">
      {t.workspaceSearch.error}
      <Button size="sm" variant="outline" onClick={retry}>
        {t.workspaceSearch.retry}
      </Button>
    </div>
  );
}

export function ProjectSearch({
  projectId,
  children,
}: {
  projectId: string;
  children: ReactNode;
}) {
  const { t } = useI18n();
  const { user } = useAuth();
  const [input, setInput] = useState("");
  const [composing, setComposing] = useState(false);
  const query = input.trim();
  const active = Boolean(projectId && query && !composing);
  const chats = useWorkspaceSearch(
    query,
    { type: "all", includeArchived: true, projectId },
    active,
  );
  // Share the chat debounce but keep the two requests independent. Only
  // conversations have a cursor, and either source may be unavailable.
  const canReadDocuments =
    !isStaticWebsiteOnly() && hasPermission(user, "projects:read");
  const documents = useQuery({
    queryKey: [
      ...PROJECTS_QUERY_KEY,
      "search",
      projectId,
      user?.id,
      user?.permissions,
      query,
    ],
    queryFn: ({ signal }) => searchProjectDocuments(projectId, query, signal),
    enabled: active && !chats.waiting && canReadDocuments,
    retry: false,
    refetchOnWindowFocus: false,
    gcTime: 60_000,
  });
  const indexing = chats.data?.pages.some((page) => page.indexing) ?? false;
  const titlesOnly = chats.data?.pages[0]?.messages_available === false;
  const showChats =
    chats.supported &&
    !chats.isPlaceholderData &&
    (chats.isError ||
      titlesOnly ||
      indexing ||
      chats.items.length > 0 ||
      chats.hasNextPage);
  const shelf = documents.data;
  const partial =
    !!shelf &&
    (shelf.stop_reason === "budget" ||
      shelf.skipped > 0 ||
      shelf.truncated_count > 0);
  const showDocuments =
    canReadDocuments &&
    (documents.isError || partial || (shelf && shelf.results.length > 0));
  const busy =
    chats.waiting ||
    (chats.supported && (chats.isPending || chats.isPlaceholderData)) ||
    (canReadDocuments && documents.isPending);
  const empty =
    !busy &&
    !indexing &&
    !partial &&
    !chats.isError &&
    !documents.isError &&
    !chats.items.length &&
    !chats.hasNextPage &&
    !shelf?.results.length;
  const row = "flex items-start gap-3 rounded-md px-3 py-3";
  const linkRow = cn(row, "hover:bg-muted/50 transition-colors");
  const heading = "text-muted-foreground text-sm font-medium";
  if (!chats.supported && !canReadDocuments) return children;
  return (
    <div className="flex flex-col gap-4 text-sm">
      <InputGroup>
        <InputGroupInput
          type="search"
          maxLength={200}
          value={input}
          placeholder={t.projects.search}
          aria-label={t.projects.search}
          onChange={(event) => setInput(event.target.value)}
          onCompositionStart={() => setComposing(true)}
          onCompositionEnd={() => setComposing(false)}
        />
        <InputGroupAddon>
          <SearchIcon />
        </InputGroupAddon>
      </InputGroup>
      {!active ? (
        children
      ) : (
        <>
          {busy && <p role="status">{t.workspaceSearch.searching}</p>}
          {showChats && (
            <section className="flex flex-col gap-2">
              <h2 className={heading}>{t.projects.threads}</h2>
              {chats.isError && (
                <SearchError retry={() => void chats.refetch()} />
              )}
              {indexing && <p role="status">{t.workspaceSearch.indexing}</p>}
              {titlesOnly && (
                <p className="text-muted-foreground">
                  {t.workspaceSearch.unavailable}
                </p>
              )}
              {chats.items.map((hit) => (
                <Link
                  key={`${hit.type}:${hit.thread_id}:${hit.message_id ?? ""}:${hit.seq ?? ""}`}
                  href={pathOfSearchHit(hit)}
                  className={linkRow}
                >
                  <SearchHitContent hit={hit} />
                </Link>
              ))}
              {chats.hasNextPage && (
                <Button
                  variant="ghost"
                  size="sm"
                  disabled={chats.isFetching}
                  onClick={() => void chats.fetchNextPage()}
                >
                  {t.workspaceSearch.more}
                </Button>
              )}
            </section>
          )}
          {showDocuments && (
            <section className="flex flex-col gap-2">
              <h2 className={heading}>{t.projects.documents}</h2>
              {documents.isError && (
                <SearchError retry={() => void documents.refetch()} />
              )}
              {shelf?.results.map((doc) => {
                const content = (
                  <>
                    <FileTextIcon className="mt-0.5 size-4 shrink-0" />
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="truncate font-medium">{doc.name}</span>
                        {doc.content_missing && (
                          <Badge variant="destructive">
                            {t.projects.contentMissing}
                          </Badge>
                        )}
                      </div>
                      {doc.matched !== "name" && (
                        <p className="text-muted-foreground mt-1 line-clamp-2 wrap-anywhere">
                          {doc.excerpt}
                        </p>
                      )}
                    </div>
                  </>
                );
                return doc.content_missing ? (
                  <div key={doc.id} className={row}>
                    {content}
                  </div>
                ) : (
                  <a
                    key={doc.id}
                    href={urlOfProjectDocumentContent(projectId, doc.id)}
                    target="_blank"
                    rel="noopener noreferrer"
                    className={linkRow}
                  >
                    {content}
                  </a>
                );
              })}
              {shelf?.stop_reason === "limit" && (
                <p role="status">{t.projects.searchLimit}</p>
              )}
              {partial && <p role="status">{t.projects.searchPartial}</p>}
            </section>
          )}
          {empty && <p role="status">{t.projects.searchEmpty}</p>}
        </>
      )}
    </div>
  );
}

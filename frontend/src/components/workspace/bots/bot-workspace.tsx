"use client";

import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, Plus } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";

import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  type Bot,
  catalogKey,
  isOwnerDesk,
  readCatalog,
} from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

import { BotAvatar } from "./bot-avatar";
import { BotChatPage } from "./bot-chat";
import { BotEditor, conversation, home, RemoveBot } from "./bot-editor";

function BotList({ items }: { items: Bot[] }) {
  const {
    t: { bots },
  } = useI18n();
  return (
    <div className="mx-auto max-w-4xl py-10">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <h1 className="text-2xl font-semibold">{bots.title}</h1>
        <Button asChild className="min-h-11 sm:min-h-9">
          <Link href={home + "?create=1"}>
            <Plus />
            {bots.create}
          </Link>
        </Button>
      </div>
      <p className="text-muted-foreground mt-2 text-sm">{bots.intro}</p>
      <div className="mt-6 grid gap-3 md:grid-cols-2">
        {items.map((bot) => (
          <Link
            key={bot.route}
            href={conversation(bot.bot)}
            className="bg-card hover:bg-accent focus-visible:ring-ring flex min-w-0 items-center gap-3 rounded-lg border p-4 transition-colors focus-visible:ring-2"
          >
            <BotAvatar value={bot.policy?.avatar} />
            <div className="min-w-0">
              <h2 className="truncate font-medium">
                {bot.display_name || bot.bot}
              </h2>
              <p className="text-muted-foreground truncate text-sm">
                {bot.deleting
                  ? bot.phase === "blocked"
                    ? bots.cleanupFailed
                    : bots.deleting
                  : bot.phase === "stopped"
                    ? bots.sleeping
                    : bot.phase === "blocked"
                      ? bots.blocked
                      : bots.active}
              </p>
            </div>
          </Link>
        ))}
      </div>
    </div>
  );
}

export function BotWorkspace({ url }: { url: string }) {
  const {
    t: { bots },
  } = useI18n();
  const params = useSearchParams();
  const selected = params.get("bot");
  const creating = params.has("create");
  const catalog = useQuery({
    queryKey: catalogKey(url),
    queryFn: ({ signal }) => readCatalog(url, signal),
    refetchInterval: creating ? false : params.has("edit") ? 2000 : 5000,
    retry: false,
    gcTime: 0,
  });
  const active = catalog.data?.find((bot) => bot.bot === selected);
  return (
    <div className="mx-auto flex h-full max-w-5xl flex-col">
      <div className="flex items-center justify-between gap-2 py-3">
        {(creating || selected) && (
          <Button asChild variant="ghost">
            <Link href={home}>
              <ArrowLeft />
              {bots.back}
            </Link>
          </Button>
        )}
        <span className="text-muted-foreground ml-auto text-sm">
          {isOwnerDesk(url) ? bots.ownerDesk : bots.local}
        </span>
      </div>
      {catalog.isPending ? (
        <Skeleton className="h-36" />
      ) : !catalog.data ? (
        <div role="alert" className="space-y-4 py-10 text-center text-sm">
          <p>{catalog.data === null ? bots.denied : bots.offline}</p>
          {catalog.data === null && <p>{bots.notEnrolled}</p>}
          <Button variant="outline" onClick={() => void catalog.refetch()}>
            {bots.retry}
          </Button>
        </div>
      ) : creating ? (
        <BotEditor url={url} />
      ) : selected ? (
        active?.deleting ? (
          <div role="status">
            {active.phase === "blocked" ? (
              <>
                {bots.cleanupFailed}
                <RemoveBot key={active.route} url={url} bot={active} />
              </>
            ) : (
              bots.deleting
            )}
          </div>
        ) : active && params.has("edit") ? (
          <BotEditor key={active.route} url={url} bot={active} />
        ) : active ? (
          <BotChatPage
            key={JSON.stringify([url, active.bot, active.route])}
            url={url}
            bot={active}
          />
        ) : (
          <p role="alert">{bots.missing}</p>
        )
      ) : (
        <BotList items={catalog.data} />
      )}
    </div>
  );
}

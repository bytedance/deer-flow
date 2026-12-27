"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, BotIcon, Plus } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { type Bot, createBot, listBots } from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

import { BotChat } from "./bot-chat";

const home = "/workspace/bots";
const conversation = (id: string) => home + "?bot=" + encodeURIComponent(id);

function CreateBot({ url }: { url: string }) {
  const {
    t: { bots },
  } = useI18n();
  const [name, setName] = useState("");
  const [instructions, setInstructions] = useState("");
  const router = useRouter();
  const client = useQueryClient();
  const create = useMutation({
    mutationFn: () => createBot(url, name.trim(), instructions.trim()),
    retry: false,
    onSuccess: () => client.invalidateQueries({ queryKey: ["bots", url] }),
  });
  return (
    <form
      className="mx-auto flex max-w-xl flex-col gap-6 py-10"
      onSubmit={(event) => {
        event.preventDefault();
        if (!name.trim() || create.isPending) return;
        create.mutate(undefined, {
          onSuccess: ({ bot }) => router.replace(conversation(bot)),
        });
      }}
    >
      <div>
        <h1 className="text-2xl font-semibold">{bots.create}</h1>
        <p className="text-muted-foreground mt-2 text-sm">{bots.intro}</p>
      </div>
      <label className="grid gap-2 text-sm font-medium">
        {bots.name}
        <Input
          required
          maxLength={64}
          value={name}
          disabled={create.isPending}
          placeholder={bots.example}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label className="grid gap-2 text-sm font-medium">
        {bots.instructions}
        <Textarea
          className="min-h-40"
          maxLength={1500}
          value={instructions}
          disabled={create.isPending}
          placeholder={bots.hint}
          onChange={(event) => setInstructions(event.target.value)}
        />
      </label>
      <p className="text-muted-foreground text-sm">{bots.privacy}</p>
      {create.isError && (
        <p role="alert" className="text-destructive text-sm">
          {bots.failed}
        </p>
      )}
      <Button
        className="min-h-11 self-end sm:min-h-9"
        disabled={!name.trim() || create.isPending}
        type="submit"
      >
        {create.isPending ? bots.creating : bots.create}
      </Button>
    </form>
  );
}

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
            <BotIcon className="size-5 shrink-0" />
            <div className="min-w-0">
              <h2 className="truncate font-medium">
                {bot.display_name || bot.bot}
              </h2>
              <p className="text-muted-foreground truncate text-sm">
                {bot.phase === "stopped"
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
    queryKey: ["bots", url],
    queryFn: ({ signal }) => listBots(url, signal),
    refetchInterval: creating ? false : 5000,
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
          {bots.local}
        </span>
      </div>
      {catalog.isPending ? (
        <Skeleton className="h-36" />
      ) : catalog.isError && !catalog.data ? (
        <div role="alert" className="space-y-4 py-10 text-center text-sm">
          <p>{bots.offline}</p>
          <Button variant="outline" onClick={() => void catalog.refetch()}>
            {bots.retry}
          </Button>
        </div>
      ) : creating ? (
        <CreateBot url={url} />
      ) : selected ? (
        active ? (
          <BotChat key={active.route} url={url} bot={active} />
        ) : (
          <p role="alert">{bots.missing}</p>
        )
      ) : (
        <BotList items={catalog.data ?? []} />
      )}
    </div>
  );
}

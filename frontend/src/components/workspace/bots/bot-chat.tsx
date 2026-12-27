import { useStream } from "@langchain/langgraph-sdk/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUp } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Empty, EmptyDescription } from "@/components/ui/empty";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { type ChatTransportScope, getAPIClient } from "@/core/api/api-client";
import { type Bot, history, retryBot, sendMessage } from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

import { BotAvatar } from "./bot-avatar";
import { conversation } from "./bot-editor";

function RetryQueue({ url, bot }: { url: string; bot: Bot }) {
  const {
    t: { bots },
  } = useI18n();
  const [confirming, setConfirming] = useState(false);
  const client = useQueryClient();
  const retry = useMutation({
    mutationFn: () => retryBot(url, bot),
    retry: false,
    networkMode: "always",
    onSettled: () => client.invalidateQueries({ queryKey: ["bots", url] }),
  });
  if (retry.isSuccess)
    return (
      <p role="status" className="text-sm">
        {bots.retryAccepted}
      </p>
    );
  if (retry.isError)
    return (
      <p role="alert" className="text-destructive text-sm">
        {bots.retryUnknown}
      </p>
    );
  if (!confirming)
    return (
      <Button
        variant="outline"
        className="self-start"
        onClick={() => setConfirming(true)}
      >
        {bots.retryBot}
      </Button>
    );
  return (
    <div className="space-y-2">
      <p role="alert" className="text-destructive text-sm">
        {bots.retryWarning}
      </p>
      <div className="flex gap-2">
        <Button
          variant="outline"
          disabled={retry.isPending}
          onClick={() => setConfirming(false)}
        >
          {bots.cancel}
        </Button>
        <Button disabled={retry.isPending} onClick={() => retry.mutate()}>
          {bots.retryConfirm}
        </Button>
      </div>
    </div>
  );
}

type BotRun = Extract<ChatTransportScope, { kind: "bot" }>;

function StreamingReply({ scope }: { scope: BotRun }) {
  const {
    t: { bots },
  } = useI18n();
  const cache = useQueryClient();
  const [client] = useState(() => getAPIClient(scope));
  const stream = useStream({
    client,
    assistantId: "lead_agent",
    threadId: "bot-" + scope.bot,
    throttle: true,
    reconnectOnMount: false,
    thread: {
      data: [],
      isLoading: false,
      error: null,
      async mutate() {
        await cache.invalidateQueries({
          queryKey: ["bot-history", scope.apiUrl, scope.bot, scope.route],
        });
        return [];
      },
    },
  });
  const initial = useRef(stream);
  useEffect(() => {
    const { joinStream, stop } = initial.current;
    const timer = window.setTimeout(() => {
      void joinStream(scope.runId, undefined, {
        streamMode: "messages-tuple",
        filter: ({ event, data }) => {
          if (event !== "messages" || !Array.isArray(data)) return false;
          const message: unknown = data[0];
          return (
            !!message &&
            typeof message === "object" &&
            "type" in message &&
            (message.type === "ai" || message.type === "AIMessageChunk") &&
            "id" in message &&
            typeof message.id === "string" &&
            !!message.id &&
            !Object.hasOwn(Object.prototype, message.id) &&
            "content" in message &&
            typeof message.content === "string"
          );
        },
      });
    }, 0);
    return () => {
      window.clearTimeout(timer);
      void stop();
    };
  }, [scope.runId]);
  const text = stream.messages.at(-1)?.content;
  return typeof text === "string" && text ? text : bots.waiting;
}

export function BotChatPage({ url, bot }: { url: string; bot: Bot }) {
  const {
    t: { bots },
  } = useI18n();
  const [draft, setDraft] = useState("");
  const timeline = useRef<HTMLDivElement>(null);
  const messages = useQuery({
    queryKey: ["bot-history", url, bot.bot, bot.route],
    queryFn: ({ signal }) => history(url, bot, signal),
    refetchInterval: (query) => {
      const pending = query.state.data?.find((turn) => turn.reply === null);
      return pending && !pending.run_id && bot.phase !== "blocked" ? 500 : 2000;
    },
    retry: false,
    gcTime: 0,
  });
  const send = useMutation({
    mutationFn: ({ id, text }: { id: string; text: string }) =>
      sendMessage(url, bot, id, text),
    retry: false,
  });
  const latest = messages.data?.at(-1);
  useEffect(() => {
    const panel = timeline.current;
    if (panel) panel.scrollTop = panel.scrollHeight;
  }, [latest?.seq, latest?.reply]);
  const blocked = bot.phase === "blocked";
  return (
    <section className="mx-auto flex min-h-0 w-full max-w-3xl flex-1 flex-col gap-4 pb-5">
      <div>
        <div className="flex items-center gap-3">
          <BotAvatar value={bot.policy?.avatar} />
          <h1 className="text-xl font-semibold wrap-anywhere">
            {bot.display_name || bot.bot}
          </h1>
          <Button asChild variant="outline" className="ml-auto">
            <Link href={conversation(bot.bot) + "&edit=1"}>{bots.edit}</Link>
          </Button>
        </div>
        {bot.instructions && (
          <details className="text-muted-foreground mt-1 text-sm">
            <summary className="cursor-pointer">{bots.instructions}</summary>
            <p className="max-h-32 overflow-auto wrap-anywhere whitespace-pre-wrap">
              {bot.instructions}
            </p>
          </details>
        )}
      </div>
      <div
        ref={timeline}
        className="min-h-0 flex-1 space-y-5 overflow-y-auto"
        aria-live="polite"
      >
        {messages.isPending && <Skeleton className="h-16" />}
        {messages.data?.length === 0 && (
          <Empty>
            <EmptyDescription>{bots.empty}</EmptyDescription>
          </Empty>
        )}
        {messages.data?.length === 50 && (
          <p className="text-muted-foreground text-center text-sm">
            {bots.history}
          </p>
        )}
        {messages.data?.map((turn) => (
          <div
            key={turn.seq}
            className="space-y-4 wrap-anywhere whitespace-pre-wrap"
          >
            <p className="bg-secondary ml-auto w-fit max-w-[85%] rounded-xl px-4 py-2">
              {turn.text}
            </p>
            <p>
              {turn.reply ??
                (turn.run_id && !blocked ? (
                  <StreamingReply
                    key={turn.run_id}
                    scope={{
                      kind: "bot",
                      apiUrl: url,
                      bot: bot.bot,
                      route: bot.route,
                      seq: turn.seq,
                      runId: turn.run_id,
                    }}
                  />
                ) : (
                  bots.waiting
                ))}
            </p>
          </div>
        ))}
      </div>
      {(blocked || send.isError || messages.isError) && (
        <p className="text-destructive text-sm" role="alert">
          {blocked
            ? bots.blocked
            : send.isError
              ? bots.sendFailed
              : bots.offline}
        </p>
      )}
      {blocked && bot.editable_blocked && bot.retry_token && (
        <RetryQueue key={bot.retry_token} url={url} bot={bot} />
      )}
      <form
        className="flex items-end gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          const text = draft.trim();
          if (!text || blocked || send.isPending) return;
          const id =
            send.isError && send.variables.text === text
              ? send.variables.id
              : crypto.randomUUID();
          send.mutate(
            { id, text },
            {
              onSuccess: () => {
                setDraft("");
                void messages.refetch();
              },
            },
          );
        }}
      >
        <Textarea
          className="max-h-36 min-h-11"
          aria-label={bots.message}
          placeholder={bots.message}
          value={draft}
          maxLength={1500}
          disabled={blocked || send.isPending}
          onChange={(event) => setDraft(event.target.value)}
        />
        <Button
          type="submit"
          size="icon"
          className="size-11"
          disabled={blocked || send.isPending || !draft.trim()}
          aria-label={bots.send}
        >
          <ArrowUp />
        </Button>
      </form>
    </section>
  );
}

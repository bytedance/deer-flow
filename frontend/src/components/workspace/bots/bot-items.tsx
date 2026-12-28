import { useQueryClient } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { type Bot, catalogKey, hideIfDenied, isDenied } from "@/core/bots/api";
import {
  changeItem,
  createRequest,
  isClosed,
  type Item,
  ITEM_MOVES,
  ItemError,
  type ItemRequest,
  itemScope,
  type ItemMove,
  listItems,
  mergeItem,
  moveRequest,
  PROMPT_LIMIT,
  TITLE_LIMIT,
} from "@/core/bots/items";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

type MoveItem = (item: Item, state: ItemMove, prompt?: string) => void;
type Pending = { request: ItemRequest; uncertain: boolean };
type Notice = { kind: "changed" | "owner" | "refused"; reason?: string };

function ItemRow({
  item,
  disabled,
  onMove,
}: {
  item: Item;
  disabled: boolean;
  onMove: MoveItem;
}) {
  const {
    t: { bots },
  } = useI18n();
  const [choice, setChoice] = useState<{ state: ItemMove; revision: number }>();
  const [prompt, setPrompt] = useState("");
  const chosen = choice?.revision === item.revision ? choice.state : undefined;
  const question = prompt.trim();
  return (
    <li
      aria-label={item.title}
      className="bg-card space-y-3 rounded-lg border p-3"
    >
      <div className="flex items-start justify-between gap-3">
        <p className="min-w-0 text-sm font-medium wrap-anywhere">
          {item.title}
        </p>
        <Badge variant="outline">{bots.itemStates[item.state]}</Badge>
      </div>
      {item.prompt !== null && (
        <div className="space-y-1 text-sm">
          <p
            dir="auto"
            className="bg-muted rounded-md p-3 wrap-anywhere whitespace-pre-wrap"
          >
            {item.prompt}
          </p>
          <p className="text-muted-foreground">{bots.itemAnswerHint}</p>
        </div>
      )}
      {chosen === "needs_you" ? (
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (!disabled && question) onMove(item, chosen, question);
          }}
        >
          <label className="grid gap-2 text-sm font-medium">
            {bots.itemPrompt}
            <Textarea
              value={prompt}
              maxLength={PROMPT_LIMIT}
              disabled={disabled}
              onChange={(event) => setPrompt(event.target.value)}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              variant="ghost"
              className="min-h-11 sm:min-h-9"
              disabled={disabled}
              onClick={() => setChoice(undefined)}
            >
              {bots.cancel}
            </Button>
            <Button
              type="submit"
              variant="outline"
              className="min-h-11 sm:min-h-9"
              disabled={disabled || !question}
            >
              {bots.itemAsk}
            </Button>
          </div>
        </form>
      ) : chosen ? (
        <div className="space-y-2">
          <p className="text-sm">{bots.itemFinal}</p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="ghost"
              className="min-h-11 sm:min-h-9"
              disabled={disabled}
              onClick={() => setChoice(undefined)}
            >
              {bots.itemKeep}
            </Button>
            <Button
              variant="outline"
              className="min-h-11 sm:min-h-9"
              disabled={disabled}
              onClick={() => onMove(item, chosen)}
            >
              {bots.itemConfirm}: {bots.itemStates[chosen]}
            </Button>
          </div>
        </div>
      ) : (
        !isClosed(item) && (
          <div className="flex flex-wrap gap-2">
            {ITEM_MOVES[item.state].map((state) => (
              <Button
                key={state}
                size="sm"
                variant="outline"
                className="min-h-11 sm:min-h-8"
                disabled={disabled}
                onClick={() => {
                  if (state === "in_progress" || state === "waiting")
                    onMove(item, state);
                  else setChoice({ state, revision: item.revision });
                }}
              >
                {bots.itemMoves[state]}
              </Button>
            ))}
          </div>
        )
      )}
    </li>
  );
}

function ItemGroup({
  title,
  items,
  disabled,
  onMove,
}: {
  title: string;
  items: Item[];
  disabled: boolean;
  onMove: MoveItem;
}) {
  const heading = useId();
  if (!items.length) return null;
  return (
    <section className="space-y-2" aria-labelledby={heading}>
      <h3 id={heading} className="text-sm font-medium">
        {title}
      </h3>
      <ul className="space-y-2">
        {items.map((item) => (
          <ItemRow
            key={item.id + (item.state === "needs_you" ? ":asked" : "")}
            item={item}
            disabled={disabled}
            onMove={onMove}
          />
        ))}
      </ul>
    </section>
  );
}

function ItemPanel({
  url,
  bot,
  discarded,
  onLoad,
}: {
  url: string;
  bot: Bot;
  discarded: boolean;
  onLoad: () => void;
}) {
  const {
    t: { bots },
  } = useI18n();
  const client = useQueryClient();
  const [items, setItems] = useState<Item[]>();
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);
  const scope = itemScope(bot);

  async function run(work: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return;
    const request = new AbortController();
    active.current = request;
    setBusy(true);
    setNotice(null);
    setLoadFailed(false);
    await work(request.signal);
    if (active.current === request) active.current = null;
    if (!request.signal.aborted) setBusy(false);
  }

  function endedBy(error: unknown): boolean {
    if (!(error instanceof ItemError)) return false;
    const changed =
      error.code === "stale_selection" || error.code === "unknown_bot";
    const owner = error.code === "owner";
    if (!changed && !owner && !isDenied(url, error)) return false;
    setItems(undefined);
    setPending(null);
    setTitle("");
    if (changed || owner) {
      setNotice({ kind: owner ? "owner" : "changed" });
      void client.invalidateQueries({ queryKey: catalogKey(url) });
    } else {
      hideIfDenied(client, url, error);
    }
    return true;
  }

  async function load(signal: AbortSignal) {
    if (!scope) return;
    try {
      const listed = await listItems(url, scope, signal);
      if (!signal.aborted) setItems(listed);
    } catch (error) {
      if (!signal.aborted && !endedBy(error)) setLoadFailed(true);
    }
  }

  async function change({ request, uncertain }: Pending, signal: AbortSignal) {
    setPending({ request, uncertain });
    try {
      const changed = await changeItem(url, request, signal);
      if (signal.aborted) return;
      setPending(null);
      setItems((current) => current && mergeItem(current, changed));
      if (request.action === "create") setTitle("");
      if (uncertain) await load(signal);
    } catch (error) {
      if (signal.aborted || endedBy(error)) return;
      const failure = error instanceof ItemError ? error : null;
      if (
        failure?.code === "refused" ||
        (failure?.code === "invalid" && !uncertain)
      ) {
        setPending(null);
        setNotice({ kind: "refused", reason: failure.reason });
        if (failure.status === 404 || failure.status === 409)
          await load(signal);
        return;
      }
      setPending({
        request,
        uncertain: uncertain || failure?.outcome !== "unchanged",
      });
    }
  }

  function start(request: ItemRequest) {
    if (pending) return;
    void run((signal) => change({ request, uncertain: false }, signal));
  }

  if (!scope)
    return (
      <p role="status" className="text-sm">
        {bots.itemsVersionMissing}
      </p>
    );
  const describe = ({ request }: Pending) =>
    request.action === "create"
      ? `${bots.itemCreate}: ${request.title}`
      : `${items?.find(({ id }) => id === request.id)?.title ?? request.id} → ${bots.itemStates[request.state]}`;
  const blocked = bot.phase === "blocked";
  const locked = busy || blocked || !!pending;
  const move: MoveItem = (item, state, prompt) =>
    start(moveRequest(scope, item, state, prompt));
  const asked = items?.filter((item) => item.state === "needs_you") ?? [];
  const open =
    items?.filter((item) => !isClosed(item) && item.state !== "needs_you") ??
    [];
  const closed =
    items
      ?.filter(isClosed)
      .sort((left, right) => right.updated_at - left.updated_at) ?? [];
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-muted-foreground min-w-0 flex-1 basis-60 text-sm">
          {bots.itemsWake}
        </p>
        <Button
          variant="outline"
          className="min-h-11 sm:min-h-9"
          disabled={busy || blocked}
          onClick={() => {
            onLoad();
            void run(load);
          }}
        >
          {items ? bots.itemsReload : bots.itemsLoad}
        </Button>
      </div>
      {busy && (
        <p role="status" className="text-muted-foreground text-sm">
          {bots.itemsBusy}
        </p>
      )}
      {!busy && (notice?.kind === "changed" || (discarded && !notice)) && (
        <p role="alert" className="text-destructive text-sm">
          {bots.itemsChanged}
        </p>
      )}
      {notice?.kind === "owner" && (
        <p role="alert" className="text-destructive text-sm">
          {bots.itemsOwner}
        </p>
      )}
      {notice?.kind === "refused" && (
        <div role="alert" className="text-destructive space-y-1 text-sm">
          <p>{bots.itemRefused}</p>
          {notice.reason && (
            <p className="wrap-anywhere">
              {bots.itemReason}: {notice.reason}
            </p>
          )}
        </div>
      )}
      {loadFailed && (
        <p role="alert" className="text-destructive text-sm">
          {items ? bots.itemsOutdated : bots.itemsUnavailable}
        </p>
      )}
      {pending && !busy && (
        <div role="alert" className="space-y-2 rounded-lg border p-3 text-sm">
          <p className="font-medium wrap-anywhere">{describe(pending)}</p>
          <p className="text-destructive">
            {pending.uncertain ? bots.itemUnknown : bots.itemUnsent}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              className="min-h-11 sm:min-h-9"
              disabled={blocked}
              onClick={() => void run((signal) => change(pending, signal))}
            >
              {bots.itemRetry}
            </Button>
            <Button
              variant="ghost"
              className="min-h-11 sm:min-h-9"
              onClick={() => {
                if (pending.uncertain && pending.request.action === "create")
                  setTitle("");
                setPending(null);
              }}
            >
              {bots.itemDismiss}
            </Button>
          </div>
        </div>
      )}
      {items && (
        <>
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              if (!locked && title.trim())
                start(createRequest(scope, title.trim()));
            }}
          >
            <label className="grid min-w-0 flex-1 basis-60 gap-2 text-sm font-medium">
              {bots.itemTitle}
              <Input
                value={title}
                maxLength={TITLE_LIMIT}
                disabled={locked}
                onChange={(event) => setTitle(event.target.value)}
              />
            </label>
            <Button
              type="submit"
              className="min-h-11 sm:min-h-9"
              disabled={locked || !title.trim()}
            >
              {bots.itemCreate}
            </Button>
          </form>
          {items.length === 0 && (
            <p className="text-muted-foreground text-sm">{bots.itemsEmpty}</p>
          )}
          <ItemGroup
            title={bots.itemsAsked}
            items={asked}
            disabled={locked}
            onMove={move}
          />
          <ItemGroup
            title={bots.itemsOpen}
            items={open}
            disabled={locked}
            onMove={move}
          />
          <ItemGroup
            title={bots.itemsClosed}
            items={closed}
            disabled={locked}
            onMove={move}
          />
        </>
      )}
    </div>
  );
}

export function BotItems({ url, bot }: { url: string; bot: Bot }) {
  const {
    t: { bots },
  } = useI18n();
  const panel = useId();
  const [open, setOpen] = useState(false);
  const [held, setHeld] = useState(bot.held);
  const [holds, setHolds] = useState(0);
  const [loaded, setLoaded] = useState<string>();
  if (held !== bot.held) {
    setHeld(bot.held);
    if (bot.held) setHolds(holds + 1);
  }
  const scope = JSON.stringify([
    url,
    bot.bot,
    bot.route,
    bot.config_version,
    holds,
  ]);
  return (
    <section aria-label={bots.items} className="rounded-lg border">
      <Button
        variant="ghost"
        className="min-h-11 w-full justify-start sm:min-h-9"
        aria-expanded={open}
        aria-controls={panel}
        onClick={() => setOpen(!open)}
      >
        <ChevronRight
          aria-hidden
          className={cn("transition-transform", open && "rotate-90")}
        />
        {bots.items}
      </Button>
      <div
        id={panel}
        hidden={!open}
        className="max-h-[45dvh] overflow-y-auto border-t p-3"
      >
        <ItemPanel
          key={scope}
          url={url}
          bot={bot}
          discarded={loaded !== undefined && loaded !== scope}
          onLoad={() => setLoaded(scope)}
        />
      </div>
    </section>
  );
}

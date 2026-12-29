"use client";

import { BotIcon } from "lucide-react";
import { type RefObject, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  type Bot,
  BotDeskError,
  handoff,
  isDenied,
  listBots,
} from "@/core/bots/api";
import { useBotDeskUrl } from "@/core/bots/use-bot-desk-url";
import { useI18n } from "@/core/i18n/hooks";

type Target = Pick<Bot, "route" | "bot" | "display_name">;
type Preview = { id: string; target: Target; text: string };

async function destinations(
  url: string,
  signal: AbortSignal,
): Promise<Target[]> {
  const bots = await listBots(url, signal);
  return bots
    .filter(
      (bot) =>
        !bot.deleting && bot.phase !== "deleting" && bot.phase !== "blocked",
    )
    .map(({ bot, route, display_name }) => ({ bot, route, display_name }));
}

function nameOf(target: Target) {
  return target.display_name
    ? target.display_name + " · " + target.bot
    : target.bot;
}

type MessageScope = { messagesRef?: RefObject<HTMLDivElement | null> };

function selectedExcerpt(root: HTMLDivElement | null | undefined) {
  const selection = window.getSelection();
  if (!root || selection?.rangeCount !== 1 || selection.isCollapsed) return "";
  const range = selection.getRangeAt(0);
  const node = range.startContainer;
  const parent = node.parentElement;
  if (
    node !== range.endContainer ||
    node.nodeType !== Node.TEXT_NODE ||
    !parent ||
    !root.contains(node) ||
    !parent.closest(
      ".is-user > div > div > .break-words.whitespace-pre-wrap, [data-assistant-turn] .is-assistant > div > .my-3 :is(p,li,h1,h2,h3,h4,h5,h6)",
    ) ||
    parent.closest(
      'a,button,textarea,input,select,[contenteditable],[hidden],[inert],[aria-hidden="true"],.sr-only,[role="button"],[role="textbox"]',
    ) ||
    !parent.checkVisibility?.({
      checkOpacity: true,
      checkVisibilityCSS: true,
      contentVisibilityAuto: true,
    })
  )
    return "";
  const bounds = root.getBoundingClientRect();
  const rects = Array.from(range.getClientRects());
  if (
    !rects.length ||
    !rects.every(
      (rect) =>
        rect.width > 0 &&
        rect.height > 0 &&
        rect.bottom > Math.max(bounds.top, 0) &&
        rect.top < Math.min(bounds.bottom, window.innerHeight) &&
        rect.right > Math.max(bounds.left, 0) &&
        rect.left < Math.min(bounds.right, window.innerWidth),
    )
  )
    return "";
  return range.toString().trim();
}

export function BotHandoff({ messagesRef }: MessageScope) {
  const url = useBotDeskUrl();
  return url ? (
    <HandoffDialog key={url} url={url} messagesRef={messagesRef} />
  ) : null;
}

function HandoffDialog({ url, messagesRef }: { url: string } & MessageScope) {
  const {
    t: { bots },
  } = useI18n();
  const [excerpt, setExcerpt] = useState<string>();
  return (
    <Dialog
      open={excerpt !== undefined}
      onOpenChange={(open) =>
        setExcerpt(open ? selectedExcerpt(messagesRef?.current) : undefined)
      }
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={bots.handoff}
          title={bots.handoff}
          onMouseDown={(event) => {
            if (event.button === 0 && !window.getSelection()?.isCollapsed)
              event.preventDefault();
          }}
        >
          <BotIcon aria-hidden />
        </Button>
      </DialogTrigger>
      {excerpt !== undefined && (
        <HandoffContent
          url={url}
          excerpt={excerpt}
          close={() => setExcerpt(undefined)}
        />
      )}
    </Dialog>
  );
}

function HandoffContent({
  url,
  excerpt,
  close,
}: {
  url: string;
  excerpt: string;
  close: () => void;
}) {
  const {
    t: { bots },
  } = useI18n();
  const [targets, setTargets] = useState<Target[]>();
  const [route, setRoute] = useState("");
  const [draft, setDraft] = useState(excerpt);
  const [preview, setPreview] = useState<Preview>();
  const [status, setStatus] = useState<
    | "ready"
    | "offline"
    | "sending"
    | "changed"
    | "rejected"
    | "denied"
    | "unknown"
    | "sent"
  >("ready");
  const active = useRef<AbortController | null>(null);
  const target = targets?.find((item) => item.route === route);
  const pending = status === "sending";
  const uncertain = status === "unknown";
  function hideDenied() {
    setTargets(undefined);
    setPreview(undefined);
    setStatus("denied");
  }
  useEffect(() => {
    const request = new AbortController();
    active.current = request;
    void destinations(
      url,
      AbortSignal.any([request.signal, AbortSignal.timeout(15000)]),
    )
      .then(
        (items) => {
          if (!request.signal.aborted) setTargets(items);
        },
        (error: unknown) => {
          if (!request.signal.aborted)
            setStatus(isDenied(url, error) ? "denied" : "offline");
        },
      )
      .finally(() => {
        if (active.current === request) active.current = null;
      });
    return () => active.current?.abort();
  }, [url]);

  async function send() {
    if (!preview || active.current || (!uncertain && status !== "ready"))
      return;
    const request = new AbortController();
    active.current = request;
    const signal = AbortSignal.any([
      request.signal,
      AbortSignal.timeout(15000),
    ]);
    setStatus("sending");
    let attempted = false;
    try {
      const current = await destinations(url, signal);
      signal.throwIfAborted();
      const { id, text, target } = preview;
      if (
        !current.some(
          (item) =>
            item.bot === target.bot &&
            item.route === target.route &&
            item.display_name === target.display_name,
        )
      ) {
        setStatus(uncertain ? "unknown" : "changed");
        return;
      }
      attempted = true;
      const receipt = await handoff(url, target, id, text, signal);
      signal.throwIfAborted();
      setStatus(receipt.bot === target.bot ? "sent" : "unknown");
    } catch (error) {
      if (request.signal.aborted) return;
      if (isDenied(url, error)) {
        hideDenied();
      } else if (
        attempted &&
        error instanceof BotDeskError &&
        (error.status === 400 || error.status === 409)
      ) {
        setStatus("rejected");
      } else {
        setStatus(attempted || uncertain ? "unknown" : "offline");
      }
    } finally {
      if (active.current === request) active.current = null;
    }
  }

  return (
    <DialogContent
      className="max-h-[90dvh] overflow-y-auto"
      showCloseButton={!pending}
      onEscapeKeyDown={(event) => {
        if (pending) event.preventDefault();
      }}
      onInteractOutside={(event) => {
        if (pending) event.preventDefault();
      }}
    >
      <DialogHeader>
        <DialogTitle>{bots.handoff}</DialogTitle>
        <DialogDescription>{bots.handoffScope}</DialogDescription>
      </DialogHeader>
      {preview ? (
        <div className="grid min-w-0 gap-3 text-sm">
          <p className="font-medium wrap-anywhere">
            {bots.handoffTarget}: {nameOf(preview.target)}
          </p>
          <p
            dir="auto"
            className="bg-muted max-h-60 overflow-y-auto rounded-md p-3 wrap-anywhere whitespace-pre-wrap"
          >
            {preview.text}
          </p>
        </div>
      ) : targets?.length ? (
        <>
          <label className="grid min-w-0 gap-2 text-sm font-medium">
            {bots.handoffTarget}
            <select
              className="bg-background h-10 min-w-0 rounded-md border px-2"
              value={route}
              onChange={(event) => setRoute(event.target.value)}
            >
              <option value="" disabled>
                {bots.chooseTarget}
              </option>
              {targets.map((item) => (
                <option key={item.route} value={item.route}>
                  {nameOf(item)}
                </option>
              ))}
            </select>
          </label>
          <label className="grid gap-2 text-sm font-medium">
            {bots.handoffExcerpt}
            <Textarea
              autoComplete="off"
              spellCheck={false}
              className="max-h-60 min-h-28"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
            />
          </label>
          {draft.length > 1500 && (
            <p role="alert" className="text-destructive text-sm">
              {bots.handoffLimit}
            </p>
          )}
        </>
      ) : targets ? (
        <p role="status">{bots.handoffEmpty}</p>
      ) : status === "ready" ? (
        <Skeleton className="h-28" />
      ) : null}
      {status === "sent" && <p role="status">{bots.handoffDone}</p>}
      {(status === "rejected" || status === "denied") && (
        <p role="alert" className="text-destructive text-sm">
          {status === "denied" ? bots.denied : bots.handoffRejected}
        </p>
      )}
      {(status === "offline" || status === "changed" || uncertain) && (
        <p className="text-destructive text-sm" role="alert">
          {uncertain
            ? bots.handoffUnknown
            : status === "changed"
              ? bots.handoffChanged
              : bots.offline}
        </p>
      )}
      <DialogFooter>
        <Button variant="outline" disabled={pending} onClick={close}>
          {status === "ready" ? bots.cancel : bots.handoffClose}
        </Button>
        {!preview && !!targets?.length && (
          <Button
            disabled={!target || !draft.trim() || draft.length > 1500}
            onClick={() => {
              if (target)
                setPreview({
                  target,
                  text: draft.trim(),
                  id: crypto.randomUUID(),
                });
            }}
          >
            {bots.handoffReview}
          </Button>
        )}
        {preview && status === "ready" && (
          <Button variant="outline" onClick={() => setPreview(undefined)}>
            {bots.handoffBack}
          </Button>
        )}
        {preview && (status === "ready" || pending || uncertain) && (
          <Button disabled={pending} onClick={() => void send()}>
            {pending
              ? bots.handoffPending
              : uncertain
                ? bots.retry
                : bots.handoffSend}
          </Button>
        )}
      </DialogFooter>
    </DialogContent>
  );
}

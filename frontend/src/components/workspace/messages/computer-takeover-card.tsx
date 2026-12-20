"use client";

import {
  CheckCircle2Icon,
  HandIcon,
  Loader2Icon,
  MonitorIcon,
  UndoIcon,
} from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useMaybeComputerView } from "@/components/workspace/computer/context";
import { canRequestComputerTakeover } from "@/core/computer/stream-state";
import {
  findComputerTakeoverOption,
  type ComputerTakeoverOptionId,
} from "@/core/computer/takeover";
import { useI18n } from "@/core/i18n/hooks";
import {
  createHumanInputOptionResponse,
  createHumanInputTextResponse,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import { cn } from "@/lib/utils";

import type { HumanInputSubmitResult } from "./human-input-card";
import { MarkdownContent } from "./markdown-content";
import { createMarkdownLinkComponent } from "./markdown-link";

/** Answer texts the backend sends with its options, used if one is missing. */
const FALLBACK_ANSWERS: Record<ComputerTakeoverOptionId, string> = {
  done: "I finished the manual step; continue.",
  cancel: "Cancel the desktop task.",
};

export function buildComputerTakeoverResponse(
  request: HumanInputRequest,
  id: ComputerTakeoverOptionId,
): HumanInputResponse {
  const option = findComputerTakeoverOption(request, id);
  return option
    ? createHumanInputOptionResponse(request, option)
    : createHumanInputTextResponse(request, FALLBACK_ANSWERS[id]);
}

/**
 * The card for a `human_input_request` with source `computer_takeover`.
 *
 * Take over and Release drive the shared live desktop stream; Done and Cancel
 * answer the request through the same submit path as every other human input
 * card, which starts the next run. Answering first returns control, because
 * the agent cannot observe the desktop while a person holds it.
 */
export function ComputerTakeoverCard({
  request,
  disabled = false,
  pending = false,
  answeredResponse = null,
  threadId,
  onSubmit,
}: {
  request: HumanInputRequest;
  disabled?: boolean;
  pending?: boolean;
  answeredResponse?: HumanInputResponse | null;
  threadId?: string;
  onSubmit?: (
    response: HumanInputResponse,
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
}) {
  const { t } = useI18n();
  const copy = t.computerUse.takeover;
  const titleId = useId();
  const markdownComponents = useMemo(
    () => ({ a: createMarkdownLinkComponent(threadId) }),
    [threadId],
  );
  const view = useMaybeComputerView();
  const readOnly = !onSubmit;
  const answered = Boolean(answeredResponse);
  const [waiting, setWaiting] = useState(false);
  const [releaseFailed, setReleaseFailed] = useState(false);
  const unavailable = disabled || pending || answered || readOnly;
  const closed = unavailable || waiting;
  const answering = useRef(false);
  useEffect(() => {
    // An acknowledgement for a retired card must not start a new run.
    return () => {
      answering.current = false;
    };
  }, [request.request_id, threadId, unavailable]);

  const session = view?.session ?? null;
  const streamState = view?.stream.state;
  const you = streamState?.status === "open" && streamState.you;
  const liveAvailable = Boolean(view?.liveAvailable);
  // Only offer takeover where the stream can grant it.
  const takeoverSupported =
    liveAvailable &&
    !(
      streamState?.status === "open" &&
      streamState.controller !== null &&
      !streamState.humanInput
    );
  const canTakeOver =
    !closed &&
    takeoverSupported &&
    !you &&
    !(streamState?.takeoverPending ?? false) &&
    // Before the panel connects the request is queued until `hello`.
    (streamState?.status !== "open" ||
      streamState.controller === null ||
      canRequestComputerTakeover(streamState));

  const desktopNote = you
    ? copy.youHaveControl
    : session && !session.active
      ? copy.sessionInactive
      : session?.active && !liveAvailable
        ? // Only the local driver runs on the DeerFlow host; a remote
          // desktop without a stream cannot be reached by the user at all.
          session.backend === "local_cua_driver"
          ? copy.instructionsUnavailable
          : copy.instructionsStreamDisabled
        : copy.instructions;

  const answer = async (id: ComputerTakeoverOptionId) => {
    if (closed || answering.current || !onSubmit) {
      return;
    }
    answering.current = true;
    setWaiting(true);
    setReleaseFailed(false);
    try {
      // Even before hello the provider may have queued a takeover.
      const released = !view || (await view.release());
      if (!answering.current) return;
      if (!released) {
        setReleaseFailed(true);
        return;
      }
      await onSubmit(buildComputerTakeoverResponse(request, id));
    } finally {
      answering.current = false;
      setWaiting(false);
    }
  };

  const answeredLabel = answeredResponse
    ? answeredResponse.response_kind === "option" &&
      answeredResponse.option_id === "cancel"
      ? copy.answeredCancel
      : answeredResponse.response_kind === "option" &&
          answeredResponse.option_id === "done"
        ? copy.answeredDone
        : t.humanInput.answeredValue(answeredResponse.value)
    : null;
  const statusLabel = answeredResponse
    ? t.humanInput.answered
    : pending || waiting
      ? t.humanInput.pending
      : readOnly
        ? t.humanInput.readOnly
        : null;

  return (
    <section
      aria-labelledby={titleId}
      className="border-border bg-card/70 text-card-foreground rounded-lg border p-4 shadow-xs"
      data-testid="computer-takeover-card"
    >
      <div className="flex items-start gap-3">
        <div className="bg-primary/10 text-primary mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md">
          <MonitorIcon className="size-4" />
        </div>
        <div className="min-w-0 flex-1 space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 space-y-1">
              <h2 className="text-sm leading-5 font-medium" id={titleId}>
                {copy.title}
              </h2>
              {!answered && !readOnly ? (
                <p
                  className="text-muted-foreground text-sm leading-6"
                  aria-live="polite"
                  data-testid="computer-takeover-note"
                >
                  {releaseFailed ? copy.releaseFailed : desktopNote}
                </p>
              ) : null}
            </div>
            {statusLabel ? (
              <Badge
                className={cn(
                  "h-6 rounded-md px-2",
                  (pending || waiting) && "gap-1.5",
                  answeredResponse &&
                    "border-primary/20 bg-primary/10 text-primary",
                )}
                variant={answeredResponse ? "outline" : "secondary"}
              >
                {pending || waiting ? (
                  <Loader2Icon className="size-3 animate-spin" />
                ) : null}
                {answeredResponse ? (
                  <CheckCircle2Icon className="size-3" />
                ) : null}
                {statusLabel}
              </Badge>
            ) : null}
          </div>

          <div className="text-foreground text-sm leading-6">
            <MarkdownContent
              content={request.question}
              isLoading={false}
              components={markdownComponents}
            />
          </div>

          {answeredLabel ? (
            <p className="text-muted-foreground text-sm" aria-live="polite">
              {answeredLabel}
            </p>
          ) : readOnly ? null : (
            <div className="flex flex-wrap items-center gap-2">
              {takeoverSupported ? (
                you ? (
                  <Button
                    disabled={closed}
                    type="button"
                    variant="outline"
                    onClick={() => view?.release()}
                  >
                    <UndoIcon className="size-4" />
                    {copy.release}
                  </Button>
                ) : (
                  <Button
                    disabled={!canTakeOver}
                    type="button"
                    variant="outline"
                    onClick={() => view?.requestTakeover()}
                  >
                    {streamState?.takeoverPending ? (
                      <Loader2Icon className="size-4 animate-spin" />
                    ) : (
                      <HandIcon className="size-4" />
                    )}
                    {copy.takeOver}
                  </Button>
                )
              ) : null}
              <span className="flex-1" />
              <Button
                disabled={closed}
                type="button"
                variant="ghost"
                onClick={() => void answer("cancel")}
              >
                {copy.cancel}
              </Button>
              <Button
                className="min-w-24"
                disabled={closed}
                type="button"
                variant="default"
                onClick={() => void answer("done")}
              >
                {pending || waiting ? (
                  <Loader2Icon className="size-4 animate-spin" />
                ) : null}
                {copy.done}
              </Button>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}

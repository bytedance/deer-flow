"use client";

import {
  ChevronDownIcon,
  ChevronUpIcon,
  HandIcon,
  Loader2Icon,
  MonitorIcon,
  MonitorOffIcon,
  PowerIcon,
  RefreshCwIcon,
  UndoIcon,
  XIcon,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent,
  type MouseEvent,
  type RefObject,
} from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  COMPUTER_SCROLL_PIXELS_PER_LINE,
  decideComputerKeyInput,
  normalizeContainedPoint,
  wheelDeltaToPixels,
  wheelToScrollStep,
} from "@/core/computer/input";
import {
  buildClickMessage,
  buildScrollMessage,
  buildTextMessages,
  COMPUTER_PASTE_MAX_LENGTH,
  type ComputerMouseButton,
} from "@/core/computer/protocol";
import { canRequestComputerTakeover } from "@/core/computer/stream-state";
import { useI18n } from "@/core/i18n/hooks";
import { isIMEComposing } from "@/lib/ime";
import { cn } from "@/lib/utils";

import { useMaybeComputerView, type ComputerViewContextValue } from "./context";
import { useComputerFrameUrl } from "./use-computer-stream";

/** How long a click waits for a second or third click to join it. */
export const COMPUTER_CLICK_SETTLE_MS = 250;
/** Minimum spacing of scroll steps sent to the desktop. */
export const COMPUTER_SCROLL_THROTTLE_MS = 120;

// Slow wheel ticks can be smaller than one desktop line. Only carry that
// fraction into a later gesture if it continues in the same direction.
function wheelRemainderAfterPause(pending: number, delta: number) {
  return Math.abs(pending) < COMPUTER_SCROLL_PIXELS_PER_LINE &&
    Math.sign(pending) === Math.sign(delta)
    ? pending
    : 0;
}

/** `m:ss`, or `h:mm:ss` from one hour. */
export function formatComputerLease(milliseconds: number) {
  const total = Math.max(0, Math.floor(milliseconds / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const ss = String(seconds).padStart(2, "0");
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, "0")}:${ss}`
    : `${minutes}:${ss}`;
}

function useNow(active: boolean) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) {
      return;
    }
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

/**
 * The thread's desktop session, shown inline at the end of the conversation
 * while a session is active. Renders nothing outside a `ComputerViewProvider`
 * or without an active session.
 */
export function ComputerSessionPanel({ className }: { className?: string }) {
  const view = useMaybeComputerView();
  if (!view?.session?.active) {
    return null;
  }
  return <ComputerSessionPanelContent className={className} view={view} />;
}

function ComputerSessionPanelContent({
  className,
  view,
}: {
  className?: string;
  view: ComputerViewContextValue;
}) {
  const { t } = useI18n();
  const copy = t.computerUse.panel;
  const titleId = useId();
  const bodyId = useId();
  const releaseButtonRef = useRef<HTMLButtonElement | null>(null);
  const { session, stream, liveAvailable, expanded } = view;
  const state = stream.state;
  const connected = state.status === "open";
  const controller =
    connected && state.controller ? state.controller : session?.controller;
  const you = connected && state.you;
  const controllerLabel = you
    ? copy.controller.you
    : controller === "human"
      ? copy.controller.human
      : controller === "agent"
        ? copy.controller.agent
        : controller === "idle"
          ? copy.controller.idle
          : copy.controller.unknown;

  const leaseExpiresAt =
    session?.leaseExpiresInSeconds != null
      ? view.sessionUpdatedAt + session.leaseExpiresInSeconds * 1000
      : state.leaseExpiresAt;
  const now = useNow(leaseExpiresAt !== null);
  // Before `hello` the client cannot know whether takeover is supported.
  const helloReceived = connected && state.controller !== null;
  const showTakeoverControls =
    liveAvailable && expanded && (!helloReceived || state.humanInput);

  return (
    <section
      ref={view.registerPanel}
      aria-labelledby={titleId}
      className={cn(
        "border-border bg-card/70 text-card-foreground w-full rounded-lg border shadow-xs",
        className,
      )}
      data-testid="computer-session-panel"
    >
      <header className="flex flex-wrap items-center gap-2 px-3 py-2">
        <MonitorIcon className="text-muted-foreground size-4 shrink-0" />
        <h2 className="text-sm font-medium" id={titleId}>
          {copy.title}
        </h2>
        <Badge
          variant={you ? "default" : "secondary"}
          data-testid="computer-controller"
        >
          {controllerLabel}
        </Badge>
        {leaseExpiresAt !== null ? (
          <span className="text-muted-foreground font-mono text-xs tabular-nums">
            {copy.leaseRemaining(formatComputerLease(leaseExpiresAt - now))}
          </span>
        ) : null}
        <span className="flex-1" />
        {showTakeoverControls ? (
          you ? (
            <Button
              ref={releaseButtonRef}
              size="sm"
              type="button"
              variant="default"
              onClick={view.release}
            >
              <UndoIcon className="size-4" />
              {copy.release}
            </Button>
          ) : (
            <Button
              disabled={!canRequestComputerTakeover(state)}
              size="sm"
              type="button"
              variant="outline"
              onClick={view.requestTakeover}
            >
              {state.takeoverPending ? (
                <Loader2Icon className="size-4 animate-spin" />
              ) : (
                <HandIcon className="size-4" />
              )}
              {state.takeoverPending ? copy.takingOver : copy.takeOver}
            </Button>
          )
        ) : null}
        <Button
          disabled={view.ending}
          size="sm"
          type="button"
          variant="ghost"
          className="text-destructive hover:text-destructive"
          onClick={() => {
            // Ending the session is the kill switch; it is not confirmed.
            void view.endSession();
          }}
        >
          {view.ending ? (
            <Loader2Icon className="size-4 animate-spin" />
          ) : (
            <PowerIcon className="size-4" />
          )}
          {view.ending ? copy.ending : copy.endSession}
        </Button>
        <Button
          aria-controls={bodyId}
          aria-expanded={expanded}
          aria-label={expanded ? copy.collapse : copy.expand}
          size="icon-sm"
          type="button"
          variant="ghost"
          onClick={() => view.setExpanded(!expanded)}
        >
          {expanded ? <ChevronUpIcon /> : <ChevronDownIcon />}
        </Button>
      </header>
      {expanded ? (
        <div className="border-t px-3 pt-2 pb-3" id={bodyId}>
          {liveAvailable ? (
            <ComputerLiveStage
              releaseButtonRef={releaseButtonRef}
              view={view}
            />
          ) : (
            <div
              className="flex flex-col items-center gap-1 py-6 text-center"
              data-testid="computer-live-unavailable"
            >
              <MonitorOffIcon className="text-muted-foreground mb-1 size-6" />
              <p className="text-sm font-medium">{copy.unavailableTitle}</p>
              <p className="text-muted-foreground max-w-md text-sm">
                {session?.backend === "local_cua_driver"
                  ? copy.unavailableLocal
                  : copy.unavailableStream}
              </p>
            </div>
          )}
        </div>
      ) : null}
    </section>
  );
}

function ComputerLiveStage({
  view,
  releaseButtonRef,
}: {
  view: ComputerViewContextValue;
  releaseButtonRef: RefObject<HTMLButtonElement | null>;
}) {
  const { t } = useI18n();
  const copy = t.computerUse.panel;
  const hintId = useId();
  const { stream } = view;
  const { state, sendInput } = stream;
  const frameUrl = useComputerFrameUrl(stream.frames);
  const you = state.status === "open" && state.you;
  const stageRef = useRef<HTMLDivElement | null>(null);
  const imageRef = useRef<HTMLImageElement | null>(null);
  const [pasteNotice, setPasteNotice] = useState<string | null>(null);
  const pendingClickRef = useRef<{
    point: { nx: number; ny: number };
    count: number;
    timer: number;
  } | null>(null);

  const pointOf = useCallback((clientX: number, clientY: number) => {
    const image = imageRef.current;
    if (!image) {
      return null;
    }
    return normalizeContainedPoint(
      {
        rect: image.getBoundingClientRect(),
        naturalWidth: image.naturalWidth,
        naturalHeight: image.naturalHeight,
      },
      clientX,
      clientY,
    );
  }, []);

  const flushPendingClick = useCallback(() => {
    const pending = pendingClickRef.current;
    if (!pending) {
      return;
    }
    window.clearTimeout(pending.timer);
    pendingClickRef.current = null;
    sendInput(buildClickMessage(pending.point, "left", pending.count));
  }, [sendInput]);

  const dropPendingClick = useCallback(() => {
    const pending = pendingClickRef.current;
    if (pending) {
      window.clearTimeout(pending.timer);
      pendingClickRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (!you) {
      // Input never outlives control; a queued click is discarded.
      dropPendingClick();
      setPasteNotice(null);
      return;
    }
    stageRef.current?.focus({ preventScroll: true });
  }, [dropPendingClick, you]);

  useEffect(() => dropPendingClick, [dropPendingClick]);

  const handleClick = (event: MouseEvent<HTMLDivElement>) => {
    if (!you) {
      return;
    }
    const detail = Math.max(1, event.detail);
    const pending = pendingClickRef.current;
    if (pending && detail > 1) {
      // The browser counts multi-clicks; join them into one desktop click.
      window.clearTimeout(pending.timer);
      pending.count = Math.min(detail, 3);
      pending.timer = window.setTimeout(
        flushPendingClick,
        COMPUTER_CLICK_SETTLE_MS,
      );
      return;
    }
    flushPendingClick();
    const point = pointOf(event.clientX, event.clientY);
    if (!point) {
      return;
    }
    pendingClickRef.current = {
      point,
      count: 1,
      timer: window.setTimeout(flushPendingClick, COMPUTER_CLICK_SETTLE_MS),
    };
  };

  const sendImmediateClick = (
    event: MouseEvent<HTMLDivElement>,
    button: ComputerMouseButton,
  ) => {
    if (!you) {
      return;
    }
    event.preventDefault();
    flushPendingClick();
    const point = pointOf(event.clientX, event.clientY);
    if (point) {
      sendInput(buildClickMessage(point, button, 1));
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const decision = decideComputerKeyInput({
      controlling: you,
      editableTarget: false,
      composing: isIMEComposing(event),
      key: event.key,
      metaKey: event.metaKey,
      ctrlKey: event.ctrlKey,
      altKey: event.altKey,
      shiftKey: event.shiftKey,
    });
    if (!decision) {
      return;
    }
    event.stopPropagation();
    if (decision.kind === "paste") {
      // The browser follows up with a `paste` event carrying the clipboard.
      return;
    }
    event.preventDefault();
    if (decision.kind === "leave") {
      releaseButtonRef.current?.focus();
      return;
    }
    // The click may be what focuses the field receiving this input.
    flushPendingClick();
    sendInput(decision.message);
  };

  const handlePaste = (event: ClipboardEvent<HTMLDivElement>) => {
    if (!you) {
      return;
    }
    event.preventDefault();
    const text = event.clipboardData.getData("text/plain");
    if (!text) {
      return;
    }
    if (text.length > COMPUTER_PASTE_MAX_LENGTH) {
      setPasteNotice(copy.pasteTooLong(COMPUTER_PASTE_MAX_LENGTH));
      return;
    }
    setPasteNotice(null);
    flushPendingClick();
    for (const message of buildTextMessages(text)) {
      if (!sendInput(message)) {
        break;
      }
    }
  };

  // React wheel listeners are passive; bind a native one so scrolling the
  // desktop does not also scroll the conversation. Steps are throttled, with
  // lines accumulated in between, because each one is a desktop round-trip.
  useEffect(() => {
    const element = stageRef.current;
    if (!element || !you) {
      return;
    }
    let timer: number | null = null;
    let lastSentAt = Number.NEGATIVE_INFINITY;
    let lastWheelAt = Number.NEGATIVE_INFINITY;
    let pendingX = 0;
    let pendingY = 0;
    let pendingPoint: { nx: number; ny: number } | null = null;
    const flush = () => {
      timer = null;
      const step = wheelToScrollStep(pendingX, pendingY);
      if (!step) {
        return;
      }
      pendingX -= step.consumedX;
      pendingY -= step.consumedY;
      lastSentAt = performance.now();
      sendInput(
        buildScrollMessage(
          pendingPoint ?? { nx: 0.5, ny: 0.5 },
          step.direction,
          step.amount,
        ),
      );
    };
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      event.stopPropagation();
      flushPendingClick();
      const now = performance.now();
      const dx = wheelDeltaToPixels(event.deltaX, event.deltaMode);
      const dy = wheelDeltaToPixels(event.deltaY, event.deltaMode);
      // Measure inactivity between inputs, even when no line was sent.
      if (now - lastWheelAt >= COMPUTER_SCROLL_THROTTLE_MS) {
        pendingX = wheelRemainderAfterPause(pendingX, dx);
        pendingY = wheelRemainderAfterPause(pendingY, dy);
      }
      lastWheelAt = now;
      pendingX += dx;
      pendingY += dy;
      pendingPoint = pointOf(event.clientX, event.clientY) ?? pendingPoint;
      timer ??= window.setTimeout(
        flush,
        Math.max(0, lastSentAt + COMPUTER_SCROLL_THROTTLE_MS - now),
      );
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => {
      element.removeEventListener("wheel", onWheel);
      if (timer !== null) {
        window.clearTimeout(timer);
      }
    };
  }, [flushPendingClick, pointOf, sendInput, you]);

  const failure =
    state.status === "closed" && state.closedReason
      ? state.closedReason === "handshake_timeout"
        ? copy.handshakeTimeout
        : copy.connectionFailed
      : null;
  const helloReceived = state.status === "open" && state.controller !== null;
  const hint = you
    ? copy.controlHint
    : helloReceived
      ? state.humanInput
        ? copy.takeOverHint
        : copy.viewOnly
      : null;
  const rejection = state.rejection;

  return (
    <div className="flex flex-col gap-2">
      {failure ? (
        <div
          className="flex flex-wrap items-center justify-between gap-2"
          role="status"
        >
          <p className="text-sm">{failure}</p>
          {stream.retrying ? (
            <span className="text-muted-foreground flex items-center gap-1 text-sm">
              <Loader2Icon className="size-4 animate-spin" />
              {copy.retrying}
            </span>
          ) : (
            <Button
              size="sm"
              type="button"
              variant="outline"
              onClick={stream.reconnect}
            >
              <RefreshCwIcon className="size-4" />
              {copy.reconnect}
            </Button>
          )}
        </div>
      ) : null}
      {state.status === "ended" ? (
        <div
          className="flex flex-wrap items-center justify-between gap-2"
          role="status"
        >
          <p className="text-sm">{copy.sessionEnded}</p>
          <Button
            size="sm"
            type="button"
            variant="outline"
            onClick={stream.reconnect}
          >
            <RefreshCwIcon className="size-4" />
            {copy.reconnect}
          </Button>
        </div>
      ) : null}
      {rejection || pasteNotice ? (
        <div
          className="bg-secondary/60 flex items-start justify-between gap-2 rounded-md px-3 py-2"
          role="status"
          data-testid="computer-input-notice"
        >
          <p className="text-sm">
            {rejection ? copy.rejected[rejection.reason] : pasteNotice}
          </p>
          <Button
            aria-label={copy.dismiss}
            className="-my-1 shrink-0"
            size="icon-sm"
            type="button"
            variant="ghost"
            onClick={() => {
              setPasteNotice(null);
              stream.dismissRejection();
            }}
          >
            <XIcon />
          </Button>
        </div>
      ) : null}
      <div
        ref={stageRef}
        aria-describedby={hint ? hintId : undefined}
        aria-label={copy.stageLabel}
        className={cn(
          "bg-muted relative aspect-video max-h-[60vh] w-full overflow-hidden rounded-md outline-none select-none",
          you && "ring-ring cursor-default ring-2",
        )}
        data-testid="computer-stage"
        role={you ? "application" : "group"}
        tabIndex={you ? 0 : -1}
        onAuxClick={(event) => {
          if (event.button === 1) {
            sendImmediateClick(event, "middle");
          }
        }}
        onClick={handleClick}
        onContextMenu={(event) => sendImmediateClick(event, "right")}
        onKeyDown={handleKeyDown}
        onMouseDown={(event) => {
          if (!you) {
            return;
          }
          // Keep focus on the stage and avoid selecting page text.
          event.preventDefault();
          stageRef.current?.focus({ preventScroll: true });
        }}
        onPaste={handlePaste}
      >
        {frameUrl ? (
          <img
            ref={imageRef}
            alt={copy.frameAlt}
            className="absolute inset-0 size-full object-contain"
            draggable={false}
            src={frameUrl}
          />
        ) : null}
        {!frameUrl && state.status !== "ended" && !failure ? (
          <div className="text-muted-foreground absolute inset-0 flex flex-col items-center justify-center gap-2 text-sm">
            <Loader2Icon className="size-5 animate-spin motion-reduce:animate-none" />
            {state.status === "open" ? copy.waitingForFrame : copy.connecting}
          </div>
        ) : null}
      </div>
      {hint ? (
        <p className="text-muted-foreground text-sm" id={hintId}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

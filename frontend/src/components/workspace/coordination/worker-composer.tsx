"use client";

import { useId, useLayoutEffect, useState } from "react";

import {
  PromptInput,
  PromptInputBody,
  PromptInputFooter,
  PromptInputProvider,
  PromptInputSubmit,
  PromptInputTextarea,
  usePromptInputController,
} from "@/components/ai-elements/prompt-input";
import { Button } from "@/components/ui/button";
import {
  formatWorkerInterruptPrompt,
  workerPauseKey,
  type TaskSummary,
} from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";

import { textOnlyPromptEvents } from "../text-only-prompt-events";

export function useWorkerDrafts() {
  return useState(() => new Map<string, string>());
}

function SyncWorkerDraft({ draft }: { draft: string }) {
  const {
    textInput: { setInput },
  } = usePromptInputController();
  useLayoutEffect(() => {
    // A reply can settle after its keyed provider has remounted.
    setInput(draft);
  }, [draft, setInput]);
  return null;
}

export function WorkerComposer({
  item,
  draftState,
  busy,
  onSubmit,
  onCancel,
  className,
}: {
  item: TaskSummary;
  draftState: ReturnType<typeof useWorkerDrafts>;
  busy: boolean;
  onSubmit: (message: string) => Promise<void>;
  onCancel?: () => void;
  className?: string;
}) {
  const { t } = useI18n();
  const [drafts, setDrafts] = draftState;
  const { task, execution, waiting_for_input: reply } = item;
  const draftKey = reply
    ? workerPauseKey(task.id, execution)
    : JSON.stringify([task.id]);
  const draft = drafts.get(draftKey) ?? "";
  const reopenHintId = useId();
  const replyPromptId = useId();
  const replyPrompt = reply
    ? formatWorkerInterruptPrompt(execution?.pending_input)
    : undefined;
  const inputLabel = reply
    ? t.coordinationTasks.replyToWorker
    : t.coordinationTasks.followUp;
  const showReopenHint =
    !reply && (task.status === "succeeded" || task.status === "failed");

  // A task summary can expose the same clarification before its request ID arrives.
  const provisionalKey =
    reply && execution?.pending_input?.kind === "clarification"
      ? workerPauseKey(task.id, { ...execution, pending_input: null })
      : undefined;
  useLayoutEffect(() => {
    if (
      !provisionalKey ||
      provisionalKey === draftKey ||
      !drafts.has(provisionalKey)
    )
      return;
    setDrafts((current) => {
      const provisional = current.get(provisionalKey);
      if (!provisional) return current;
      const updated = new Map(current);
      updated.delete(provisionalKey);
      if (!updated.has(draftKey)) updated.set(draftKey, provisional);
      return updated;
    });
  }, [draftKey, drafts, provisionalKey, setDrafts]);

  function updateDraft(value: string, submittedText?: string) {
    setDrafts((current) => {
      const previous = current.get(draftKey) ?? "";
      if (
        value === previous ||
        (submittedText !== undefined && submittedText !== previous)
      ) {
        return current;
      }
      const updated = new Map(current);
      if (value) updated.set(draftKey, value);
      else updated.delete(draftKey);
      return updated;
    });
  }

  return (
    <div className={className} {...textOnlyPromptEvents}>
      {showReopenHint && (
        <p id={reopenHintId} className="text-muted-foreground mb-2 text-xs">
          {t.coordinationTasks.sendingReopensWorker}
        </p>
      )}
      {replyPrompt && (
        <p
          id={replyPromptId}
          className="mb-2 max-h-32 overflow-y-auto text-sm break-words whitespace-pre-wrap"
        >
          {replyPrompt}
        </p>
      )}
      <PromptInputProvider key={draftKey} initialInput={draft}>
        <SyncWorkerDraft draft={draft} />
        <PromptInput
          className="bg-background/85 rounded-2xl *:data-[slot='input-group']:rounded-2xl"
          maxFiles={0}
          onSubmit={async ({ text, files }) => {
            const message = text.trim();
            if (!message || files.length || busy)
              throw new Error("Worker input is unavailable");
            await onSubmit(message);
            updateDraft("", text);
          }}
        >
          <PromptInputBody>
            <PromptInputTextarea
              className="max-h-36 min-h-16 text-sm"
              maxLength={16384}
              autoFocus={!reply}
              onChange={(event) => updateDraft(event.currentTarget.value)}
              placeholder={
                reply ? t.coordinationTasks.replyPlaceholder : inputLabel
              }
              aria-label={inputLabel}
              aria-describedby={
                replyPrompt
                  ? replyPromptId
                  : showReopenHint
                    ? reopenHintId
                    : undefined
              }
            />
          </PromptInputBody>
          <PromptInputFooter className="justify-end">
            {reply ? (
              <Button
                type="submit"
                variant="outline"
                size="sm"
                disabled={busy || !draft.trim()}
              >
                {t.coordinationTasks.replyToWorker}
              </Button>
            ) : (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={busy}
                  onClick={() => {
                    updateDraft("");
                    onCancel?.();
                  }}
                >
                  {t.common.cancel}
                </Button>
                <PromptInputSubmit
                  aria-label={t.sidecar.send}
                  className="rounded-full"
                  disabled={busy || !draft.trim()}
                  variant="outline"
                />
              </>
            )}
          </PromptInputFooter>
        </PromptInput>
      </PromptInputProvider>
    </div>
  );
}

import {
  readConversationReferences,
  type ConversationReference,
} from "@/core/conversation-references";
import {
  readSuggestionTemplatePlaceholder,
  type SuggestionTemplatePlaceholder,
} from "@/core/suggestions/placeholders";

const COMPOSER_DRAFT_VERSION = 1;
const COMPOSER_DRAFT_PREFIX = "deerflow:composer-draft:v1";

export type ComposerDraft = {
  text: string;
  skillName: string | null;
  workerInput?: { taskId: string; requestId: string };
  conversationReferences?: ConversationReference[];
  suggestionPlaceholder?: SuggestionTemplatePlaceholder;
};

export type ComposerDraftStorage = Pick<
  Storage,
  "getItem" | "setItem" | "removeItem"
>;

export function getSessionComposerDraftStorage(): ComposerDraftStorage | null {
  try {
    if (typeof window === "undefined") {
      return null;
    }
    return window.sessionStorage;
  } catch {
    return null;
  }
}

export function buildComposerDraftKey({
  userId,
  agentName,
  threadId,
}: {
  userId: string;
  agentName?: string | null;
  threadId: string;
}) {
  return [
    COMPOSER_DRAFT_PREFIX,
    encodeURIComponent(userId ? userId : "anonymous"),
    encodeURIComponent(agentName ?? "lead-agent"),
    encodeURIComponent(threadId),
  ].join(":");
}

export function readComposerDraft(
  storage: ComposerDraftStorage | null | undefined,
  key: string,
): ComposerDraft | null {
  try {
    if (!storage) {
      return null;
    }
    const raw = storage.getItem(key);
    if (!raw) {
      return null;
    }

    const parsed = JSON.parse(raw) as {
      version?: unknown;
      text?: unknown;
      skillName?: unknown;
      conversationReferences?: unknown;
      suggestionPlaceholder?: unknown;
      workerInput?: { taskId?: unknown; requestId?: unknown };
    };
    if (
      parsed.version !== COMPOSER_DRAFT_VERSION ||
      typeof parsed.text !== "string" ||
      !(parsed.skillName === null || typeof parsed.skillName === "string")
    ) {
      return null;
    }

    const references = Array.isArray(parsed.conversationReferences)
      ? readConversationReferences({
          conversation_references: parsed.conversationReferences.map(
            (item: unknown) => {
              if (!item || typeof item !== "object") return null;
              const value = item as Record<string, unknown>;
              return {
                thread_id: value.threadId,
                title: value.title,
                agent_name: value.agentName,
              };
            },
          ),
        })
      : [];
    const suggestionPlaceholder = readSuggestionTemplatePlaceholder(
      parsed.suggestionPlaceholder,
      parsed.text,
    );
    return {
      ...(references.length ? { conversationReferences: references } : {}),
      ...(suggestionPlaceholder ? { suggestionPlaceholder } : {}),
      ...(typeof parsed.workerInput?.taskId === "string" &&
      typeof parsed.workerInput.requestId === "string" &&
      parsed.workerInput.requestId
        ? {
            workerInput: {
              taskId: parsed.workerInput.taskId,
              requestId: parsed.workerInput.requestId,
            },
          }
        : {}),
      text: parsed.text,
      skillName: parsed.skillName,
    };
  } catch {
    return null;
  }
}

export function writeComposerDraft(
  storage: ComposerDraftStorage | null | undefined,
  key: string,
  draft: ComposerDraft,
) {
  try {
    if (!storage) {
      return;
    }
    if (
      !draft.text &&
      !draft.skillName &&
      !draft.conversationReferences?.length
    ) {
      storage.removeItem(key);
      return;
    }

    storage.setItem(
      key,
      JSON.stringify({
        version: COMPOSER_DRAFT_VERSION,
        text: draft.text,
        skillName: draft.skillName,
        workerInput: draft.workerInput,
        ...(draft.conversationReferences?.length
          ? { conversationReferences: draft.conversationReferences }
          : {}),
        suggestionPlaceholder: draft.suggestionPlaceholder,
      }),
    );
  } catch {
    // Browser storage can be disabled or full; drafting must keep working.
  }
}

export function clearComposerDraft(
  storage: ComposerDraftStorage | null | undefined,
  key: string,
) {
  try {
    if (!storage) {
      return;
    }
    storage.removeItem(key);
  } catch {
    // Browser storage can be disabled; sending must keep working.
  }
}

type WorkerDraftReceipt = {
  key: string;
  sentTexts: readonly string[];
  workerInput: NonNullable<ComposerDraft["workerInput"]>;
};

// Session storage changes do not notify a composer reopened in this tab.
const workerReceiptListeners = new Set<(receipt: WorkerDraftReceipt) => void>();

export function onWorkerDraftReceipt(
  listener: (receipt: WorkerDraftReceipt) => void,
) {
  workerReceiptListeners.add(listener);
  return () => {
    workerReceiptListeners.delete(listener);
  };
}

/**
 * Clear a stored draft only while it still holds the text that was sent and
 * has no unfinished template of its own. Identical worker follow-ups can
 * represent separate requests, so their task and request IDs must match.
 * A send can be dispatched after its composer is gone, by which time another
 * composer may have saved a different draft under the same key.
 */
export function retireSentComposerDraft(
  storage: ComposerDraftStorage | null | undefined,
  key: string,
  sentTexts: readonly string[],
  workerInput?: ComposerDraft["workerInput"],
) {
  const stored = readComposerDraft(storage, key);
  if (
    stored &&
    (stored.skillName ||
      stored.suggestionPlaceholder ||
      stored.workerInput?.taskId !== workerInput?.taskId ||
      stored.workerInput?.requestId !== workerInput?.requestId ||
      !sentTexts.includes(stored.text))
  ) {
    return;
  }
  clearComposerDraft(storage, key);
  if (workerInput) {
    for (const notify of workerReceiptListeners)
      notify({ key, sentTexts, workerInput });
  }
}

export function resolveComposerDraft(
  draft: ComposerDraft,
  enabledSkillNames: ReadonlySet<string>,
): ComposerDraft {
  if (!draft.skillName || enabledSkillNames.has(draft.skillName)) {
    return draft;
  }

  return {
    ...draft,
    text: `/${draft.skillName}${draft.text ? ` ${draft.text}` : ""}`,
    skillName: null,
  };
}

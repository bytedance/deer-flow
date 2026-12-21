"use client";

import type { Message } from "@langchain/langgraph-sdk";
import { useQueryClient } from "@tanstack/react-query";
import type { ChatStatus } from "ai";
import {
  AtSignIcon,
  CheckIcon,
  ChevronDownIcon,
  GraduationCapIcon,
  LightbulbIcon,
  Loader2Icon,
  PaperclipIcon,
  PlusIcon,
  RocketIcon,
  SparklesIcon,
  TargetIcon,
  Undo2Icon,
  XIcon,
  ZapIcon,
} from "lucide-react";
import { useSearchParams } from "next/navigation";
import {
  useCallback,
  useId,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ChangeEvent,
  type ComponentProps,
  type ClipboardEvent,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { flushSync } from "react-dom";
import { toast } from "sonner";

import {
  PromptInput,
  PromptInputActionMenu,
  PromptInputActionMenuContent,
  PromptInputActionMenuItem,
  PromptInputActionMenuTrigger,
  PromptInputAttachments,
  PromptInputButton,
  PromptInputFooter,
  PromptInputHeader,
  PromptInputSubmit,
  PromptInputTextarea,
  PromptInputTools,
  usePromptInputAttachments,
  usePromptInputController,
  type PromptInputMessage,
} from "@/components/ai-elements/prompt-input";
import { Button } from "@/components/ui/button";
import { ConfettiButton } from "@/components/ui/confetti-button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenuGroup,
  DropdownMenuLabel,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import type { Agent } from "@/core/agents/types";
import { fetch } from "@/core/api/fetcher";
import { useAuth } from "@/core/auth/AuthProvider";
import { getBackendBaseURL } from "@/core/config";
import {
  buildConversationReferenceMetadata,
  type ConversationReference,
} from "@/core/conversation-references";
import {
  MAX_WORKER_REFERENCES,
  type WorkerReference,
} from "@/core/coordination/references";
import {
  extensionMentionId,
  MAX_EXTENSION_MENTIONS,
} from "@/core/extensions/mentions";
import { useConversationReferencesCapability } from "@/core/features/hooks";
import { useI18n } from "@/core/i18n/hooks";
import { polishInputDraft } from "@/core/input-polish/api";
import {
  isHiddenFromUIMessage,
  type FileInMessage,
} from "@/core/messages/utils";
import { useModels } from "@/core/models/hooks";
import {
  getReasoningEffortOptions,
  getResolvedMode,
  type InputMode,
  isThinkingRequired,
  type ReasoningEffortValue,
  reasoningEffortForMode,
  resolveReasoningEffort,
  supportsThinking as modelSupportsThinking,
} from "@/core/models/reasoning";
import { attachProjectDocument } from "@/core/projects/api";
import {
  retireProjectAttachments,
  useStagedProjectAttachments,
} from "@/core/projects/composer-attach";
import {
  getSavedContextSnapshot,
  getThreadEffortOverride,
  getThreadModelSnapshot,
  reconcileThreadEffort,
  subscribe,
} from "@/core/settings/store";
import {
  buildReferenceMessageMetadata,
  type SidecarContext,
} from "@/core/sidecar";
import { parseSlashSkillReference } from "@/core/skills";
import { useSkills } from "@/core/skills/hooks";
import { DEFAULT_MAX_SUGGESTIONS } from "@/core/suggestions/api";
import { useSuggestionsConfig } from "@/core/suggestions/hooks";
import {
  moveSuggestionTemplatePlaceholder,
  moveSuggestionTemplatePlaceholderThroughEdits,
  SuggestionTemplateEditHistory,
  type SuggestionTemplatePlaceholder,
} from "@/core/suggestions/placeholders";
import type { AgentThreadContext, GoalState } from "@/core/threads";
import { compactThreadContext } from "@/core/threads/api";
import {
  buildComposerDraftKey,
  clearComposerDraft,
  getSessionComposerDraftStorage,
  readComposerDraft,
  resolveComposerDraft,
  retireSentComposerDraft,
  type ComposerDraft,
  writeComposerDraft,
} from "@/core/threads/composer-draft";
import type { SendMessageOptions } from "@/core/threads/hooks";
import type { RunInputMode } from "@/core/threads/run-inputs";
import {
  threadTokenUsageQueryKey,
  type ContextUsageBreakdown,
} from "@/core/threads/token-usage";
import { textOfMessage } from "@/core/threads/utils";
import {
  formatUploadSize,
  splitUnsupportedUploadFiles,
  useUploadLimits,
  validateUploadLimits,
  type UploadLimits,
  type UploadLimitViolation,
} from "@/core/uploads";
import { AttachmentUploadSession } from "@/core/uploads/attachment-upload-session";
import { appendVoiceTranscript } from "@/core/voice-input/api";
import { useVoiceInputCapability } from "@/core/voice-input/capability";
import { useVoiceInput } from "@/core/voice-input/use-voice-input";
import { isCompositionConfirmEnter, isIMEComposing } from "@/lib/ime";
import { cn } from "@/lib/utils";

import { Suggestion, Suggestions } from "../ai-elements/suggestion";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "../ui/dropdown-menu";

import { ContextUsageRing } from "./context-usage-ring";
import { useMaybeWorkerPanel } from "./coordination/context";
import { InputAttachment } from "./input-attachment";
import {
  abortGoalRequest,
  beginGoalRequest,
  canPolishInput,
  createGoalRequestState,
  findSuggestionTemplatePlaceholder,
  finishGoalRequest,
  filterSkillsForAgent,
  getGoalObjectiveCounter,
  getInputSubmitAction,
  getLeadingSlashCommandQuery,
  getMatchingSlashCommands,
  type GoalCommand,
  isAbortError,
  isCurrentGoalRequest,
  isGoalObjectiveTooLong,
  MAX_GOAL_OBJECTIVE_CHARS,
  readGoalResponseError,
  type SlashCommandSuggestion,
  startsRun,
} from "./input-box-helpers";
import {
  extensionMentionMetadata,
  findUniqueTextOutsideReferences,
  inlineReferences,
  reconcileConversationReferences,
  MAX_EXPLICIT_SKILLS,
  REFERENCE_TRAILING_BREAK_ATTRIBUTE,
  referenceToken,
  polishTextWithReferences,
  readableReferences,
  restoreReferenceLabels,
  readReferenceEditor,
  referenceCaret,
  referenceSelection,
  focusReferenceAt,
  renderReferenceEditor,
  selectReferenceForDeletion,
  workerReferenceMetadata,
} from "./mentions/inline-references";
import {
  MentionPicker,
  type MentionPickerHandle,
  type MentionSelection,
} from "./mentions/mention-picker";
import { getMentionQuery, type MentionQuery } from "./mentions/query";
import { useThread } from "./messages/context";
import { ModeHoverGuide } from "./mode-hover-guide";
import {
  ModelPicker,
  ModelPickerContent,
  ModelPickerTrigger,
} from "./model-picker-content";
import { ReferenceAttachmentSummary, useMaybeSidecar } from "./sidecar";
import { textOnlyPromptEvents } from "./text-only-prompt-events";
import { ToolApprovalMode } from "./tool-approval-mode";
import { Tooltip } from "./tooltip";
import {
  normalizeGoalStatusRead,
  type GoalChangeKind,
} from "./use-active-goal";
import { VoiceInputButton, VoiceInputStatus } from "./voice-input-controls";

const COMPOSER_DRAFT_SAVE_DELAY_MS = 300;

/** A `/goal` request either saved, failed (toast shown), or went stale. */
type GoalCommandResult = "saved" | "failed" | "stale";

function focusContentEditableEnd(element: HTMLElement | null) {
  if (!element) {
    return;
  }

  element.focus();
  const selection = window.getSelection();
  if (!selection) {
    return;
  }

  const range = document.createRange();
  range.selectNodeContents(element);
  range.collapse(false);
  selection.removeAllRanges();
  selection.addRange(range);
}

function insertPlainTextAtSelection(container: HTMLElement, text: string) {
  const selection = window.getSelection();
  if (!selection || selection.rangeCount === 0) {
    return false;
  }

  const range = selection.getRangeAt(0);
  const ancestor = range.commonAncestorContainer;
  if (ancestor !== container && !container.contains(ancestor)) {
    return false;
  }

  range.deleteContents();
  const node = document.createTextNode(text);
  range.insertNode(node);
  range.setStartAfter(node);
  range.setEndAfter(node);
  selection.removeAllRanges();
  selection.addRange(range);
  return true;
}

function escapeXmlAttribute(value: string) {
  return value
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

export type InputBoxSubmitOptions = SendMessageOptions;

function buildHiddenConversationQuoteMessage({
  contexts,
}: {
  contexts: SidecarContext[];
}): Message {
  return {
    type: "human",
    content: [
      {
        type: "text",
        text: [
          contexts.length === 1
            ? "The user added the following quoted context to this conversation."
            : `The user added the following ${contexts.length} quoted contexts to this conversation.`,
          "Use the referenced_message blocks as reference material for the user's next message.",
          "",
          ...contexts.flatMap((context, index) =>
            [
              `<referenced_message index="${index + 1}" label="${escapeXmlAttribute(
                context.label,
              )}">`,
              `Role: ${context.role === "user" ? "User" : "Assistant"}`,
              context.messageId ? `Message ID: ${context.messageId}` : null,
              "",
              context.content,
              "</referenced_message>",
              "",
            ].filter((line): line is string => line !== null),
          ),
        ]
          .filter((line): line is string => line !== null)
          .join("\n"),
      },
    ],
    additional_kwargs: {
      hide_from_ui: true,
      conversation_quote_context: true,
      // Keep ids/roles/count 1:1 parallel with `contexts` so consumers can zip
      // them safely; do not dedupe ids here.
      referenced_message_ids: contexts.map(
        (context) => context.messageId ?? "",
      ),
      referenced_message_roles: contexts.map((context) => context.role),
      quote_context_count: contexts.length,
    },
  } as Message;
}

export function InputBox({
  className,
  disabled,
  autoFocus,
  status = "ready",
  context,
  extraHeader,
  isWelcomeMode,
  threadId,
  draftThreadId = threadId,
  projectId,
  draftAgentName,
  defaultModelName,
  agentReasoning,
  knowledgeScopeControl,
  initialValue,
  onContextChange,
  onFollowupsVisibilityChange,
  onGoalChange,
  onPrepareThread,
  onReferenceFileAttached,
  onSubmit,
  onBusySubmit,
  onStop,
  canStopStreaming = true,
  canCreateRuns = true,
  inputLocked = false,
  managedWorkerMode = false,
  agentSkillNames,
  agentSkillsLoading = false,
  contextUsageBreakdown = null,
  contextUsageEnabled = false,
  onContextUsageOpen,
  ...props
}: Omit<ComponentProps<typeof PromptInput>, "onSubmit"> & {
  assistantId?: string | null;
  status?: ChatStatus;
  disabled?: boolean;
  /** Prevent new input while retaining cancellation of a live run. */
  inputLocked?: boolean;
  managedWorkerMode?: boolean;
  context: Omit<
    AgentThreadContext,
    "thread_id" | "is_plan_mode" | "thinking_enabled" | "subagent_enabled"
  > & {
    mode: "flash" | "thinking" | "pro" | "ultra" | undefined;
    tool_approval_mode?: "ask" | "auto" | "full";
    reasoning_effort?: ReasoningEffortValue;
  };
  extraHeader?: React.ReactNode;
  /**
   * Whether to render the input in welcome layout (vertically centered,
   * with hero + quick action suggestions).  This is purely a visual flag,
   * decoupled from "the backend has created the thread" — see issue #2746.
   */
  isWelcomeMode?: boolean;
  threadId: string;
  draftThreadId?: string;
  projectId?: string | null;
  draftAgentName?: string | null;
  agentSkillNames?: string[] | null;
  agentSkillsLoading?: boolean;
  /**
   * The active custom agent's configured default model, if any. Used as the
   * auto-selection fallback so an agent chat honors the agent's own default
   * model instead of silently snapping to the first configured model
   * (issue #4336). ``null`` / undefined = no agent default → use models[0].
   */
  defaultModelName?: string | null;
  agentReasoning?: Pick<Agent, "thinking_enabled" | "reasoning_effort"> | null;
  /** Optional knowledge-scope control rendered directly after mode. */
  knowledgeScopeControl?: React.ReactNode;
  initialValue?: string;
  onContextChange?: (
    // Explicit selections contain only the fields changed by that action,
    // never the whole thread-resolved context (which may override the account).
    context: Partial<
      Omit<
        AgentThreadContext,
        "thread_id" | "is_plan_mode" | "thinking_enabled" | "subagent_enabled"
      > & {
        mode: "flash" | "thinking" | "pro" | "ultra" | undefined;
        reasoning_effort?: ReasoningEffortValue;
      }
    >,
    options?: { automatic: boolean },
  ) => void;
  onFollowupsVisibilityChange?: (visible: boolean) => void;
  onGoalChange?: (goal: GoalState | null, kind: GoalChangeKind) => void;
  /**
   * Prepare a not-yet-materialized thread before a builtin command creates
   * it server-side. The `/goal <condition>` PUT endpoint materializes a
   * missing thread row itself, so a project-scoped new chat uses this to
   * assign membership first — the later idempotent thread create would
   * otherwise return that unassigned row without the project. Only runs for
   * goal-set: status/clear never create a thread server-side. Rejecting
   * aborts the command and keeps the composer's text for a retry.
   */
  onPrepareThread?: () => void | Promise<void>;
  /** Move a prepared new project chat to its durable URL after file ingestion. */
  onReferenceFileAttached?: () => void;
  onSubmit?: (
    message: PromptInputMessage,
    options?: InputBoxSubmitOptions,
  ) => void | Promise<void>;
  onStop?: () => void;
  onBusySubmit?: (
    text: string,
    mode: RunInputMode,
    files: File[],
  ) => Promise<unknown>;
  /**
   * Whether the caller's role holds `runs:cancel` (RFC #4063 Phase 4).
   * Defaults to true so callers that don't resolve permissions (pre-Phase-4
   * backends, storybook) keep today's behavior; the Gateway route guard
   * stays the enforcement point.
   */
  canStopStreaming?: boolean;
  /**
   * Whether the caller's role holds `runs:create` (RFC #4063 Phase 4).
   * Defaults to true so callers that don't resolve permissions (pre-Phase-4
   * backends, storybook) keep today's behavior; the Gateway route guard
   * stays the enforcement point.
   */
  canCreateRuns?: boolean;
  /**
   * Composition of the last model request. The ring is read-only; ``null``
   * renders the neutral placeholder used before a snapshot exists.
   */
  contextUsageBreakdown?: ContextUsageBreakdown | null;
  /** Whether the Gateway tracks token usage; hides the ring when false. */
  contextUsageEnabled?: boolean;
  /** Called when the composition popover opens, to refresh the snapshot. */
  onContextUsageOpen?: () => void;
}) {
  const { locale, t } = useI18n();
  const [selectedRunInputMode, setRunInputMode] =
    useState<RunInputMode>("queue");
  const runInputMode = managedWorkerMode ? "queue" : selectedRunInputMode;
  const [runInputSending, setRunInputSending] = useState(false);
  const runInputInFlight = useRef(false);
  const canSendBusyInput = !!onBusySubmit && canCreateRuns;
  useEffect(() => setRunInputMode("queue"), [threadId]);
  const queryClient = useQueryClient();
  const searchParams = useSearchParams();
  const mentionListId = useId();
  const mentionPickerRef = useRef<MentionPickerHandle>(null);
  const [activeMentionOption, setActiveMentionOption] = useState<
    string | undefined
  >();
  const conversationCapability = useConversationReferencesCapability();
  const [mentionQuery, setMentionQuery] = useState<MentionQuery | null>(null);
  const [mentionButtonOpen, setMentionButtonOpen] = useState(false);
  const [mentionBusy, setMentionBusy] = useState(false);
  const [mentionPlacement, setMentionPlacement] = useState({
    above: true,
    maxHeight: 400,
  });
  const [mentionError, setMentionError] = useState<string | null>(null);
  const mentionEpoch = useRef(0);
  const mentionInFlight = useRef(false);
  const dismissedMention = useRef<string | null>(null);
  const [modelDialogOpen, setModelDialogOpen] = useState(false);
  const { models } = useModels();
  const { user } = useAuth();
  const { thread, isMock } = useThread();
  const { attachments, textInput } = usePromptInputController();
  const setTextInput = textInput.setInput;
  const sidecar = useMaybeSidecar();
  const workerPanel = useMaybeWorkerPanel();
  const allowWorkerReferences =
    !managedWorkerMode &&
    workerPanel?.allowWorkerReferences === true &&
    !(status === "streaming" && onBusySubmit);
  const workers = allowWorkerReferences ? workerPanel?.tasks : undefined;
  const registerReferenceTarget = workerPanel?.registerReferenceTarget;
  const attachmentParts = attachments.files;
  // References belong to the draft and clear only when its send proceeds.
  const [conversationReferences, setConversationReferences] = useState<
    ConversationReference[]
  >([]);

  useLayoutEffect(() => {
    mentionEpoch.current += 1;
    mentionInFlight.current = false;
    setMentionBusy(false);
    setMentionQuery(null);
    setMentionButtonOpen(false);
    setMentionError(null);
    return () => {
      mentionEpoch.current += 1;
    };
  }, [threadId, projectId]);
  const removeAttachment = attachments.remove;
  // Project documents attached from the shelf arrive already ingested
  // thread-side (spec §9): the composer shows them as completed attachments
  // and includes them in the next send without a re-upload. Staged only on
  // attach success; the hook consumes the staged entry once per thread and
  // keeps it across a Strict-Mode effect replay.
  const [projectAttachments, setProjectAttachments] =
    useStagedProjectAttachments(threadId);
  const {
    skills,
    isLoading: skillsLoading,
    isFetching: skillsFetching,
    error: skillsError,
    refetch: refetchSkills,
  } = useSkills();
  const { data: uploadLimits } = useUploadLimits(threadId);
  const promptRootRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const inlineSkillTextRef = useRef<HTMLSpanElement | null>(null);
  const inlineSkillComposingRef = useRef(false);
  const textareaComposing = useRef(false);
  const suggestionPlaceholderRef = useRef<{
    draft: string;
    placeholder: SuggestionTemplatePlaceholder;
  } | null>(null);
  const suggestionEditHistoryRef = useRef<{
    editor: HTMLElement;
    history: SuggestionTemplateEditHistory;
  } | null>(null);
  const unfinishedSuggestionSubmissions = useRef(new WeakSet<Event>());
  const beforeSuggestionEditRef = useRef<
    { start: number; end: number } | undefined
  >(undefined);
  const setSuggestionPlaceholder = useCallback(
    (draft: string, placeholder?: SuggestionTemplatePlaceholder) => {
      beforeSuggestionEditRef.current = undefined;
      suggestionEditHistoryRef.current = null;
      suggestionPlaceholderRef.current = placeholder
        ? { draft, placeholder }
        : null;
    },
    [],
  );
  const suggestionPlaceholderFor = useCallback((text: string) => {
    const tracked = suggestionPlaceholderRef.current;
    return tracked?.draft === text ? tracked.placeholder : undefined;
  }, []);
  const focusSuggestionPlaceholder = useCallback(
    (draft: string, timing: "immediate" | "next-frame" = "next-frame") => {
      const focus = () => {
        const placeholder = suggestionPlaceholderFor(draft);
        if (!placeholder) return;
        const { start, end } = placeholder;
        const textarea = textareaRef.current;
        if (textarea?.value === draft) {
          textarea.focus();
          textarea.setSelectionRange(start, end);
          return;
        }
        const inlineEditor = inlineSkillTextRef.current;
        if (inlineEditor && readReferenceEditor(inlineEditor) === draft) {
          focusReferenceAt(inlineEditor, start, end);
        }
      };
      if (timing === "immediate") focus();
      else requestAnimationFrame(focus);
    },
    [suggestionPlaceholderFor],
  );
  const rejectUnfinishedSuggestion = useCallback(
    (draft: string): never => {
      toast.warning(t.inputBox.suggestionPlaceholderRequired);
      focusSuggestionPlaceholder(draft);
      throw new Error("Suggestion template placeholder is unresolved.");
    },
    [focusSuggestionPlaceholder, t.inputBox.suggestionPlaceholderRequired],
  );
  const updateSuggestionPlaceholder = useCallback(
    (text: string, selection?: { start: number; end: number }) => {
      if (suggestionEditHistoryRef.current?.history.draft !== text) {
        suggestionEditHistoryRef.current = null;
      }
      const tracked = suggestionPlaceholderRef.current;
      if (!tracked || (tracked.draft === text && !selection)) return;
      const placeholder = moveSuggestionTemplatePlaceholder(
        tracked.placeholder,
        tracked.draft,
        text,
        selection,
      );
      suggestionPlaceholderRef.current = placeholder
        ? { draft: text, placeholder }
        : null;
    },
    [],
  );
  useLayoutEffect(() => {
    // Programmatic edits such as adding a reference also change the draft.
    updateSuggestionPlaceholder(textInput.value);
  }, [textInput.value, updateSuggestionPlaceholder]);
  const composerSelection = useCallback((target: EventTarget | null) => {
    const textarea = textareaRef.current;
    if (textarea && target === textarea) {
      return { start: textarea.selectionStart, end: textarea.selectionEnd };
    }
    const inlineEditor = inlineSkillTextRef.current;
    return inlineEditor && target === inlineEditor
      ? referenceSelection(inlineEditor)
      : undefined;
  }, []);
  useEffect(() => {
    const root = promptRootRef.current;
    if (!root) return;
    const captureSelection = (event: Event) => {
      if (
        !suggestionPlaceholderRef.current &&
        !suggestionEditHistoryRef.current
      )
        return;
      beforeSuggestionEditRef.current = composerSelection(event.target);
    };
    root.addEventListener("beforeinput", captureSelection);
    return () => root.removeEventListener("beforeinput", captureSelection);
  }, [composerSelection]);
  const composerCaretRef = useRef<number | null>(null);
  const inlineRefs = useMemo(
    () => inlineReferences(textInput.value),
    [textInput.value],
  );
  const selectedWorkers = useMemo(
    () => [
      ...new Set(
        inlineRefs.filter((ref) => ref.kind === "worker").map((ref) => ref.id),
      ),
    ],
    [inlineRefs],
  );
  const hasInlineReferences = inlineRefs.length > 0;
  const conversationReferencesUnavailable =
    (!conversationCapability.isSuccess || conversationCapability.isLoading) &&
    inlineRefs.some((ref) => ref.kind === "conversation");
  const reconciledConversations = useMemo(
    () =>
      reconcileConversationReferences(
        textInput.value,
        conversationReferences,
        {
          enabled: conversationCapability.enabled,
          maxReferences: conversationCapability.maxReferences,
          isLoading: conversationCapability.isLoading,
          isSuccess: conversationCapability.isSuccess,
        },
        threadId,
      ),
    [
      textInput.value,
      conversationReferences,
      conversationCapability.enabled,
      conversationCapability.maxReferences,
      conversationCapability.isLoading,
      conversationCapability.isSuccess,
      threadId,
    ],
  );
  useEffect(() => {
    if (managedWorkerMode) return;
    const { text, edits } = reconciledConversations;
    if (text === textInput.value) return;
    const placeholder = suggestionPlaceholderFor(textInput.value);
    if (placeholder) {
      setSuggestionPlaceholder(
        text,
        moveSuggestionTemplatePlaceholderThroughEdits(placeholder, edits),
      );
    }
    setTextInput(text);
  }, [
    managedWorkerMode,
    reconciledConversations,
    setSuggestionPlaceholder,
    setTextInput,
    suggestionPlaceholderFor,
    textInput.value,
  ]);
  const [inlineEditorActive, setInlineEditorActive] = useState(false);
  const projectReferenceCache = useRef(
    new Map<string, (typeof projectAttachments)[number]>(),
  );
  const conversationReferenceCache = useRef(
    new Map<string, ConversationReference>(),
  );
  useLayoutEffect(() => {
    projectReferenceCache.current.clear();
    setInlineEditorActive(false);
  }, [threadId, user?.id]);
  useLayoutEffect(() => {
    for (const attachment of projectAttachments) {
      if (attachment.source_document_id)
        projectReferenceCache.current.set(
          attachment.source_document_id,
          attachment,
        );
    }
  }, [projectAttachments]);
  useLayoutEffect(() => {
    for (const reference of conversationReferences)
      conversationReferenceCache.current.set(reference.threadId, reference);
  }, [conversationReferences]);
  const inlineCompositionEndedAt = useRef(-Infinity);
  const goalRequestStateRef = useRef(createGoalRequestState());
  const compactRequestStateRef = useRef(createGoalRequestState());
  const inputPolishRequestRef = useRef<{
    controller: AbortController | null;
    sequence: number;
  }>({
    controller: null,
    sequence: 0,
  });
  const voiceBaseTextRef = useRef("");
  const promptHistoryIndexRef = useRef<number | null>(null);
  const promptHistoryDraftRef = useRef("");
  const pendingDraftSubmissionRef = useRef<{
    key: string;
    text: string;
    skillName: string | null;
  } | null>(null);
  const acceptedDraftRef = useRef<{
    key: string;
    text: string;
    skillName: string | null;
  } | null>(null);
  const latestDraftRef = useRef<{
    key: string;
    draft: ComposerDraft;
  } | null>(null);
  const draftSaveTimerRef = useRef<number | null>(null);
  const draftSaveGenerationRef = useRef(0);
  // Bumped whenever the composer stops showing a conversation (switch or
  // unmount). A send's onSent can arrive after an attachment upload, when
  // the composer that sent it shows another conversation or is gone.
  const composerLifetimeRef = useRef(0);

  const [followups, setFollowups] = useState<string[]>([]);
  const { data: suggestionsConfig } = useSuggestionsConfig();
  const suggestionsConfigLoaded = suggestionsConfig !== undefined;
  const suggestionsEnabled = suggestionsConfig?.enabled;
  const maxFollowupSuggestions =
    suggestionsConfig?.max_suggestions ?? DEFAULT_MAX_SUGGESTIONS;
  const [followupsHidden, setFollowupsHidden] = useState(false);
  const [followupsLoading, setFollowupsLoading] = useState(false);
  const [polishingInput, setPolishingInput] = useState(false);
  const [inputPolishUndo, setInputPolishUndo] = useState<{
    originalText: string;
    rewrittenText: string;
    suggestionPlaceholder?: SuggestionTemplatePlaceholder;
  } | null>(null);
  const [textareaFocused, setTextareaFocused] = useState(false);
  const [commandSuggestionIndex, setCommandSuggestionIndex] = useState(0);
  const [hydratedDraftKey, setHydratedDraftKey] = useState<string | null>(null);
  const [dismissedCommandSuggestionValue, setDismissedCommandSuggestionValue] =
    useState<string | null>(null);
  const inlineMode = suggestionsConfig?.mode === "inline";
  const suggestionScope = JSON.stringify([user?.id, threadId]);
  const [candidate, setCandidate] = useState<string>();
  const pendingTurn = useRef<{ id: string; edited: boolean } | null>(null);
  const suggestionRequest = useRef<AbortController | null>(null);
  const generatedTurns = useRef(new Set<string>());
  const previousAnswer = useRef<string | null>(null);
  const wasStreamingRef = useRef(false);
  // Set when the user stops a streaming turn. Such a turn ends on a
  // half-finished response, so we must NOT generate follow-up suggestions for it.
  const stoppedByUserRef = useRef(false);

  const voiceCapability = useVoiceInputCapability(
    user?.id,
    !isMock && canCreateRuns,
  );
  const {
    phase: voicePhase,
    supported: voiceInputSupported,
    start: startVoiceInput,
    stop: stopVoiceInput,
    abort: abortVoiceInput,
  } = useVoiceInput({
    enabled: voiceCapability !== null,
    scope: `${user?.id ?? ""}:${threadId}:${projectId ?? ""}`,
    maxBytes: voiceCapability?.max_audio_bytes ?? 0,
    maxSeconds: voiceCapability?.max_duration_seconds ?? 0,
    onTranscript: (transcript) => {
      textInput.setInput(
        appendVoiceTranscript(voiceBaseTextRef.current, transcript),
      );
    },
    onError: (code) => {
      const messages = {
        permission_denied: t.inputBox.voiceInputPermissionDenied,
        microphone_unavailable: t.inputBox.voiceInputMicrophoneUnavailable,
        unsupported: t.inputBox.voiceInputUnsupported,
        too_large: t.inputBox.voiceInputTooLarge,
        unavailable: t.inputBox.voiceInputUnavailable,
        no_speech: t.inputBox.voiceInputNoSpeech,
        failed: t.inputBox.voiceInputFailed,
      };
      toast.error(messages[code]);
    },
  });
  const voiceListening = voicePhase !== "idle";
  useLayoutEffect(() => {
    // Reference pickers and history can edit the draft without a typing event.
    if (voiceListening && textInput.value !== voiceBaseTextRef.current)
      abortVoiceInput();
  }, [abortVoiceInput, textInput.value, voiceListening]);

  const [confirmOpen, setConfirmOpen] = useState(false);
  const [pendingSuggestion, setPendingSuggestion] = useState<string | null>(
    null,
  );
  const builtinSlashCommands = useMemo<SlashCommandSuggestion[]>(
    () => [
      {
        name: "goal",
        description: t.inputBox.goalCommandDescription,
      },
      {
        name: "compact",
        description: t.inputBox.compactCommandDescription,
      },
    ],
    [t.inputBox.compactCommandDescription, t.inputBox.goalCommandDescription],
  );

  const reportUploadLimitViolations = useCallback(
    (violations: UploadLimitViolation[]) => {
      for (const violation of violations) {
        if (violation.code === "max_file_size") {
          toast.error(
            t.uploads.filesTooLarge(
              violation.files.map((file) => file.name).join(", "),
              formatUploadSize(violation.limit),
            ),
          );
        } else if (violation.code === "max_files") {
          toast.error(
            t.uploads.tooManyFiles(violation.files.length, violation.limit),
          );
        } else {
          toast.error(
            t.uploads.totalSizeTooLarge(
              violation.files.length,
              formatUploadSize(violation.limit),
            ),
          );
        }
      }
    },
    [t.uploads],
  );

  useEffect(() => {
    if (!uploadLimits) {
      return;
    }

    const attachmentEntries = attachmentParts.flatMap((attachment) =>
      attachment.file instanceof File
        ? [{ id: attachment.id, file: attachment.file }]
        : [],
    );
    const validation = validateUploadLimits(
      [],
      attachmentEntries.map(({ file }) => file),
      uploadLimits,
    );
    if (validation.rejected.length === 0) {
      return;
    }

    const rejected = new Set(validation.rejected);
    for (const entry of attachmentEntries) {
      if (rejected.has(entry.file)) {
        removeAttachment(entry.id);
      }
    }
    reportUploadLimitViolations(validation.violations);
  }, [
    attachmentParts,
    removeAttachment,
    reportUploadLimitViolations,
    uploadLimits,
  ]);

  const threadEffort = useSyncExternalStore(
    subscribe,
    () => getThreadEffortOverride(threadId),
    () => undefined,
  );
  const isCustomAgentChat = Boolean(draftAgentName);
  // The shared context can still contain the previous chat's automatic
  // model. Only explicit choices take precedence over this chat's defaults.
  const threadModelName = useSyncExternalStore(
    subscribe,
    () => getThreadModelSnapshot(threadId),
    () => undefined,
  );
  const savedContext = useSyncExternalStore(
    subscribe,
    getSavedContextSnapshot,
    () => undefined,
  );
  const savedModelName = savedContext?.model_name;
  const selectedModel = useMemo(() => {
    const preferred =
      models.find((model) => model.name === threadModelName) ??
      models.find((model) => model.name === savedModelName);
    if (preferred || agentSkillsLoading) return preferred;
    return models.find((model) => model.name === defaultModelName) ?? models[0];
  }, [
    models,
    threadModelName,
    savedModelName,
    agentSkillsLoading,
    defaultModelName,
  ]);
  const agentModelUnavailable =
    !managedWorkerMode && isCustomAgentChat && !selectedModel;

  // Resolve from the user's choices, never from the previous model's limits.
  // The effect and an early submit must apply the same mode and effort.
  const pendingSelection = useMemo(() => {
    if (managedWorkerMode || !selectedModel) return;
    const mode = getResolvedMode(savedContext?.mode, selectedModel);
    const effort = resolveReasoningEffort(
      selectedModel,
      savedContext?.reasoning_effort,
    );
    if (
      context.model_name === selectedModel.name &&
      context.mode === mode &&
      context.reasoning_effort === effort
    ) {
      return;
    }
    return { model_name: selectedModel.name, mode, reasoning_effort: effort };
  }, [context, managedWorkerMode, savedContext, selectedModel]);

  useEffect(() => {
    if (managedWorkerMode || !selectedModel) return;
    if (threadEffort) reconcileThreadEffort(threadId, selectedModel);
    if (pendingSelection)
      onContextChange?.(pendingSelection, { automatic: true });
  }, [
    managedWorkerMode,
    onContextChange,
    pendingSelection,
    selectedModel,
    threadId,
    threadEffort,
  ]);

  const supportThinking = useMemo(
    () => modelSupportsThinking(selectedModel),
    [selectedModel],
  );

  const thinkingRequired = useMemo(
    () => isThinkingRequired(selectedModel),
    [selectedModel],
  );

  // Effort choices come from the model's reasoning contract (issue #5073), so
  // a provider that only accepts e.g. low/high/max never sees a generic value.
  const reasoningEffortOptions = useMemo(
    () => getReasoningEffortOptions(selectedModel),
    [selectedModel],
  );

  const supportReasoningEffort = reasoningEffortOptions.length > 0;
  const thinkingForRun =
    thinkingRequired ||
    (supportThinking &&
      (agentReasoning?.thinking_enabled ?? context.mode !== "flash"));

  const effectiveReasoningEffort = useMemo(
    () =>
      resolveReasoningEffort(
        selectedModel,
        threadEffort ??
          agentReasoning?.reasoning_effort ??
          context.reasoning_effort ??
          reasoningEffortForMode(context.mode ?? "pro", selectedModel),
      ),
    [
      threadEffort,
      agentReasoning?.reasoning_effort,
      context.mode,
      context.reasoning_effort,
      selectedModel,
    ],
  );

  const reasoningEffortLabel = useCallback(
    (effort: string | undefined) => {
      switch (effort) {
        case "minimal":
          return t.inputBox.reasoningEffortMinimal;
        case "low":
          return t.inputBox.reasoningEffortLow;
        case "medium":
          return t.inputBox.reasoningEffortMedium;
        case "high":
          return t.inputBox.reasoningEffortHigh;
        case "xhigh":
          return t.inputBox.reasoningEffortXhigh;
        case "max":
          return t.inputBox.reasoningEffortMax;
        default:
          return effort ?? "";
      }
    },
    [t],
  );

  const reasoningEffortDescription = useCallback(
    (effort: string) => {
      switch (effort) {
        case "minimal":
          return t.inputBox.reasoningEffortMinimalDescription;
        case "low":
          return t.inputBox.reasoningEffortLowDescription;
        case "medium":
          return t.inputBox.reasoningEffortMediumDescription;
        case "high":
          return t.inputBox.reasoningEffortHighDescription;
        case "xhigh":
          return t.inputBox.reasoningEffortXhighDescription;
        case "max":
          return t.inputBox.reasoningEffortMaxDescription;
        default:
          return null;
      }
    },
    [t],
  );

  const draftKey = useMemo(
    () =>
      buildComposerDraftKey({
        userId: user?.id ?? "anonymous",
        agentName:
          draftAgentName ??
          (typeof context.agent_name === "string" ? context.agent_name : null),
        threadId: draftThreadId,
      }),
    [context.agent_name, draftAgentName, draftThreadId, user?.id],
  );
  // A different draft owns a fresh cache, even when its files have the same names.
  const attachmentUploads = useMemo(
    () => new AttachmentUploadSession(),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [draftKey],
  );
  useLayoutEffect(() => {
    attachmentUploads.activate();
    return () => attachmentUploads.deactivate();
  }, [attachmentUploads]);
  const agentScopedSkills = useMemo(
    () =>
      agentSkillsLoading ? [] : filterSkillsForAgent(skills, agentSkillNames),
    [agentSkillNames, agentSkillsLoading, skills],
  );
  const mentionSkills = useMemo(
    () =>
      agentScopedSkills.filter(
        (skill) =>
          parseSlashSkillReference(`/${skill.name}`)?.name === skill.name,
      ),
    [agentScopedSkills],
  );
  const enabledSkillNames = useMemo(
    () =>
      new Set(
        mentionSkills
          .filter((skill) => skill.enabled)
          .map((skill) => skill.name),
      ),
    [mentionSkills],
  );
  const cancelDraftSaveTimer = useCallback(() => {
    if (draftSaveTimerRef.current === null) {
      return;
    }
    window.clearTimeout(draftSaveTimerRef.current);
    draftSaveTimerRef.current = null;
  }, []);
  const invalidateDraftSaveTimer = useCallback(() => {
    draftSaveGenerationRef.current += 1;
    cancelDraftSaveTimer();
  }, [cancelDraftSaveTimer]);
  const scheduleDraftSave = useCallback(
    (draft: ComposerDraft, key = draftKey) => {
      // An accepted attachment send keeps its text visible until its submit
      // resolves. Reference cleanup can rerun this effect meanwhile; do not
      // resurrect the accepted snapshot. Actual input edits release it, even
      // for identical text.
      const accepted = acceptedDraftRef.current;
      if (
        accepted?.key === key &&
        accepted.text === draft.text &&
        accepted.skillName === draft.skillName
      )
        return null;
      if (accepted?.key === key && !draft.text && !draft.skillName) {
        acceptedDraftRef.current = null;
      }
      if (
        !draft.text &&
        !draft.skillName &&
        pendingDraftSubmissionRef.current?.key === key
      ) {
        return null;
      }
      const pending = pendingDraftSubmissionRef.current;
      if (
        pending?.key === key &&
        (draft.text !== pending.text || draft.skillName !== pending.skillName)
      ) {
        pendingDraftSubmissionRef.current = null;
      }

      const reconciled = reconcileConversationReferences(
        draft.text,
        conversationReferences,
        conversationCapability,
        threadId,
      );
      draft = {
        ...draft,
        text: managedWorkerMode ? draft.text : reconciled.text,
        conversationReferences: reconciled.references,
        suggestionPlaceholder: managedWorkerMode
          ? suggestionPlaceholderFor(draft.text)
          : (suggestionPlaceholderFor(reconciled.text) ??
            moveSuggestionTemplatePlaceholderThroughEdits(
              suggestionPlaceholderFor(draft.text),
              reconciled.edits,
            )),
      };
      latestDraftRef.current = { key, draft };
      cancelDraftSaveTimer();
      draftSaveGenerationRef.current += 1;
      const generation = draftSaveGenerationRef.current;
      const timer = window.setTimeout(() => {
        if (
          draftSaveGenerationRef.current !== generation ||
          draftSaveTimerRef.current !== timer
        ) {
          return;
        }
        draftSaveTimerRef.current = null;
        writeComposerDraft(getSessionComposerDraftStorage(), key, draft);
      }, COMPOSER_DRAFT_SAVE_DELAY_MS);
      draftSaveTimerRef.current = timer;
      return timer;
    },
    [
      cancelDraftSaveTimer,
      draftKey,
      suggestionPlaceholderFor,
      conversationReferences,
      conversationCapability,
      managedWorkerMode,
      threadId,
    ],
  );
  const flushLatestDraft = useCallback(
    (expectedKey?: string) => {
      const latest = latestDraftRef.current;
      if (!latest || (expectedKey && latest.key !== expectedKey)) {
        return;
      }
      cancelDraftSaveTimer();
      writeComposerDraft(
        getSessionComposerDraftStorage(),
        latest.key,
        latest.draft,
      );
    },
    [cancelDraftSaveTimer],
  );

  const promptHistory = useMemo(() => {
    const history: string[] = [];
    for (const message of thread.messages) {
      if (message.type !== "human") {
        continue;
      }
      const additionalKwargs = message.additional_kwargs;
      if (
        additionalKwargs &&
        typeof additionalKwargs === "object" &&
        Reflect.get(additionalKwargs, "hide_from_ui") === true
      ) {
        continue;
      }
      const text = textOfMessage(message)?.trim();
      if (!text) {
        continue;
      }
      if (history.at(-1) !== text) {
        history.push(text);
      }
    }
    return history;
  }, [thread.messages]);

  useLayoutEffect(() => {
    composerCaretRef.current = null;
  }, [draftKey, threadId]);

  useLayoutEffect(() => {
    composerLifetimeRef.current += 1;
    setSuggestionPlaceholder("");
    promptHistoryIndexRef.current = null;
    promptHistoryDraftRef.current = "";
    setTextInput("");
    conversationReferenceCache.current.clear();
    setConversationReferences([]);
    setMentionQuery(null);
    setMentionButtonOpen(false);
    setMentionError(null);
    setMentionBusy(false);
    mentionInFlight.current = false;
    mentionEpoch.current += 1;
    setInputPolishUndo(null);
    setHydratedDraftKey(null);
    pendingDraftSubmissionRef.current = null;
    acceptedDraftRef.current = null;
    latestDraftRef.current = null;
    invalidateDraftSaveTimer();
    return () => {
      composerLifetimeRef.current += 1;
      mentionEpoch.current += 1;
      flushLatestDraft(draftKey);
    };
  }, [
    draftKey,
    flushLatestDraft,
    invalidateDraftSaveTimer,
    setSuggestionPlaceholder,
    setTextInput,
  ]);

  useLayoutEffect(() => {
    const handlePageHide = () => flushLatestDraft();
    window.addEventListener("pagehide", handlePageHide);
    return () => window.removeEventListener("pagehide", handlePageHide);
  }, [flushLatestDraft]);

  useEffect(() => {
    if (skillsLoading || agentSkillsLoading || hydratedDraftKey === draftKey) {
      return;
    }

    const savedDraft = readComposerDraft(
      getSessionComposerDraftStorage(),
      draftKey,
    );
    if (!savedDraft) {
      if (!textInput.value && initialValue) {
        setTextInput(initialValue);
      }
      setHydratedDraftKey(draftKey);
      return;
    }

    const resolvedDraft = resolveComposerDraft(savedDraft, enabledSkillNames);
    const restoredText =
      resolvedDraft.skillName &&
      !inlineReferences(resolvedDraft.text).some(
        (ref) => ref.kind === "skill" && ref.id === resolvedDraft.skillName,
      )
        ? referenceToken(
            "skill",
            resolvedDraft.skillName,
            resolvedDraft.skillName,
          ) + (resolvedDraft.text ? ` ${resolvedDraft.text}` : "")
        : resolvedDraft.text;
    setConversationReferences(savedDraft.conversationReferences ?? []);
    const existingReferences = inlineReferences(restoredText);
    const legacyReferences = (savedDraft.conversationReferences ?? []).filter(
      (ref) =>
        !existingReferences.some(
          (item) => item.kind === "conversation" && item.id === ref.threadId,
        ),
    );
    const draftText =
      legacyReferences
        .map(
          (ref) =>
            referenceToken("conversation", ref.threadId, ref.title) + " ",
        )
        .join("") + restoredText;
    // Draft restoration can finish after the user starts browsing history.
    promptHistoryIndexRef.current = null;
    promptHistoryDraftRef.current = "";
    setSuggestionPlaceholder(
      draftText,
      moveSuggestionTemplatePlaceholderThroughEdits(
        savedDraft.suggestionPlaceholder,
        [
          {
            start: 0,
            end: 0,
            delta: draftText.length - savedDraft.text.length,
          },
        ],
      ),
    );
    setTextInput(draftText);
    setHydratedDraftKey(draftKey);
  }, [
    draftKey,
    enabledSkillNames,
    hydratedDraftKey,
    initialValue,
    setSuggestionPlaceholder,
    setTextInput,
    agentScopedSkills,
    agentSkillsLoading,
    skillsLoading,
    textInput.value,
  ]);

  useEffect(() => {
    if (hydratedDraftKey !== draftKey) {
      return;
    }

    const draft: ComposerDraft = {
      text: textInput.value ?? "",
      skillName: null,
    };
    const timer = scheduleDraftSave(draft, draftKey);
    return () => {
      if (timer === null) {
        return;
      }
      window.clearTimeout(timer);
      if (draftSaveTimerRef.current === timer) {
        draftSaveTimerRef.current = null;
      }
    };
  }, [draftKey, hydratedDraftKey, scheduleDraftSave, textInput.value]);

  useEffect(() => {
    const goalRequestState = goalRequestStateRef.current;
    const compactRequestState = compactRequestStateRef.current;
    return () => {
      abortGoalRequest(goalRequestState);
      abortGoalRequest(compactRequestState);
    };
  }, [threadId]);

  const abortInputPolishRequest = useCallback(() => {
    inputPolishRequestRef.current.controller?.abort();
    inputPolishRequestRef.current.controller = null;
    inputPolishRequestRef.current.sequence += 1;
    setPolishingInput(false);
  }, []);

  useEffect(() => {
    return () => abortInputPolishRequest();
  }, [abortInputPolishRequest, threadId]);

  useLayoutEffect(() => {
    // Draft changes made by composer actions also invalidate a pending rewrite.
    if (inputPolishRequestRef.current.controller) abortInputPolishRequest();
  }, [abortInputPolishRequest, draftKey, textInput.value]);

  useEffect(() => {
    const currentIndex = promptHistoryIndexRef.current;
    if (currentIndex !== null && currentIndex >= promptHistory.length) {
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
    }
  }, [promptHistory.length]);

  const handleModelSelect = useCallback(
    (model_name: string) => {
      if (disabled || polishingInput) {
        return;
      }
      if (!models.some((model) => model.name === model_name)) return;
      // The selected model's limits apply only to the resolved run context.
      onContextChange?.({ model_name });
      setModelDialogOpen(false);
    },
    [disabled, onContextChange, models, polishingInput],
  );

  const handleModeSelect = useCallback(
    (mode: InputMode) => {
      if (disabled || polishingInput) {
        return;
      }
      const nextMode = getResolvedMode(mode, selectedModel);
      onContextChange?.({
        mode: nextMode,
        reasoning_effort: reasoningEffortForMode(nextMode, selectedModel),
      });
    },
    [disabled, onContextChange, polishingInput, selectedModel],
  );

  const handleReasoningEffortSelect = useCallback(
    (effort: ReasoningEffortValue) => {
      if (disabled || polishingInput) {
        return;
      }
      onContextChange?.({
        reasoning_effort: effort,
      });
    },
    [disabled, onContextChange, polishingInput],
  );

  const handleGoalCommand = useCallback(
    async (command: GoalCommand): Promise<GoalCommandResult> => {
      const request = beginGoalRequest(goalRequestStateRef.current, threadId);
      const signal = request.controller.signal;
      // A 409 means a run this tab is not streaming is still in flight.
      const requestError = async (response: Response) =>
        new Error(
          response.status === 409
            ? t.inputBox.goalBar.busy
            : await readGoalResponseError(response),
        );
      try {
        let goal: GoalState | null = null;
        if (command.kind === "status") {
          const response = await fetch(
            `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
              threadId,
            )}/goal`,
            { method: "GET", signal },
          );
          if (!response.ok) {
            throw await requestError(response);
          }
          goal = normalizeGoalStatusRead(
            ((await response.json()) as { goal?: unknown }).goal,
          );
          if (
            !isCurrentGoalRequest(
              goalRequestStateRef.current,
              request,
              threadId,
            )
          ) {
            return "stale";
          }
          const objective = goal?.objective;
          toast.info(
            objective !== undefined
              ? // Function replacer so a goal containing `$&`/`$1` isn't
                // interpreted as a replacement pattern.
                t.inputBox.goalActive.replace("{goal}", () => objective)
              : t.inputBox.goalNone,
          );
          onGoalChange?.(goal, "status");
        } else if (command.kind === "clear") {
          const response = await fetch(
            `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
              threadId,
            )}/goal`,
            { method: "DELETE", signal },
          );
          if (!response.ok) {
            throw await requestError(response);
          }
          if (
            !isCurrentGoalRequest(
              goalRequestStateRef.current,
              request,
              threadId,
            )
          ) {
            return "stale";
          }
          toast.success(t.inputBox.goalCleared);
          onGoalChange?.(null, "clear");
        } else {
          const response = await fetch(
            `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
              threadId,
            )}/goal`,
            {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ objective: command.objective }),
              signal,
            },
          );
          if (!response.ok) {
            throw await requestError(response);
          }
          goal =
            ((await response.json()) as { goal?: GoalState | null }).goal ??
            null;
          if (
            !isCurrentGoalRequest(
              goalRequestStateRef.current,
              request,
              threadId,
            )
          ) {
            return "stale";
          }
          toast.success(t.inputBox.goalSet);
          onGoalChange?.(goal, "set");
        }
        textInput.setInput("");
        return "saved";
      } catch (error) {
        if (
          isAbortError(error) ||
          !isCurrentGoalRequest(goalRequestStateRef.current, request, threadId)
        ) {
          return "stale";
        }
        toast.error(
          error instanceof Error ? error.message : t.inputBox.goalFailed,
        );
        return "failed";
      } finally {
        finishGoalRequest(goalRequestStateRef.current, request);
      }
    },
    [
      onGoalChange,
      t.inputBox.goalActive,
      t.inputBox.goalBar.busy,
      t.inputBox.goalCleared,
      t.inputBox.goalFailed,
      t.inputBox.goalNone,
      t.inputBox.goalSet,
      textInput,
      threadId,
    ],
  );

  const handleCompactCommand = useCallback(async (): Promise<void> => {
    if (isWelcomeMode) {
      textInput.setInput("");
      toast.info(t.inputBox.compactSkipped);
      return;
    }
    const request = beginGoalRequest(compactRequestStateRef.current, threadId);
    const signal = request.controller.signal;
    try {
      const result = await compactThreadContext(threadId, {
        signal,
        agentName:
          typeof context.agent_name === "string" ? context.agent_name : null,
        modelName:
          typeof context.model_name === "string" ? context.model_name : null,
      });
      if (
        !isCurrentGoalRequest(compactRequestStateRef.current, request, threadId)
      ) {
        return;
      }
      textInput.setInput("");
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
      setFollowups([]);
      setFollowupsHidden(false);
      setFollowupsLoading(false);

      void queryClient.invalidateQueries({ queryKey: ["thread", threadId] });
      void queryClient.invalidateQueries({
        queryKey: threadTokenUsageQueryKey(threadId),
      });

      if (result.compacted) {
        toast.success(t.inputBox.compactSuccess);
      } else {
        toast.info(t.inputBox.compactSkipped);
      }
    } catch (error) {
      if (
        isAbortError(error) ||
        !isCurrentGoalRequest(compactRequestStateRef.current, request, threadId)
      ) {
        return;
      }
      toast.error(
        error instanceof Error ? error.message : t.inputBox.compactFailed,
      );
    } finally {
      finishGoalRequest(compactRequestStateRef.current, request);
    }
  }, [
    context.agent_name,
    context.model_name,
    queryClient,
    t.inputBox.compactFailed,
    t.inputBox.compactSkipped,
    t.inputBox.compactSuccess,
    isWelcomeMode,
    textInput,
    threadId,
  ]);

  const submitThreadMessage = useCallback(
    (message: PromptInputMessage) => {
      const files = message.files.flatMap((file) =>
        file.file instanceof File ? [file.file] : [],
      );
      const uploadValidation = validateUploadLimits([], files, uploadLimits);
      if (uploadValidation.violations.length > 0) {
        reportUploadLimitViolations(uploadValidation.violations);
        return Promise.reject(new Error("Attachment limits exceeded."));
      }
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
      setInputPolishUndo(null);
      setFollowups([]);
      setFollowupsHidden(false);
      setFollowupsLoading(false);
      const quotes = sidecar?.conversationQuotes ?? [];
      const quoteIds = quotes.map((quote) => quote.id);
      const quoteContexts = quotes.map((quote) => quote.context);
      const currentReferences = inlineReferences(textInput.value);
      if (
        (!conversationCapability.isSuccess ||
          conversationCapability.isLoading) &&
        currentReferences.some((ref) => ref.kind === "conversation")
      ) {
        return Promise.reject(
          new Error(
            "Conversation capability is not available. Retry discovery before sending.",
          ),
        );
      }
      const reconciledDraft = reconcileConversationReferences(
        textInput.value,
        conversationReferences,
        conversationCapability,
        threadId,
      );
      const activeConversations = reconciledDraft.references;
      const referenceIds = activeConversations.map(
        (reference) => reference.threadId,
      );
      // Project-shelf attachments are already ingested thread-side (§9):
      // they join ``additional_kwargs.files`` as completed uploads without a
      // re-upload, and merge with any files uploaded in this send
      // (buildThreadSubmitMessages concatenates the two lists).
      const stagedFiles: FileInMessage[] = projectAttachments
        .filter(
          (file) =>
            !file.source_document_id ||
            currentReferences.some(
              (ref) =>
                ref.kind === "file" && ref.id === file.source_document_id,
            ),
        )
        .map((attachment) => ({
          filename: attachment.filename,
          size: attachment.size_bytes,
          path: attachment.virtual_path,
          status: "uploaded" as const,
        }));
      const skillReferences = [
        ...new Set(
          currentReferences
            .filter((ref) => ref.kind === "skill")
            .map((ref) => ref.id),
        ),
      ];
      if (skillReferences.length > MAX_EXPLICIT_SKILLS) {
        toast.warning(t.inputBox.mentionMultipleSkills);
        return Promise.reject(new Error("Too many skill references."));
      }
      const extensionMetadata = extensionMentionMetadata(textInput.value);
      if (
        (extensionMetadata.extension_mentions?.length ?? 0) >
        MAX_EXTENSION_MENTIONS
      ) {
        toast.warning(t.inputBox.mentionExtensionsLimit);
        return Promise.reject(new Error("Too many extension mentions"));
      }
      pendingDraftSubmissionRef.current = {
        key: draftKey,
        text: textInput.value,
        skillName: null,
      };
      // What this send carries, so a late onSent retires only that.
      const sendingLifetime = composerLifetimeRef.current;
      const sentDraftTexts = [textInput.value, reconciledDraft.text];
      const sentAttachmentPaths = new Set(
        projectAttachments.map((attachment) => attachment.virtual_path),
      );
      const additionalKwargs = {
        ...extensionMetadata,
        ...(allowWorkerReferences
          ? workerReferenceMetadata(textInput.value, workers, t.pages.untitled)
          : {}),
        ...(skillReferences.length
          ? { skill_references: skillReferences }
          : {}),
        ...(quotes.length ? buildReferenceMessageMetadata(quoteContexts) : {}),
        ...(referenceIds.length
          ? buildConversationReferenceMetadata(activeConversations)
          : {}),
        ...(stagedFiles.length > 0 ? { files: stagedFiles } : {}),
      };
      const submitOptions: InputBoxSubmitOptions = {
        attachmentUploads,
        // Enter can precede the effect that updates the chat's run context.
        resolvedSelection: pendingSelection,
        ...(Object.keys(additionalKwargs).length ? { additionalKwargs } : {}),
        ...(quotes.length
          ? {
              additionalInputMessages: [
                buildHiddenConversationQuoteMessage({
                  contexts: quoteContexts,
                }),
              ],
            }
          : {}),
        ...(referenceIds.length
          ? { conversationReferences: referenceIds }
          : {}),
        // Clear one-time state only once the send is genuinely dispatched.
        // `onSent` never fires for a dropped send or a failed attachment
        // upload, so a retry keeps its quotes, references and staged files.
        onSent: () => {
          if (composerLifetimeRef.current !== sendingLifetime) {
            // The upload finished after the composer moved to another
            // conversation or unmounted. Leave live state alone and retire
            // only what this send persisted, keeping anything a later
            // composer saved or staged since.
            retireSentComposerDraft(
              getSessionComposerDraftStorage(),
              draftKey,
              sentDraftTexts,
            );
            retireProjectAttachments(threadId, projectAttachments);
            return;
          }
          setMentionQuery(null);
          setMentionButtonOpen(false);
          if (pendingDraftSubmissionRef.current?.key === draftKey) {
            acceptedDraftRef.current = {
              key: draftKey,
              text: textInput.value,
              skillName: null,
            };
            pendingDraftSubmissionRef.current = null;
            latestDraftRef.current = null;
            invalidateDraftSaveTimer();
            clearComposerDraft(getSessionComposerDraftStorage(), draftKey);
          }
          sidecar?.clearConversationQuotes(quoteIds);
          setConversationReferences([]);
          setProjectAttachments((previous) =>
            previous.filter(
              (attachment) => !sentAttachmentPaths.has(attachment.virtual_path),
            ),
          );
        },
      };
      return onSubmit?.(message, submitOptions);
    },
    [
      textInput.value,
      conversationReferences,
      draftKey,
      attachmentUploads,
      invalidateDraftSaveTimer,
      onSubmit,
      projectAttachments,
      setProjectAttachments,
      reportUploadLimitViolations,
      pendingSelection,
      sidecar,
      t.inputBox.mentionMultipleSkills,
      t.inputBox.mentionExtensionsLimit,
      t.pages.untitled,
      allowWorkerReferences,
      workers,
      conversationCapability,
      threadId,
      uploadLimits,
    ],
  );

  const handleStopStreaming = useCallback(() => {
    // Roles denied runs:cancel must not interrupt the in-progress turn —
    // the Gateway would 403 the cancel anyway. The submit-button click is
    // the only live entry point today (handleSubmit returns early with the
    // pleaseWaitStreaming toast while streaming), but gate in the handler
    // as defense-in-depth so any future stop path is covered too.
    if (!canStopStreaming) {
      return;
    }
    // Mark the in-progress turn as user-interrupted so the next
    // streaming->ready transition does not suggest follow-ups for it.
    stoppedByUserRef.current = true;
    setFollowups([]);
    setFollowupsHidden(true);
    setFollowupsLoading(false);
    onStop?.();
  }, [canStopStreaming, onStop]);

  // Staged files and references travel with a message just like uploads.
  // A command with any of them attached starts a run.
  const stagedCount =
    projectAttachments.length +
    conversationReferences.length +
    inlineRefs.length;
  const classifySubmit = useCallback(
    (text: string, fileCount: number) =>
      getInputSubmitAction({
        text,
        fileCount: fileCount + stagedCount,
        status,
      }),
    [stagedCount, status],
  );

  const handleSubmit = useCallback(
    async (message: PromptInputMessage, event: FormEvent<HTMLFormElement>) => {
      // Keep the draft until recording and transcription have completed.
      if (voiceListening)
        return Promise.reject(new Error("voice-input-active"));
      if (mentionInFlight.current)
        return Promise.reject(new Error("Reference is loading"));
      const draftText = message.text;
      const unfinishedSuggestion =
        !managedWorkerMode &&
        unfinishedSuggestionSubmissions.current.has(event.nativeEvent);
      if (managedWorkerMode) {
        if (disabled || inputLocked || !canCreateRuns || !message.text.trim()) {
          throw new Error("Worker input is unavailable");
        }
        if (
          message.files.length ||
          projectAttachments.length ||
          conversationReferences.length ||
          inlineRefs.length ||
          sidecar?.conversationQuotes.length
        ) {
          toast.info(t.coordinationTasks.textOnly);
          throw new Error("Managed workers accept text only");
        }
        message = { ...message, text: message.text.trim() };
      }
      if (selectedWorkers.length > MAX_WORKER_REFERENCES) {
        toast.warning(t.inputBox.mentionWorkersLimit);
        return Promise.reject(new Error("Too many worker references."));
      }
      if (status === "streaming") {
        if (canSendBusyInput && onBusySubmit) {
          if (runInputInFlight.current)
            return Promise.reject(new Error("input-in-flight"));
          if (
            projectAttachments.length ||
            conversationReferences.length ||
            inlineReferences(message.text).length ||
            (sidecar?.conversationQuotes.length ?? 0) ||
            (!managedWorkerMode && message.text.trimStart().startsWith("/"))
          ) {
            toast.info(t.inputBox.runInputUnsupported);
            return Promise.reject(new Error("busy-input-unsupported"));
          }
          if (
            runInputMode === "steer" &&
            (!message.text.trim() || message.files.length)
          ) {
            toast.info(t.inputBox.runInputTextOnly);
            return Promise.reject(new Error("text-input-required"));
          }
          const files = message.files.flatMap(({ file }) =>
            file instanceof File ? [file] : [],
          );
          if (files.length !== message.files.length) {
            toast.error(t.uploads.notReady);
            return Promise.reject(new Error("Attachments not ready."));
          }
          if (!files.length && !message.text.trim()) {
            return Promise.reject(new Error("empty-input"));
          }
          const { violations } = validateUploadLimits([], files, uploadLimits);
          if (violations.length) {
            reportUploadLimitViolations(violations);
            return Promise.reject(new Error("Attachment limits exceeded."));
          }
          if (unfinishedSuggestion) rejectUnfinishedSuggestion(draftText);
          abortVoiceInput();
          runInputInFlight.current = true;
          setRunInputSending(true);
          try {
            await onBusySubmit(message.text, runInputMode, files);
            return;
          } finally {
            runInputInFlight.current = false;
            setRunInputSending(false);
          }
        }
        toast.info(t.inputBox.pleaseWaitStreaming);
        return Promise.reject(new Error("streaming"));
      }
      abortVoiceInput();
      if (managedWorkerMode) {
        await submitThreadMessage(message);
        return;
      }
      message = { ...message, text: readableReferences(message.text) };
      const submitAction = classifySubmit(message.text, message.files.length);
      // Check before goal preparation or persistence, which can clear the draft.
      const willStartRun = startsRun(submitAction);
      if (willStartRun && !canCreateRuns) {
        toast.info(t.inputBox.startTurnUnavailable);
        return Promise.reject(new Error("runs-create-denied"));
      }
      if (willStartRun && agentModelUnavailable) {
        // Enter can submit the form directly. Reject to preserve the draft.
        return Promise.reject(new Error("Agent model unavailable"));
      }
      if (willStartRun && unfinishedSuggestion) {
        rejectUnfinishedSuggestion(draftText);
      }
      if (submitAction.kind === "goal") {
        if (
          submitAction.command.kind === "set" &&
          isGoalObjectiveTooLong(submitAction.command.objective)
        ) {
          toast.error(
            t.inputBox.goalTooLong.replace("{max}", () =>
              String(MAX_GOAL_OBJECTIVE_CHARS),
            ),
          );
          // Reject so the composer keeps the user's text for editing instead of
          // clearing it (PromptInput only preserves input on a rejected submit).
          return Promise.reject(new Error("goal-too-long"));
        }
        if (submitAction.command.kind === "set") {
          // A goal-set PUT creates the thread server-side when missing, so a
          // project-scoped new chat must assign membership first. The prepare
          // callback toasts its own failure; reject so the composer keeps the
          // text for a retry instead of issuing an unassigned goal.
          //
          // Fence against conversation switches while preparation runs: the
          // goal PUT registers its AbortController only when it starts, so
          // the thread-change/unmount cleanup cannot cancel an in-flight
          // prepare. Capture the goal-request epoch before the await — the
          // cleanup bumps it via abortGoalRequest — and drop the stale
          // continuation before it can clear the new conversation's composer
          // or launch the abandoned submission.
          const requestEpoch = goalRequestStateRef.current.sequence;
          try {
            await onPrepareThread?.();
          } catch (error) {
            return Promise.reject(
              error instanceof Error
                ? error
                : new Error("thread preparation failed"),
            );
          }
          if (goalRequestStateRef.current.sequence !== requestEpoch) {
            // Reject (not resolve) so PromptInput keeps the current
            // conversation's composer text untouched.
            return Promise.reject(new Error("goal-preparation-stale"));
          }
        }
        promptHistoryIndexRef.current = null;
        promptHistoryDraftRef.current = "";
        setFollowups([]);
        setFollowupsHidden(false);
        setFollowupsLoading(false);
        const result = await handleGoalCommand(submitAction.command);
        if (result !== "saved") {
          // Reject so PromptInput leaves the composer alone: a failed command
          // keeps the /goal text for a retry, and a stale one leaves it to the
          // request or conversation that replaced it.
          return Promise.reject(new Error(`goal-command-${result}`));
        }
        // Only start a run when a goal was actually saved; status/clear never run.
        if (submitAction.command.kind === "set") {
          return submitThreadMessage({
            ...message,
            text: submitAction.command.objective,
            files: [],
          });
        }
        return;
      }
      if (submitAction.kind === "compact") {
        return handleCompactCommand();
      }
      if (submitAction.kind === "empty") {
        return;
      }
      await submitThreadMessage(message);
      if (suggestionPlaceholderFor(draftText)) {
        // This handler holds the same attachment snapshot as PromptInput's
        // submit. Remove those files before opting out of its text clearing.
        for (const { id } of attachmentParts) {
          removeAttachment(id);
        }
        throw new Error("Preserving a newer suggestion template draft.");
      }
    },
    [
      abortVoiceInput,
      attachmentParts,
      removeAttachment,
      suggestionPlaceholderFor,
      rejectUnfinishedSuggestion,
      voiceListening,
      canCreateRuns,
      agentModelUnavailable,
      classifySubmit,
      canSendBusyInput,
      onBusySubmit,
      runInputMode,
      handleCompactCommand,
      handleGoalCommand,
      onPrepareThread,
      disabled,
      inputLocked,
      managedWorkerMode,
      projectAttachments.length,
      conversationReferences.length,
      inlineRefs,
      selectedWorkers.length,
      t.inputBox.mentionWorkersLimit,
      reportUploadLimitViolations,
      sidecar?.conversationQuotes.length,
      status,
      submitThreadMessage,
      t.coordinationTasks.textOnly,
      t.inputBox.goalTooLong,
      t.inputBox.pleaseWaitStreaming,
      t.inputBox.runInputTextOnly,
      t.inputBox.runInputUnsupported,
      t.inputBox.startTurnUnavailable,
      t.uploads.notReady,
      uploadLimits,
    ],
  );

  const requestFormSubmit = useCallback(() => {
    const form = promptRootRef.current?.querySelector("form");
    form?.requestSubmit();
  }, []);

  const handleFollowupClick = useCallback(
    (suggestion: string) => {
      if (status === "streaming") {
        return;
      }
      const current = (textInput.value ?? "").trim();
      if (current) {
        setPendingSuggestion(suggestion);
        setConfirmOpen(true);
        return;
      }
      textInput.setInput(suggestion);
      setFollowupsHidden(true);
      setTimeout(() => requestFormSubmit(), 0);
    },
    [requestFormSubmit, status, textInput],
  );

  const confirmFollowupSend = useCallback(
    (mode: "append" | "replace") => {
      setConfirmOpen(false);
      if (!pendingSuggestion) return;

      const draft = textInput.value;
      const current = mode === "append" ? draft.trim() : "";
      const leadingWhitespace = draft.length - draft.trimStart().length;
      const next = current
        ? `${current}\n${pendingSuggestion}`
        : pendingSuggestion;
      setSuggestionPlaceholder(
        next,
        current
          ? moveSuggestionTemplatePlaceholderThroughEdits(
              suggestionPlaceholderFor(draft),
              [{ start: 0, end: leadingWhitespace, delta: -leadingWhitespace }],
            )
          : undefined,
      );
      textInput.setInput(next);
      setFollowupsHidden(true);
      setPendingSuggestion(null);
      setTimeout(() => requestFormSubmit(), 0);
    },
    [
      pendingSuggestion,
      requestFormSubmit,
      setSuggestionPlaceholder,
      suggestionPlaceholderFor,
      textInput,
    ],
  );

  const slashCommandQuery = useMemo(
    () => getLeadingSlashCommandQuery(textInput.value ?? ""),
    [textInput.value],
  );
  const goalObjectiveCounter = useMemo(
    () => getGoalObjectiveCounter(textInput.value ?? ""),
    [textInput.value],
  );
  const commandSuggestions = useMemo(
    () =>
      slashCommandQuery === null || hasInlineReferences
        ? []
        : getMatchingSlashCommands(slashCommandQuery, builtinSlashCommands),
    [builtinSlashCommands, hasInlineReferences, slashCommandQuery],
  );
  const showCommandSuggestions =
    !managedWorkerMode &&
    !disabled &&
    textareaFocused &&
    slashCommandQuery !== null &&
    commandSuggestions.length > 0 &&
    dismissedCommandSuggestionValue !== textInput.value;
  const isComposerDisabled = disabled === true;
  const isMockThread = isMock === true;
  const composerLocked =
    isComposerDisabled ||
    inputLocked ||
    polishingInput ||
    mentionBusy ||
    runInputSending;
  const showMentions =
    !managedWorkerMode &&
    !disabled &&
    !polishingInput &&
    (mentionButtonOpen || mentionQuery !== null);
  useLayoutEffect(() => {
    if (!showMentions) return;
    const place = () => {
      const box = promptRootRef.current?.getBoundingClientRect();
      if (!box) return;
      const top = box.top - 12;
      const bottom = window.innerHeight - box.bottom - 12;
      const above = top >= bottom;
      setMentionPlacement({
        above,
        maxHeight: Math.max(100, above ? top : bottom),
      });
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [showMentions]);
  const closeMentions = useCallback(() => {
    if (mentionInFlight.current) return;
    dismissedMention.current = `${textInput.value}:${mentionQuery?.end}`;
    setMentionQuery(null);
    setMentionButtonOpen(false);
    setMentionError(null);
  }, [textInput.value, mentionQuery]);
  const rememberComposerCaret = useCallback(() => {
    const caret = inlineSkillTextRef.current
      ? referenceCaret(inlineSkillTextRef.current)
      : textareaRef.current?.selectionStart;
    if (caret != null) composerCaretRef.current = caret;
  }, []);
  const openMentions = useCallback(() => {
    dismissedMention.current = null;
    rememberComposerCaret();
    setMentionQuery(null);
    setMentionButtonOpen(true);
    setMentionError(null);
  }, [rememberComposerCaret]);
  const updateMentionQuery = useCallback(
    (value: string, caret: number | null) => {
      if (managedWorkerMode) return;
      if (caret !== null) composerCaretRef.current = caret;
      if (dismissedMention.current === `${value}:${caret}`) return;
      dismissedMention.current = null;
      setMentionButtonOpen(false);
      setMentionError(null);
      setMentionQuery(caret === null ? null : getMentionQuery(value, caret));
    },
    [managedWorkerMode],
  );
  const focusComposerAt = useCallback((offset: number) => {
    const textarea = textareaRef.current;
    if (textarea) {
      textarea.focus();
      textarea.setSelectionRange(offset, offset);
    } else if (inlineSkillTextRef.current)
      focusReferenceAt(inlineSkillTextRef.current, offset);
    composerCaretRef.current = offset;
  }, []);
  const insertWorkerReference = useCallback(
    (
      worker: WorkerReference,
      closeForReference?: (restoreFocus: () => void) => void,
    ) => {
      if (!allowWorkerReferences || composerLocked || mentionInFlight.current)
        return;
      const value = textInput.value;
      const caret = Math.min(
        composerCaretRef.current ?? value.length,
        value.length,
      );
      let focusOffset = caret;
      let next = value;
      if (!selectedWorkers.includes(worker.taskId)) {
        if (selectedWorkers.length >= MAX_WORKER_REFERENCES) {
          toast.warning(t.inputBox.mentionWorkersLimit);
        } else {
          const prefix =
            caret > 0 && !/\s$/.test(value.slice(0, caret)) ? " " : "";
          const insertion =
            prefix +
            referenceToken("worker", worker.taskId, worker.title) +
            " ";
          next = value.slice(0, caret) + insertion + value.slice(caret);
          focusOffset = caret + insertion.length;
          composerCaretRef.current = focusOffset;
        }
      }
      flushSync(() => {
        closeForReference?.(() => focusComposerAt(focusOffset));
        closeMentions();
        if (next !== value) textInput.setInput(next);
      });
      if (next !== value) {
        scheduleDraftSave({ text: next, skillName: null }, draftKey);
        flushLatestDraft(draftKey);
      }
      focusComposerAt(focusOffset);
      if (
        document.activeElement !==
        (inlineSkillTextRef.current ?? textareaRef.current)
      ) {
        const lifetime = composerLifetimeRef.current;
        requestAnimationFrame(() => {
          if (lifetime === composerLifetimeRef.current)
            focusComposerAt(focusOffset);
        });
      }
    },
    [
      allowWorkerReferences,
      composerLocked,
      textInput,
      selectedWorkers,
      closeMentions,
      t.inputBox.mentionWorkersLimit,
      draftKey,
      scheduleDraftSave,
      flushLatestDraft,
      focusComposerAt,
    ],
  );
  const insertWorkerReferenceRef = useRef(insertWorkerReference);
  useLayoutEffect(() => {
    insertWorkerReferenceRef.current = insertWorkerReference;
  }, [insertWorkerReference]);
  useEffect(() => {
    if (!allowWorkerReferences || composerLocked || !registerReferenceTarget)
      return;
    registerReferenceTarget((worker, closeForReference) =>
      insertWorkerReferenceRef.current(worker, closeForReference),
    );
    return () => registerReferenceTarget(null);
  }, [
    allowWorkerReferences,
    composerLocked,
    registerReferenceTarget,
    threadId,
  ]);
  const selectMention = useCallback(
    async (selection: MentionSelection) => {
      if (
        mentionInFlight.current ||
        disabled ||
        polishingInput ||
        (selection.kind === "worker" && !allowWorkerReferences)
      )
        return;
      const epoch = mentionEpoch.current;
      const originalText = textInput.value;
      const caret =
        mentionQuery?.start ??
        Math.min(
          composerCaretRef.current ?? originalText.length,
          originalText.length,
        );
      const selectionId =
        selection.kind === "skill"
          ? selection.skill.name
          : selection.kind === "conversation"
            ? selection.reference.threadId
            : selection.kind === "extension"
              ? extensionMentionId(selection.reference)
              : selection.kind === "worker"
                ? selection.worker.taskId
                : null;
      const selected = selectionId
        ? inlineRefs.filter(
            (ref) => ref.kind === selection.kind && ref.id === selectionId,
          )
        : [];
      if (selected.length > 0) {
        const removals = mentionQuery ? [...selected, mentionQuery] : selected;
        removals.sort((a, b) => b.start - a.start);
        let next = originalText;
        for (const { start, end } of removals) {
          next = next.slice(0, start) + next.slice(end);
        }
        const placeholder = suggestionPlaceholderFor(originalText);
        if (placeholder) {
          setSuggestionPlaceholder(
            next,
            moveSuggestionTemplatePlaceholderThroughEdits(
              placeholder,
              removals.map(({ start, end }) => ({
                start,
                end,
                delta: start - end,
              })),
            ),
          );
        }
        if (selection.kind === "conversation")
          setConversationReferences((previous) =>
            previous.filter((ref) => ref.threadId !== selectionId),
          );
        flushSync(() => {
          textInput.setInput(next);
          setMentionQuery(null);
          setMentionButtonOpen(false);
        });
        focusComposerAt(Math.min(caret, next.length));
        return;
      }
      let token = "";
      if (selection.kind === "worker") {
        if (selectedWorkers.length >= MAX_WORKER_REFERENCES) {
          toast.warning(t.inputBox.mentionWorkersLimit);
          return;
        }
        token = referenceToken(
          "worker",
          selection.worker.taskId,
          selection.worker.title,
        );
      }
      if (selection.kind === "skill")
        token = referenceToken(
          "skill",
          selection.skill.name,
          selection.skill.name,
        );
      if (selection.kind === "conversation")
        token = referenceToken(
          "conversation",
          selection.reference.threadId,
          selection.reference.title,
        );
      if (selection.kind === "extension")
        token = referenceToken(
          "extension",
          extensionMentionId(selection.reference),
          selection.reference.label,
        );
      if (selection.kind === "file")
        token = referenceToken(
          "file",
          selection.document.id,
          selection.document.name,
        );
      const inserted = token ? token + " " : "";
      const nextText =
        originalText.slice(0, caret) +
        inserted +
        originalText.slice(mentionQuery?.end ?? caret);
      if (selection.kind === "file") {
        if (!projectId) return;
        const duplicate = projectAttachments.some(
          (file) =>
            file.source_document_id === selection.document.id &&
            file.source_project_id === projectId,
        );
        if (!duplicate) {
          const allSizes = [
            ...projectAttachments.map((file) => file.size_bytes),
            ...attachments.files.map((file) => file.file?.size ?? 0),
            selection.document.size_bytes,
          ];
          if (
            uploadLimits &&
            (allSizes.length > uploadLimits.max_files ||
              allSizes.reduce((a, b) => a + b, 0) >
                uploadLimits.max_total_size ||
              selection.document.size_bytes > uploadLimits.max_file_size)
          ) {
            setMentionError(
              t.uploads.limitsHint(
                uploadLimits.max_files,
                formatUploadSize(uploadLimits.max_file_size),
                formatUploadSize(uploadLimits.max_total_size),
              ),
            );
            return;
          }
          mentionInFlight.current = true;
          setMentionBusy(true);
          setMentionError(null);
          try {
            await onPrepareThread?.();
            if (epoch !== mentionEpoch.current) return;
            const attached = await attachProjectDocument(
              projectId,
              selection.document.id,
              threadId,
            );
            if (epoch !== mentionEpoch.current) return;
            setProjectAttachments((previous) => [
              ...previous.filter(
                (file) => file.virtual_path !== attached.virtual_path,
              ),
              {
                ...attached,
                source_document_id: selection.document.id,
                source_project_id: projectId,
              },
            ]);
          } catch {
            if (epoch === mentionEpoch.current)
              setMentionError(t.inputBox.mentionAttachFailed);
            return;
          } finally {
            if (epoch === mentionEpoch.current) {
              mentionInFlight.current = false;
              setMentionBusy(false);
            }
          }
        }
      } else if (selection.kind === "conversation") {
        setConversationReferences((previous) =>
          previous.some(
            (item) => item.threadId === selection.reference.threadId,
          )
            ? previous
            : [...previous, selection.reference],
        );
      } else if (selection.kind === "upload") {
        // Keep the native file dialog in the user gesture for browser permission.
        attachments.openFileDialog();
      }
      updateSuggestionPlaceholder(nextText, {
        start: caret,
        end: mentionQuery?.end ?? caret,
      });
      if (
        selection.kind === "file" &&
        onReferenceFileAttached &&
        draftThreadId !== threadId
      ) {
        // A prepared new conversation now owns real files. Move its draft to
        // the durable identity before the page replaces /new with that ID.
        const storage = getSessionComposerDraftStorage();
        const nextKey = buildComposerDraftKey({
          userId: user?.id ?? "anonymous",
          agentName:
            draftAgentName ??
            (typeof context.agent_name === "string"
              ? context.agent_name
              : null),
          threadId,
        });
        writeComposerDraft(storage, nextKey, {
          text: nextText,
          skillName: null,
          suggestionPlaceholder: suggestionPlaceholderFor(nextText),
          ...(conversationReferences.length ? { conversationReferences } : {}),
        });
        invalidateDraftSaveTimer();
        latestDraftRef.current = null;
        clearComposerDraft(storage, draftKey);
      }
      // Commit the replacement editor before restoring its selection. Deferring
      // to the next frame can misplace typing or overwrite a later caret move.
      flushSync(() => {
        textInput.setInput(nextText);
        setMentionQuery(null);
        setMentionButtonOpen(false);
        setMentionError(null);
      });
      focusComposerAt(caret + inserted.length);
      if (selection.kind === "file") onReferenceFileAttached?.();
    },
    [
      allowWorkerReferences,
      attachments,
      context.agent_name,
      conversationReferences,
      draftAgentName,
      draftKey,
      draftThreadId,
      inlineRefs,
      setSuggestionPlaceholder,
      suggestionPlaceholderFor,
      updateSuggestionPlaceholder,
      invalidateDraftSaveTimer,
      onReferenceFileAttached,
      user?.id,
      disabled,
      focusComposerAt,
      mentionQuery,
      onPrepareThread,
      polishingInput,
      projectAttachments,
      projectId,
      setProjectAttachments,
      selectedWorkers,
      t,
      textInput,
      threadId,
      uploadLimits,
    ],
  );
  useEffect(() => {
    if (!showMentions) return;
    const dismiss = (event: PointerEvent) => {
      if (
        event.target instanceof Node &&
        !promptRootRef.current?.contains(event.target)
      )
        closeMentions();
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [showMentions, closeMentions]);
  // A denied runs:cancel role sees a disabled stop affordance, not a removed
  // one — the composer must still show that a turn is in flight.
  const stopDenied = status === "streaming" && !canStopStreaming;
  // Mirror for runs:create on the send side. While streaming the button is
  // the stop affordance (gated above), so the send denial only applies to
  // the send state.
  const sendDenied = status !== "streaming" && !canCreateRuns;
  // Enter checks the button before submitting, so allow commands that can
  // run without a model even while the catalog is unavailable.
  const draftAction = agentModelUnavailable
    ? classifySubmit(
        readableReferences(textInput.value),
        attachmentParts.length,
      )
    : undefined;
  const modelBlocksSubmit =
    draftAction !== undefined &&
    (draftAction.kind === "empty" || startsRun(draftAction));
  const submitTitle = stopDenied
    ? t.inputBox.stopStreamingUnavailable
    : sendDenied
      ? t.inputBox.startTurnUnavailable
      : status === "streaming"
        ? t.inputBox.stopRun
        : undefined;
  const inputPolishUndoAvailable =
    !polishingInput &&
    inputPolishUndo !== null &&
    (textInput.value ?? "") === inputPolishUndo.rewrittenText;
  const inputPolishDisabled =
    voiceListening ||
    isComposerDisabled ||
    isMockThread ||
    polishingInput ||
    (!inputPolishUndoAvailable &&
      (status === "streaming" ||
        slashCommandQuery !== null ||
        !canPolishInput(textInput.value ?? "")));
  const toggleVoiceInput = useCallback(() => {
    if (voiceListening) {
      stopVoiceInput();
      return;
    }
    if (composerLocked || !voiceCapability || !voiceInputSupported) return;
    abortInputPolishRequest();
    setInputPolishUndo(null);
    promptHistoryIndexRef.current = null;
    promptHistoryDraftRef.current = "";
    voiceBaseTextRef.current = textInput.value ?? "";
    setMentionQuery(null);
    setMentionButtonOpen(false);
    void startVoiceInput();
    if (inlineSkillTextRef.current)
      focusContentEditableEnd(inlineSkillTextRef.current);
    else textareaRef.current?.focus();
  }, [
    abortInputPolishRequest,
    composerLocked,
    voiceCapability,
    voiceInputSupported,
    startVoiceInput,
    stopVoiceInput,
    textInput.value,
    voiceListening,
  ]);

  const cancelVoiceInput = useCallback(() => {
    abortVoiceInput();
    if (inlineSkillTextRef.current)
      focusContentEditableEnd(inlineSkillTextRef.current);
    else textareaRef.current?.focus();
  }, [abortVoiceInput]);

  const handleVoiceKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      if (
        !voiceCapability ||
        !voiceInputSupported ||
        !(event.target instanceof Node) ||
        !event.currentTarget.contains(event.target) ||
        isIMEComposing(event) ||
        event.repeat
      )
        return;
      if (
        event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        !event.shiftKey &&
        event.key.toLowerCase() === "m"
      ) {
        event.preventDefault();
        event.stopPropagation();
        toggleVoiceInput();
      } else if (voiceListening && event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancelVoiceInput();
      } else if (
        voiceListening &&
        event.key === "Enter" &&
        !event.shiftKey &&
        (event.target === textareaRef.current ||
          inlineSkillTextRef.current?.contains(event.target))
      ) {
        event.preventDefault();
        event.stopPropagation();
        stopVoiceInput();
      }
    },
    [
      cancelVoiceInput,
      stopVoiceInput,
      toggleVoiceInput,
      voiceListening,
      voiceCapability,
      voiceInputSupported,
    ],
  );

  useEffect(() => {
    if (composerLocked && voiceListening) {
      abortVoiceInput();
    }
  }, [abortVoiceInput, composerLocked, voiceListening]);

  useEffect(() => {
    setCommandSuggestionIndex(0);
  }, [slashCommandQuery, commandSuggestions.length]);

  const applyCommandSuggestion = useCallback(
    (suggestion: SlashCommandSuggestion) => {
      const nextValue = `/${suggestion.name} `;
      // Commit the controlled text before moving the caret so React's selection
      // restoration cannot put fast typing back inside the command name.
      flushSync(() => {
        textInput.setInput(nextValue);
        setDismissedCommandSuggestionValue(nextValue);
      });
      const editor = inlineSkillTextRef.current;
      if (editor) {
        focusReferenceAt(editor, nextValue.length);
      } else {
        focusComposerAt(nextValue.length);
      }
    },
    [focusComposerAt, textInput],
  );

  const handleCommandSuggestionKeyDown = useCallback(
    (event: KeyboardEvent<HTMLElement>) => {
      if (!showCommandSuggestions) {
        return;
      }

      if (event.key === "ArrowDown") {
        event.preventDefault();
        setCommandSuggestionIndex(
          (index) => (index + 1) % commandSuggestions.length,
        );
        return;
      }

      if (event.key === "ArrowUp") {
        event.preventDefault();
        setCommandSuggestionIndex(
          (index) =>
            (index - 1 + commandSuggestions.length) % commandSuggestions.length,
        );
        return;
      }

      if (event.key === "Enter" || event.key === "Tab") {
        if (event.shiftKey) {
          return;
        }
        event.preventDefault();
        const selectedCommand = commandSuggestions[commandSuggestionIndex];
        if (selectedCommand) {
          applyCommandSuggestion(selectedCommand);
        }
        return;
      }

      if (event.key === "Escape") {
        event.preventDefault();
        setDismissedCommandSuggestionValue(textInput.value);
      }
    },
    [
      applyCommandSuggestion,
      showCommandSuggestions,
      commandSuggestionIndex,
      commandSuggestions,
      textInput.value,
    ],
  );

  const setPromptHistoryValue = useCallback(
    (value: string, placeholder?: SuggestionTemplatePlaceholder) => {
      setSuggestionPlaceholder(value, placeholder);
      textInput.setInput(value);
      requestAnimationFrame(() => {
        if (inlineSkillTextRef.current)
          focusReferenceAt(inlineSkillTextRef.current, value.length);
        else {
          const textarea = textareaRef.current;
          textarea?.focus();
          textarea?.setSelectionRange(value.length, value.length);
        }
      });
    },
    [setSuggestionPlaceholder, textInput],
  );

  const handlePolishInput = useCallback(async () => {
    if (inputPolishDisabled) {
      return;
    }

    const originalText = textInput.value ?? "";
    const controller = new AbortController();
    inputPolishRequestRef.current.controller?.abort();
    const sequence = inputPolishRequestRef.current.sequence + 1;
    inputPolishRequestRef.current = {
      controller,
      sequence,
    };
    setPolishingInput(true);

    try {
      const result = await polishInputDraft(
        {
          text: polishTextWithReferences(originalText),
          locale,
          thread_id: threadId,
        },
        { signal: controller.signal },
      );

      const isCurrentRequest =
        inputPolishRequestRef.current.controller === controller &&
        inputPolishRequestRef.current.sequence === sequence &&
        !controller.signal.aborted;
      if (!isCurrentRequest) {
        return;
      }

      if (!result.changed) {
        toast.info(t.inputBox.inputPolishNoChanges);
        return;
      }
      const rewrittenText = restoreReferenceLabels(
        originalText,
        result.rewritten_text.trim(),
      );
      if (rewrittenText === null) {
        toast.error(t.inputBox.inputPolishReferenceMismatch);
        return;
      }
      if (!rewrittenText || rewrittenText === originalText) {
        toast.info(t.inputBox.inputPolishNoChanges);
        return;
      }
      const originalPlaceholder = suggestionPlaceholderFor(originalText);
      let rewrittenPlaceholder: SuggestionTemplatePlaceholder | undefined;
      if (originalPlaceholder) {
        const { text } = originalPlaceholder;
        const start = findUniqueTextOutsideReferences(rewrittenText, text);
        // A rewrite can reorder the text. Carry the field forward only when
        // its occurrence is unambiguous in both versions.
        if (
          start === undefined ||
          findUniqueTextOutsideReferences(originalText, text) !==
            originalPlaceholder.start
        ) {
          toast.warning(t.inputBox.suggestionPlaceholderRequired);
          focusSuggestionPlaceholder(originalText);
          return;
        }
        rewrittenPlaceholder = { text, start, end: start + text.length };
      }

      // Applying the rewrite replaces the draft outside the textarea change
      // handler, so clear any in-progress history browse state; otherwise a
      // stale index would let the next ArrowDown overwrite the rewrite.
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
      setInputPolishUndo({
        originalText,
        rewrittenText,
        suggestionPlaceholder: originalPlaceholder,
      });
      setPromptHistoryValue(rewrittenText, rewrittenPlaceholder);
    } catch (error) {
      const isCurrentRequest =
        inputPolishRequestRef.current.controller === controller &&
        inputPolishRequestRef.current.sequence === sequence;
      if (isAbortError(error) || !isCurrentRequest) {
        return;
      }
      toast.error(
        error instanceof Error ? error.message : t.inputBox.inputPolishFailed,
      );
    } finally {
      if (
        inputPolishRequestRef.current.controller === controller &&
        inputPolishRequestRef.current.sequence === sequence
      ) {
        inputPolishRequestRef.current.controller = null;
        setPolishingInput(false);
      }
    }
  }, [
    focusSuggestionPlaceholder,
    inputPolishDisabled,
    locale,
    setPromptHistoryValue,
    suggestionPlaceholderFor,
    t.inputBox.inputPolishFailed,
    t.inputBox.inputPolishNoChanges,
    t.inputBox.inputPolishReferenceMismatch,
    t.inputBox.suggestionPlaceholderRequired,
    textInput,
    threadId,
  ]);

  const handleUndoInputPolish = useCallback(() => {
    if (!inputPolishUndoAvailable || inputPolishUndo === null) {
      return;
    }
    promptHistoryIndexRef.current = null;
    promptHistoryDraftRef.current = "";
    setPromptHistoryValue(
      inputPolishUndo.originalText,
      inputPolishUndo.suggestionPlaceholder,
    );
    setInputPolishUndo(null);
  }, [inputPolishUndo, inputPolishUndoAvailable, setPromptHistoryValue]);

  const handlePromptHistoryKeyDown = useCallback(
    (event: KeyboardEvent<HTMLElement>) => {
      if (
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        event.shiftKey ||
        isIMEComposing(event) ||
        promptHistory.length === 0 ||
        (event.key !== "ArrowUp" && event.key !== "ArrowDown")
      ) {
        return;
      }

      const currentValue = textInput.value ?? "";
      const currentHistoryIndex = promptHistoryIndexRef.current;
      const isBrowsingHistory = currentHistoryIndex !== null;

      if (!isBrowsingHistory && currentValue.length > 0) {
        return;
      }

      if (event.key === "ArrowUp") {
        event.preventDefault();
        const nextIndex = isBrowsingHistory
          ? Math.max(currentHistoryIndex - 1, 0)
          : promptHistory.length - 1;
        if (!isBrowsingHistory) {
          promptHistoryDraftRef.current = currentValue;
        }
        promptHistoryIndexRef.current = nextIndex;
        setPromptHistoryValue(promptHistory[nextIndex] ?? "");
        return;
      }

      if (!isBrowsingHistory) {
        return;
      }

      event.preventDefault();
      if (currentHistoryIndex >= promptHistory.length - 1) {
        promptHistoryIndexRef.current = null;
        setPromptHistoryValue(promptHistoryDraftRef.current);
        promptHistoryDraftRef.current = "";
        return;
      }

      const nextIndex = currentHistoryIndex + 1;
      promptHistoryIndexRef.current = nextIndex;
      setPromptHistoryValue(promptHistory[nextIndex] ?? "");
    },
    [promptHistory, setPromptHistoryValue, textInput.value],
  );

  const draftOccupied =
    textInput.value !== "" ||
    attachmentParts.length > 0 ||
    projectAttachments.length > 0 ||
    voiceListening ||
    showMentions ||
    composerLocked;
  const inlineSuggestion =
    inlineMode &&
    suggestionsEnabled &&
    status === "ready" &&
    hydratedDraftKey === draftKey &&
    !draftOccupied &&
    canCreateRuns &&
    !isMock
      ? candidate
      : undefined;

  const dismissInlineSuggestion = useCallback(() => {
    if (pendingTurn.current) pendingTurn.current.edited = true;
    if (inlineMode) {
      suggestionRequest.current?.abort();
      setCandidate(undefined);
    }
  }, [inlineMode]);

  const acceptInlineSuggestion = useCallback(() => {
    if (
      !inlineSuggestion ||
      suggestionRequest.current?.signal.aborted ||
      textareaComposing.current ||
      inlineSkillComposingRef.current ||
      textareaRef.current?.value ||
      inlineSkillTextRef.current?.textContent
    )
      return;
    flushSync(() => {
      dismissInlineSuggestion();
      textInput.setInput(inlineSuggestion);
    });
    focusComposerAt(inlineSuggestion.length);
  }, [dismissInlineSuggestion, focusComposerAt, inlineSuggestion, textInput]);

  const handleInlineSuggestionKeyDown = useCallback(
    (event: KeyboardEvent<HTMLElement>) => {
      if (
        !inlineSuggestion ||
        event.defaultPrevented ||
        event.shiftKey ||
        event.metaKey ||
        event.altKey ||
        event.ctrlKey ||
        (event.key !== "Tab" && event.key !== "Escape")
      )
        return;
      event.preventDefault();
      if (event.key === "Tab") acceptInlineSuggestion();
      else dismissInlineSuggestion();
    },
    [acceptInlineSuggestion, dismissInlineSuggestion, inlineSuggestion],
  );

  const handlePromptTextareaKeyDown = useCallback(
    (event: KeyboardEvent<HTMLElement>) => {
      // Same rule as the inline-skill editor: the catalog's navigation keys must
      // win over Enter-to-submit, but not mid-composition, where Enter belongs
      // to the IME candidate rather than the list. Safari's confirming Enter
      // carries neither composition flag; PromptInputTextarea drops it before
      // this handler runs.
      if (!isIMEComposing(event, textareaComposing.current)) {
        if (showMentions) mentionPickerRef.current?.onKeyDown(event);
        if (event.defaultPrevented) return;
        handleCommandSuggestionKeyDown(event);
        handleInlineSuggestionKeyDown(event);
        if (event.defaultPrevented) {
          return;
        }
      }
      if (event.defaultPrevented) {
        return;
      }
      handlePromptHistoryKeyDown(event);
    },
    [
      showMentions,
      handlePromptHistoryKeyDown,
      handleCommandSuggestionKeyDown,
      handleInlineSuggestionKeyDown,
    ],
  );

  const handlePromptTextareaChange = useCallback(
    (event: ChangeEvent<HTMLTextAreaElement>) => {
      acceptedDraftRef.current = null;
      pendingDraftSubmissionRef.current = null;
      updateMentionQuery(
        event.currentTarget.value,
        event.currentTarget.selectionStart,
      );
      if (voiceListening) {
        abortVoiceInput();
      }
      abortInputPolishRequest();
      setInputPolishUndo(null);
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
      scheduleDraftSave({
        text: event.currentTarget.value,
        skillName: null,
      });
    },
    [
      abortInputPolishRequest,
      abortVoiceInput,
      scheduleDraftSave,
      updateMentionQuery,
      voiceListening,
    ],
  );

  const updateInlineSkillTextInput = useCallback(
    (element: HTMLElement, selection?: { start: number; end: number }) => {
      acceptedDraftRef.current = null;
      pendingDraftSubmissionRef.current = null;
      if (voiceListening) {
        abortVoiceInput();
      }
      promptHistoryIndexRef.current = null;
      promptHistoryDraftRef.current = "";
      const nextText = readReferenceEditor(element);
      updateSuggestionPlaceholder(nextText, selection);
      const refs = inlineReferences(nextText);
      setConversationReferences((previous) => {
        const known = new Map(conversationReferenceCache.current);
        for (const reference of previous)
          known.set(reference.threadId, reference);
        return reconcileConversationReferences(
          nextText,
          [...known.values()],
          conversationCapability,
          threadId,
        ).references;
      });
      setProjectAttachments((previous) => {
        const ids = new Set(
          refs.filter((ref) => ref.kind === "file").map((ref) => ref.id),
        );
        return [
          ...previous.filter((file) => !file.source_document_id),
          ...[...ids].flatMap((id) => {
            const file = projectReferenceCache.current.get(id);
            return file ? [file] : [];
          }),
        ];
      });
      abortInputPolishRequest();
      setInputPolishUndo(null);
      const caret = referenceCaret(element);
      textInput.setInput(nextText);
      updateMentionQuery(nextText, caret);
      // The inline editor stays mounted after its last reference is removed.
      // Keep its native caret instead of scheduling a stale position that can
      // overwrite the caret set by a subsequently selected command.
      scheduleDraftSave({
        text: nextText,
        skillName: null,
      });
    },
    [
      conversationCapability,
      threadId,
      abortVoiceInput,
      abortInputPolishRequest,
      setProjectAttachments,
      scheduleDraftSave,
      textInput,
      updateMentionQuery,
      updateSuggestionPlaceholder,
      voiceListening,
    ],
  );

  useLayoutEffect(() => {
    if (hasInlineReferences) setInlineEditorActive(true);
    const element = inlineSkillTextRef.current;
    if (element && !inlineSkillComposingRef.current)
      renderReferenceEditor(element, textInput.value);
  }, [hasInlineReferences, textInput.value]);

  const handleInlineSkillInput = useCallback(
    (event: FormEvent<HTMLSpanElement>) => {
      updateInlineSkillTextInput(event.currentTarget);
    },
    [updateInlineSkillTextInput],
  );

  const insertInlineSkillText = useCallback(
    (element: HTMLElement, text: string) => {
      const selection = referenceSelection(element);
      if (selection && element.ownerDocument.activeElement === element) {
        // Keep pasted text and line breaks in native undo history. Serialize
        // only plain text, with explicit breaks for the reference editor.
        const plainText = text.replace(/\r\n?/g, "\n");
        const escaped = element.ownerDocument.createElement("div");
        escaped.textContent = plainText;
        let html = escaped.innerHTML.replace(/\n/g, "<br>");
        const trailingBreak =
          plainText.endsWith("\n") &&
          selection.end === readReferenceEditor(element).length;
        if (trailingBreak) {
          // A terminal BR is a caret placeholder in Chromium. Give the real
          // newline a separate placeholder that stays out of the draft text.
          html += `<br ${REFERENCE_TRAILING_BREAK_ATTRIBUTE}>`;
        }
        beforeSuggestionEditRef.current = selection;
        const inserted = element.ownerDocument.execCommand?.(
          "insertHTML",
          false,
          html,
        );
        beforeSuggestionEditRef.current = undefined;
        if (inserted) {
          const end = selection.start + plainText.length;
          if (trailingBreak && referenceCaret(element) !== end) {
            focusReferenceAt(element, end);
          }
          return;
        }
      }
      if (insertPlainTextAtSelection(element, text)) {
        updateInlineSkillTextInput(element, selection);
      }
    },
    [updateInlineSkillTextInput],
  );

  const handleInlineSkillPaste = useCallback(
    (event: ClipboardEvent<HTMLSpanElement>) => {
      const pastedFiles = Array.from(event.clipboardData.items)
        .filter((item) => item.kind === "file")
        .flatMap((item) => {
          const file = item.getAsFile();
          return file ? [file] : [];
        });

      if (pastedFiles.length > 0) {
        event.preventDefault();
        const { accepted, message } = splitUnsupportedUploadFiles(pastedFiles);
        if (message) {
          toast.error(message);
        }
        if (accepted.length > 0) {
          attachments.add(accepted);
        }
        return;
      }

      const text = event.clipboardData.getData("text/plain");
      if (!text) {
        return;
      }

      event.preventDefault();
      insertInlineSkillText(event.currentTarget, text);
    },
    [attachments, insertInlineSkillText],
  );

  const handleInlineSkillKeyDown = useCallback(
    (event: KeyboardEvent<HTMLSpanElement>) => {
      if (isCompositionConfirmEnter(event, inlineCompositionEndedAt.current)) {
        event.preventDefault();
        return;
      }
      // The catalog can be reopened from here, so its navigation keys must win
      // over Enter-to-submit. Skip it mid-composition, where Enter belongs to
      // the IME candidate rather than the list.
      if (!isIMEComposing(event, inlineSkillComposingRef.current)) {
        if (
          !composerLocked &&
          !event.altKey &&
          !event.ctrlKey &&
          !event.metaKey &&
          !event.shiftKey &&
          (event.key === "Backspace" || event.key === "Delete") &&
          selectReferenceForDeletion(event.currentTarget, event.key)
        )
          return;
        if (showMentions) mentionPickerRef.current?.onKeyDown(event);
        if (event.defaultPrevented) return;
        handleCommandSuggestionKeyDown(event);
        handleInlineSuggestionKeyDown(event);
        if (event.defaultPrevented) {
          return;
        }
      }

      if (event.defaultPrevented) {
        return;
      }

      handlePromptHistoryKeyDown(event);
      if (event.defaultPrevented || event.key !== "Enter") return;

      if (isIMEComposing(event, inlineSkillComposingRef.current)) {
        return;
      }

      event.preventDefault();

      if (event.shiftKey) {
        insertInlineSkillText(event.currentTarget, "\n");
        return;
      }

      event.currentTarget.closest("form")?.requestSubmit();
    },
    [
      composerLocked,
      showMentions,
      handlePromptHistoryKeyDown,
      handleCommandSuggestionKeyDown,
      handleInlineSuggestionKeyDown,
      insertInlineSkillText,
    ],
  );

  const showFollowups =
    !inlineMode &&
    !disabled &&
    !isWelcomeMode &&
    !showCommandSuggestions &&
    !showMentions &&
    !followupsHidden &&
    status === "ready" &&
    (followupsLoading || followups.length > 0);

  useEffect(() => {
    onFollowupsVisibilityChange?.(showFollowups);
  }, [onFollowupsVisibilityChange, showFollowups]);

  useEffect(() => {
    return () => onFollowupsVisibilityChange?.(false);
  }, [onFollowupsVisibilityChange]);

  // The display thread survives creation of the SDK thread and draft migration.
  useLayoutEffect(() => {
    wasStreamingRef.current = false;
    stoppedByUserRef.current = false;
    previousAnswer.current = null;
    pendingTurn.current = null;
    generatedTurns.current.clear();
    setCandidate(undefined);
    setFollowups([]);
    setFollowupsLoading(false);
    return () => suggestionRequest.current?.abort();
  }, [suggestionScope]);

  useLayoutEffect(() => {
    const streaming = status === "streaming";
    const wasStreaming = wasStreamingRef.current;
    wasStreamingRef.current = streaming;
    if (streaming) {
      if (!wasStreaming) {
        suggestionRequest.current?.abort();
        pendingTurn.current = null;
        setCandidate(undefined);
        setFollowups([]);
        setFollowupsLoading(false);
      }
      return;
    }

    const stopped = wasStreaming && stoppedByUserRef.current;
    if (wasStreaming) stoppedByUserRef.current = false;
    // Never search past the current user message for an older answer.
    let answerId: string | null = null;
    for (let i = thread.messages.length - 1; i >= 0; i--) {
      const message = thread.messages[i]!;
      if (message.type === "human") break;
      if (
        message.type === "ai" &&
        !isHiddenFromUIMessage(message) &&
        textOfMessage(message)?.trim()
      ) {
        answerId = message.id ?? null;
        break;
      }
    }
    const changed = answerId !== previousAnswer.current;
    previousAnswer.current = answerId;
    const blocked =
      stopped ||
      status !== "ready" ||
      isComposerDisabled ||
      inputLocked ||
      isMockThread ||
      !canCreateRuns ||
      suggestionsEnabled === false;
    if (wasStreaming || changed || blocked || !answerId) {
      suggestionRequest.current?.abort();
      pendingTurn.current = null;
      setCandidate(undefined);
      setFollowups((items) => (items.length ? [] : items));
      setFollowupsLoading(false);
      if (!wasStreaming || blocked || !answerId) return;
      pendingTurn.current = { id: answerId, edited: false };
    }
    if (draftOccupied) dismissInlineSuggestion();
    const pending = pendingTurn.current;
    if (!pending || !suggestionsConfigLoaded || hydratedDraftKey !== draftKey)
      return;
    pendingTurn.current = null;
    const key = JSON.stringify([suggestionScope, pending.id]);
    if (
      !suggestionsEnabled ||
      generatedTurns.current.has(key) ||
      (inlineMode && pending.edited)
    )
      return;
    generatedTurns.current.add(key);

    const recent = thread.messages
      .filter((m) => m.type === "human" || m.type === "ai")
      .filter((m) => !isHiddenFromUIMessage(m))
      .map((m) => {
        const role = m.type === "human" ? "user" : "assistant";
        const content = textOfMessage(m) ?? "";
        return { role, content };
      })
      .filter((m) => m.content.trim().length > 0)
      .slice(-6);

    if (recent.length === 0) {
      return;
    }

    const controller = new AbortController();
    suggestionRequest.current = controller;
    setFollowupsHidden(false);
    setFollowupsLoading(!inlineMode);

    fetch(`${getBackendBaseURL()}/api/threads/${threadId}/suggestions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        messages: recent,
        ...(inlineMode
          ? { mode: "inline", n: 1 }
          : { n: maxFollowupSuggestions }),
        model_name: context.model_name ?? undefined,
      }),
      signal: controller.signal,
    })
      .then(async (res) => {
        if (!res.ok) {
          return { suggestions: [] as string[] };
        }
        return (await res.json()) as { suggestions?: string[] };
      })
      .then((data) => {
        if (controller.signal.aborted) return;
        const suggestions = (data.suggestions ?? [])
          .map((s) => (typeof s === "string" ? s.trim() : ""))
          .filter((s) => s.length > 0)
          .slice(0, maxFollowupSuggestions);
        if (controller.signal.aborted) return;
        if (inlineMode) {
          const first = suggestions[0];
          if (
            first &&
            !first.startsWith("/") &&
            !inlineReferences(first).length
          )
            setCandidate(first);
        } else setFollowups(suggestions);
      })
      .catch(() => {
        // Suggestions are optional; leave the ordinary placeholder in place.
      })
      .finally(() => {
        if (!controller.signal.aborted) setFollowupsLoading(false);
      });
  }, [
    canCreateRuns,
    dismissInlineSuggestion,
    draftKey,
    draftOccupied,
    hydratedDraftKey,
    inlineMode,
    inputLocked,
    suggestionScope,
    thread.messages,
    context.model_name,
    isComposerDisabled,
    isMockThread,
    maxFollowupSuggestions,
    status,
    suggestionsConfigLoaded,
    suggestionsEnabled,
    threadId,
    user?.id,
  ]);

  const handleSuggestionEdit = (event: FormEvent<HTMLDivElement>) => {
    const tracked = suggestionPlaceholderRef.current;
    let entry = suggestionEditHistoryRef.current;
    const selectionBefore = beforeSuggestionEditRef.current;
    beforeSuggestionEditRef.current = undefined;
    if (!tracked && !entry) return;

    const textarea = textareaRef.current;
    const inlineEditor = inlineSkillTextRef.current;
    const editor = event.target;
    if (
      !(editor instanceof HTMLElement) ||
      (editor !== textarea && editor !== inlineEditor)
    )
      return;
    const text =
      editor === textarea ? textarea.value : readReferenceEditor(editor);
    if (entry?.editor !== editor) {
      if (!tracked) {
        suggestionEditHistoryRef.current = null;
        return;
      }
      entry = {
        editor,
        history: new SuggestionTemplateEditHistory(tracked.draft),
      };
      suggestionEditHistoryRef.current = entry;
    }

    const inputType =
      event.nativeEvent instanceof InputEvent
        ? event.nativeEvent.inputType
        : undefined;
    const undo = inputType === "historyUndo";
    const before = entry.history.draft;
    const selectionAfter = composerSelection(editor);
    let placeholder = tracked?.placeholder;
    if (undo || inputType === "historyRedo") {
      const restored = entry.history.restore(text, undo, selectionAfter);
      if (restored) {
        placeholder = restored.placeholder;
      } else {
        // After a programmatic change the browser may still restore an older
        // edit. Move any current field through the observed text change.
        suggestionEditHistoryRef.current = null;
        if (placeholder) {
          const delta = text.length - before.length;
          const start =
            selectionAfter &&
            (delta > 0 ? selectionAfter.end - delta : selectionAfter.start);
          const selection =
            start !== undefined && start >= 0 && delta !== 0
              ? { start, end: start + Math.max(0, -delta) }
              : undefined;
          placeholder = moveSuggestionTemplatePlaceholder(
            placeholder,
            before,
            text,
            selection,
          );
        }
      }
    } else {
      placeholder = entry.history.record(text, placeholder, {
        inputType,
        selectionBefore,
        selectionAfter,
      });
    }

    suggestionPlaceholderRef.current = placeholder
      ? { draft: text, placeholder }
      : null;
    if (undo && placeholder) {
      // A restored template is a new draft even when an earlier send used
      // the same text.
      acceptedDraftRef.current = null;
      pendingDraftSubmissionRef.current = null;
    }
    if (
      (undo && placeholder) ||
      (text === before && placeholder !== tracked?.placeholder)
    ) {
      // A same-text edit can skip the normal draft save in onChange.
      scheduleDraftSave({ text, skillName: null });
    }
  };

  const onSelectPlaceholder = useCallback(
    (newText: string) => {
      // Choosing a template starts a fresh draft even when the text matches.
      abortInputPolishRequest();
      setInputPolishUndo(null);
      const range = findSuggestionTemplatePlaceholder(newText);
      setSuggestionPlaceholder(
        newText,
        range
          ? { ...range, text: newText.slice(range.start, range.end) }
          : undefined,
      );
      acceptedDraftRef.current = null;
      pendingDraftSubmissionRef.current = null;
      // Commit the template before selecting, so later caret moves win.
      flushSync(() => setTextInput(newText));
      scheduleDraftSave({ text: newText, skillName: null });
      if (range) focusSuggestionPlaceholder(newText, "immediate");
    },
    [
      abortInputPolishRequest,
      focusSuggestionPlaceholder,
      scheduleDraftSave,
      setSuggestionPlaceholder,
      setTextInput,
    ],
  );

  return (
    <div
      ref={promptRootRef}
      onDragEndCapture={() =>
        suggestionEditHistoryRef.current?.history.endDrag()
      }
      onInputCapture={(event) => {
        dismissInlineSuggestion();
        handleSuggestionEdit(event);
      }}
      onKeyDownCapture={handleVoiceKeyDown}
      onSubmitCapture={(event) => {
        // PromptInput captures the text before resolving attachments. Capture
        // its validation state in the same event so later edits stay separate.
        if (!managedWorkerMode && suggestionPlaceholderFor(textInput.value)) {
          unfinishedSuggestionSubmissions.current.add(event.nativeEvent);
        }
      }}
      {...(managedWorkerMode ? textOnlyPromptEvents : undefined)}
      className={cn(
        "relative flex min-w-0 flex-col",
        isWelcomeMode ? "gap-4" : "gap-2",
      )}
    >
      {showFollowups && (
        <div className="flex items-center justify-center pb-1">
          <div className="flex items-center gap-2">
            {followupsLoading ? (
              <div className="text-muted-foreground bg-background/80 rounded-full border px-4 py-1.5 text-xs backdrop-blur-sm">
                {t.inputBox.followupLoading}
              </div>
            ) : (
              <Suggestions className="w-fit items-center">
                {followups.map((s) => (
                  <Suggestion
                    key={s}
                    className="py-1.5"
                    suggestion={s}
                    onClick={() => handleFollowupClick(s)}
                  />
                ))}
                <Button
                  aria-label={t.common.close}
                  className="text-muted-foreground h-auto cursor-pointer rounded-full px-2.5 py-1.5 text-xs font-normal"
                  variant="outline"
                  size="sm"
                  type="button"
                  onClick={() => setFollowupsHidden(true)}
                >
                  <XIcon className="size-4" />
                </Button>
              </Suggestions>
            )}
          </div>
        </div>
      )}
      {showMentions && (
        <div
          className={cn(
            "absolute right-0 left-0 z-50 overflow-y-auto px-1",
            mentionPlacement.above ? "bottom-full mb-2" : "top-full mt-2",
          )}
          style={{ maxHeight: mentionPlacement.maxHeight }}
        >
          <MentionPicker
            workers={workers}
            selectedWorkers={
              allowWorkerReferences ? selectedWorkers : undefined
            }
            selectedExtensions={inlineReferences(textInput.value)
              .filter((ref) => ref.kind === "extension")
              .map((ref) => ref.id)}
            ref={mentionPickerRef}
            listId={mentionListId}
            query={mentionQuery?.query ?? ""}
            searchInput={mentionButtonOpen}
            skills={mentionSkills}
            selectedSkills={inlineRefs
              .filter((ref) => ref.kind === "skill")
              .map((ref) => ref.id)}
            references={reconciledConversations.references}
            capability={conversationCapability}
            skillsLoading={skillsLoading || skillsFetching}
            skillsError={skillsError}
            onRetrySkills={refetchSkills}
            onActiveOptionChange={setActiveMentionOption}
            threadId={threadId}
            projectId={projectId}
            busy={mentionBusy}
            error={mentionError}
            onSelect={(selection) => void selectMention(selection)}
            onClose={() => {
              closeMentions();
              focusComposerAt(mentionQuery?.end ?? textInput.value.length);
            }}
          />
        </div>
      )}
      {showCommandSuggestions && !showMentions && (
        <div className="absolute right-0 bottom-full left-0 z-40 mb-2 px-1">
          <div
            aria-label="Command suggestions"
            className="bg-popover/95 text-popover-foreground border-border max-h-72 overflow-y-auto rounded-xl border p-1 shadow-lg backdrop-blur-sm"
            role="listbox"
          >
            {commandSuggestions.map((suggestion, index) => {
              const selected = index === commandSuggestionIndex;
              return (
                <button
                  aria-selected={selected}
                  className={cn(
                    "flex min-h-12 w-full min-w-0 cursor-pointer items-center gap-3 rounded-lg px-3 py-2 text-left transition-colors",
                    selected
                      ? "bg-accent text-accent-foreground"
                      : "text-popover-foreground hover:bg-accent/70 hover:text-accent-foreground",
                  )}
                  key={suggestion.name}
                  onClick={() => applyCommandSuggestion(suggestion)}
                  onMouseDown={(event) => event.preventDefault()}
                  onMouseEnter={() => setCommandSuggestionIndex(index)}
                  role="option"
                  type="button"
                >
                  <TargetIcon className="text-muted-foreground size-4 shrink-0" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">
                      /{suggestion.name}
                    </span>
                    {suggestion.description && (
                      <span className="text-muted-foreground block truncate text-xs">
                        {suggestion.description}
                      </span>
                    )}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      )}
      <PromptInput
        className={cn(
          "bg-background/85 relative z-10 rounded-2xl backdrop-blur-sm transition-all duration-300 ease-out *:data-[slot='input-group']:rounded-2xl",
          polishingInput &&
            "shadow-primary/10 ring-primary/25 shadow-lg ring-1",
          className,
        )}
        disabled={composerLocked}
        multiple
        {...props}
        globalDrop={!managedWorkerMode && (props.globalDrop ?? true)}
        maxFiles={managedWorkerMode ? 0 : props.maxFiles}
        onSubmit={handleSubmit}
      >
        {polishingInput && (
          <div
            aria-hidden="true"
            className="border-primary/30 bg-primary/5 pointer-events-auto absolute inset-0 z-20 animate-pulse cursor-wait rounded-2xl border opacity-80"
          />
        )}
        {extraHeader && (
          <div className="absolute top-0 right-0 left-0 z-10">
            <div className="absolute right-0 bottom-0 left-0 flex items-center justify-center">
              {extraHeader}
            </div>
          </div>
        )}
        <PromptInputHeader className="flex-wrap px-3 pt-3 pb-0 empty:hidden">
          {!!conversationCapability.error &&
            inlineRefs.some((ref) => ref.kind === "conversation") && (
              <div role="alert" className="w-full text-xs">
                {t.inputBox.mentionFailed}{" "}
                <button
                  type="button"
                  className="underline"
                  data-testid="retry-conversation-capability"
                  onClick={() => void conversationCapability.refetch()}
                >
                  {t.inputBox.mentionRetry}
                </button>
              </div>
            )}
          <PromptInputAttachments className="contents p-0">
            {(attachment) => (
              <div className="max-w-60">
                <InputAttachment
                  data={attachment}
                  uploadSession={attachmentUploads}
                />
              </div>
            )}
          </PromptInputAttachments>
          {projectAttachments
            .filter((attachment) => !attachment.source_document_id)
            .map((attachment) => (
              <div
                key={attachment.virtual_path}
                className="bg-muted text-muted-foreground flex h-7 items-center gap-1.5 rounded-full border py-0 pr-1 pl-2.5 text-xs font-medium"
                data-testid="project-attachment-chip"
              >
                <PaperclipIcon className="size-3" />
                <span className="max-w-40 truncate">{attachment.filename}</span>
                <button
                  aria-label={t.inputBox.removeProjectAttachment}
                  className="hover:bg-primary/20 focus-visible:ring-primary/40 -mr-0.5 ml-0.5 flex size-5 shrink-0 cursor-pointer items-center justify-center rounded-full transition-colors focus-visible:ring-2 focus-visible:outline-none"
                  type="button"
                  onClick={() =>
                    setProjectAttachments((previous) =>
                      previous.filter(
                        (candidate) =>
                          candidate.virtual_path !== attachment.virtual_path,
                      ),
                    )
                  }
                >
                  <XIcon className="size-3" />
                </button>
              </div>
            ))}
          {polishingInput && (
            <div
              aria-live="polite"
              className="text-primary bg-primary/10 border-primary/20 relative z-30 flex h-7 items-center gap-1.5 rounded-full border py-0 pr-1 pl-2.5 text-xs font-medium"
              role="status"
            >
              <Loader2Icon className="size-3 animate-spin" />
              {t.inputBox.inputPolishing}
              <button
                aria-label={t.inputBox.inputPolishCancel}
                className="hover:bg-primary/20 focus-visible:ring-primary/40 -mr-0.5 ml-0.5 flex size-5 shrink-0 cursor-pointer items-center justify-center rounded-full transition-colors focus-visible:ring-2 focus-visible:outline-none"
                data-testid="cancel-polish-input-button"
                onClick={abortInputPolishRequest}
                type="button"
              >
                <XIcon className="size-3" />
              </button>
            </div>
          )}
          {sidecar && sidecar.conversationQuotes.length > 0 && (
            <ReferenceAttachmentSummary
              references={sidecar.conversationQuotes}
              testId="conversation-quote-attachment"
              onClear={() => sidecar.clearConversationQuotes()}
            />
          )}
        </PromptInputHeader>
        <div className="flex min-h-16 w-full min-w-0 items-start gap-2 px-3 py-3">
          {hasInlineReferences || inlineEditorActive ? (
            <div
              className="max-h-48 min-h-6 w-full min-w-0 cursor-text overflow-y-auto text-base leading-7 break-words whitespace-pre-wrap md:text-sm"
              onClick={(event) => {
                if (event.target === event.currentTarget) {
                  focusContentEditableEnd(inlineSkillTextRef.current);
                }
              }}
            >
              <span
                aria-label={t.inputBox.placeholder}
                aria-multiline="true"
                contentEditable={!composerLocked}
                data-empty={textInput.value.length === 0}
                data-placeholder={inlineSuggestion ?? t.inputBox.placeholder}
                data-slot="input-group-control"
                onBlur={() => setTextareaFocused(false)}
                onCompositionEnd={() => {
                  inlineSkillComposingRef.current = false;
                  inlineCompositionEndedAt.current = Date.now();
                }}
                onCompositionStart={() => {
                  inlineSkillComposingRef.current = true;
                }}
                onFocus={() => {
                  setTextareaFocused(true);
                  rememberComposerCaret();
                }}
                onSelect={rememberComposerCaret}
                aria-controls={showMentions ? mentionListId : undefined}
                aria-activedescendant={
                  showMentions ? activeMentionOption : undefined
                }
                onClick={(event) =>
                  updateMentionQuery(
                    readReferenceEditor(event.currentTarget),
                    referenceCaret(event.currentTarget),
                  )
                }
                onKeyUp={(event) => {
                  if (
                    ["ArrowLeft", "ArrowRight", "Home", "End"].includes(
                      event.key,
                    )
                  )
                    updateMentionQuery(
                      readReferenceEditor(event.currentTarget),
                      referenceCaret(event.currentTarget),
                    );
                }}
                onInput={handleInlineSkillInput}
                onKeyDown={handleInlineSkillKeyDown}
                onPaste={handleInlineSkillPaste}
                aria-placeholder={inlineSuggestion ?? t.inputBox.placeholder}
                ref={inlineSkillTextRef}
                role="textbox"
                suppressContentEditableWarning
                className={cn(
                  "block min-h-6 outline-none",
                  "before:text-muted-foreground before:pointer-events-none",
                  "data-[empty=true]:before:content-[attr(data-placeholder)]",
                  composerLocked && "cursor-not-allowed opacity-50",
                )}
                tabIndex={composerLocked ? -1 : 0}
              />
            </div>
          ) : (
            <PromptInputTextarea
              className="min-h-6! w-full min-w-0 p-0! leading-6!"
              disabled={composerLocked}
              aria-label={
                managedWorkerMode ? t.coordinationTasks.followUp : t.inputBox.placeholder
              }
              placeholder={inlineSuggestion ?? t.inputBox.placeholder}
              maxLength={managedWorkerMode ? 16384 : undefined}
              autoFocus={autoFocus}
              defaultValue={initialValue}
              onCompositionStartCapture={() => {
                textareaComposing.current = true;
              }}
              onCompositionEndCapture={() => {
                textareaComposing.current = false;
              }}
              onBlur={() => {
                textareaComposing.current = false;
                setTextareaFocused(false);
              }}
              aria-controls={showMentions ? mentionListId : undefined}
              aria-activedescendant={
                showMentions ? activeMentionOption : undefined
              }
              onSelect={(event) => {
                const input = event.currentTarget;
                if (!mentionButtonOpen && !mentionInFlight.current)
                  updateMentionQuery(
                    input.value,
                    input.selectionStart === input.selectionEnd
                      ? input.selectionStart
                      : null,
                  );
              }}
              onChange={handlePromptTextareaChange}
              onFocus={() => {
                setTextareaFocused(true);
                rememberComposerCaret();
              }}
              onClick={rememberComposerCaret}
              onKeyUp={rememberComposerCaret}
              onKeyDown={handlePromptTextareaKeyDown}
              ref={textareaRef}
            />
          )}
          {inlineSuggestion && (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="min-h-10 shrink-0 md:min-h-8"
              onClick={acceptInlineSuggestion}
            >
              {t.inputBox.acceptSuggestion}
              <kbd
                aria-hidden="true"
                className="text-muted-foreground hidden md:inline"
              >
                Tab
              </kbd>
            </Button>
          )}
        </div>
        <VoiceInputStatus phase={voicePhase} onCancel={cancelVoiceInput} />
        <PromptInputFooter className="flex flex-col gap-2 sm:flex-row sm:flex-nowrap">
          {!managedWorkerMode && (
            <PromptInputTools className="w-full min-w-0 flex-wrap sm:w-auto sm:flex-1">
              <Tooltip content={t.inputBox.mentionPicker}>
                <PromptInputButton
                  aria-label={t.inputBox.mentionPicker}
                  data-testid="mention-button"
                  disabled={composerLocked}
                  onClick={openMentions}
                >
                  <AtSignIcon className="size-4" />
                </PromptInputButton>
              </Tooltip>
              <AddAttachmentsButton
                className="px-2!"
                disabled={composerLocked}
                uploadLimits={uploadLimits}
              />
              <Tooltip
                content={
                  polishingInput
                    ? t.inputBox.inputPolishing
                    : inputPolishUndoAvailable
                      ? t.inputBox.inputPolishUndo
                      : t.inputBox.inputPolish
                }
              >
                <PromptInputButton
                  aria-label={
                    inputPolishUndoAvailable
                      ? t.inputBox.inputPolishUndo
                      : t.inputBox.inputPolish
                  }
                  className="px-2!"
                  data-testid="polish-input-button"
                  disabled={inputPolishDisabled}
                  onClick={
                    inputPolishUndoAvailable
                      ? handleUndoInputPolish
                      : handlePolishInput
                  }
                >
                  {polishingInput ? (
                    <Loader2Icon className="size-3 animate-spin" />
                  ) : inputPolishUndoAvailable ? (
                    <Undo2Icon className="size-3" />
                  ) : (
                    <SparklesIcon className="size-3" />
                  )}
                </PromptInputButton>
              </Tooltip>
              <ToolApprovalMode
                value={context.tool_approval_mode}
                onChange={(mode) =>
                  onContextChange?.({ tool_approval_mode: mode })
                }
                threadId={isWelcomeMode ? undefined : threadId}
                disabled={composerLocked}
              />
              <PromptInputActionMenu>
                <ModeHoverGuide
                  mode={
                    context.mode === "flash" ||
                    context.mode === "thinking" ||
                    context.mode === "pro" ||
                    context.mode === "ultra"
                      ? context.mode
                      : "flash"
                  }
                >
                  <PromptInputActionMenuTrigger
                    className="max-w-28 gap-1! px-2! sm:max-w-none"
                    disabled={composerLocked}
                  >
                    <div>
                      {context.mode === "flash" && (
                        <ZapIcon className="size-3" />
                      )}
                      {context.mode === "thinking" && (
                        <LightbulbIcon className="size-3" />
                      )}
                      {context.mode === "pro" && (
                        <GraduationCapIcon className="size-3" />
                      )}
                      {context.mode === "ultra" && (
                        <RocketIcon className="size-3 text-[#dabb5e]" />
                      )}
                    </div>
                    <div
                      className={cn(
                        "truncate text-xs font-normal",
                        context.mode === "ultra" ? "golden-text" : "",
                      )}
                    >
                      {(context.mode === "flash" && t.inputBox.flashMode) ||
                        (context.mode === "thinking" &&
                          t.inputBox.reasoningMode) ||
                        (context.mode === "pro" && t.inputBox.proMode) ||
                        (context.mode === "ultra" && t.inputBox.ultraMode)}
                    </div>
                  </PromptInputActionMenuTrigger>
                </ModeHoverGuide>
                <PromptInputActionMenuContent className="w-80">
                  <DropdownMenuGroup>
                    <DropdownMenuLabel className="text-muted-foreground text-xs">
                      {t.inputBox.mode}
                    </DropdownMenuLabel>
                    <PromptInputActionMenu>
                      {!thinkingRequired && (
                        <PromptInputActionMenuItem
                          className={cn(
                            context.mode === "flash"
                              ? "text-accent-foreground"
                              : "text-muted-foreground/65",
                          )}
                          onSelect={() => handleModeSelect("flash")}
                        >
                          <div className="flex flex-col gap-2">
                            <div className="flex items-center gap-1 font-bold">
                              <ZapIcon
                                className={cn(
                                  "mr-2 size-4",
                                  context.mode === "flash" &&
                                    "text-accent-foreground",
                                )}
                              />
                              {t.inputBox.flashMode}
                            </div>
                            <div className="pl-7 text-xs">
                              {t.inputBox.flashModeDescription}
                            </div>
                          </div>
                          {context.mode === "flash" ? (
                            <CheckIcon className="ml-auto size-4" />
                          ) : (
                            <div className="ml-auto size-4" />
                          )}
                        </PromptInputActionMenuItem>
                      )}
                      {supportThinking && (
                        <PromptInputActionMenuItem
                          className={cn(
                            context.mode === "thinking"
                              ? "text-accent-foreground"
                              : "text-muted-foreground/65",
                          )}
                          onSelect={() => handleModeSelect("thinking")}
                        >
                          <div className="flex flex-col gap-2">
                            <div className="flex items-center gap-1 font-bold">
                              <LightbulbIcon
                                className={cn(
                                  "mr-2 size-4",
                                  context.mode === "thinking" &&
                                    "text-accent-foreground",
                                )}
                              />
                              {t.inputBox.reasoningMode}
                            </div>
                            <div className="pl-7 text-xs">
                              {t.inputBox.reasoningModeDescription}
                            </div>
                          </div>
                          {context.mode === "thinking" ? (
                            <CheckIcon className="ml-auto size-4" />
                          ) : (
                            <div className="ml-auto size-4" />
                          )}
                        </PromptInputActionMenuItem>
                      )}
                      <PromptInputActionMenuItem
                        className={cn(
                          context.mode === "pro"
                            ? "text-accent-foreground"
                            : "text-muted-foreground/65",
                        )}
                        onSelect={() => handleModeSelect("pro")}
                      >
                        <div className="flex flex-col gap-2">
                          <div className="flex items-center gap-1 font-bold">
                            <GraduationCapIcon
                              className={cn(
                                "mr-2 size-4",
                                context.mode === "pro" &&
                                  "text-accent-foreground",
                              )}
                            />
                            {t.inputBox.proMode}
                          </div>
                          <div className="pl-7 text-xs">
                            {t.inputBox.proModeDescription}
                          </div>
                        </div>
                        {context.mode === "pro" ? (
                          <CheckIcon className="ml-auto size-4" />
                        ) : (
                          <div className="ml-auto size-4" />
                        )}
                      </PromptInputActionMenuItem>
                      <PromptInputActionMenuItem
                        className={cn(
                          context.mode === "ultra"
                            ? "text-accent-foreground"
                            : "text-muted-foreground/65",
                        )}
                        onSelect={() => handleModeSelect("ultra")}
                      >
                        <div className="flex flex-col gap-2">
                          <div className="flex items-center gap-1 font-bold">
                            <RocketIcon
                              className={cn(
                                "mr-2 size-4",
                                context.mode === "ultra" && "text-[#dabb5e]",
                              )}
                            />
                            <div
                              className={cn(
                                context.mode === "ultra" && "golden-text",
                              )}
                            >
                              {t.inputBox.ultraMode}
                            </div>
                          </div>
                          <div className="pl-7 text-xs">
                            {t.inputBox.ultraModeDescription}
                          </div>
                        </div>
                        {context.mode === "ultra" ? (
                          <CheckIcon className="ml-auto size-4" />
                        ) : (
                          <div className="ml-auto size-4" />
                        )}
                      </PromptInputActionMenuItem>
                    </PromptInputActionMenu>
                  </DropdownMenuGroup>
                </PromptInputActionMenuContent>
              </PromptInputActionMenu>
              {knowledgeScopeControl}
              {supportReasoningEffort && thinkingForRun && (
                <PromptInputActionMenu>
                  <PromptInputActionMenuTrigger
                    className="hidden gap-1! px-2! sm:inline-flex"
                    disabled={composerLocked}
                  >
                    <div className="text-xs font-normal">
                      {t.inputBox.reasoningEffort}:{" "}
                      {reasoningEffortLabel(effectiveReasoningEffort)}
                    </div>
                  </PromptInputActionMenuTrigger>
                  <PromptInputActionMenuContent className="w-70">
                    <DropdownMenuGroup>
                      <DropdownMenuLabel className="text-muted-foreground text-xs">
                        {t.inputBox.reasoningEffort}
                      </DropdownMenuLabel>
                      <PromptInputActionMenu>
                        {reasoningEffortOptions.map((effort) => (
                          <PromptInputActionMenuItem
                            key={effort}
                            className={cn(
                              effectiveReasoningEffort === effort
                                ? "text-accent-foreground"
                                : "text-muted-foreground/65",
                            )}
                            onSelect={() => handleReasoningEffortSelect(effort)}
                          >
                            <div className="flex flex-col gap-2">
                              <div className="flex items-center gap-1 font-bold">
                                {reasoningEffortLabel(effort)}
                              </div>
                              {reasoningEffortDescription(effort) && (
                                <div className="pl-2 text-xs">
                                  {reasoningEffortDescription(effort)}
                                </div>
                              )}
                            </div>
                            {effectiveReasoningEffort === effort ? (
                              <CheckIcon className="ml-auto size-4" />
                            ) : (
                              <div className="ml-auto size-4" />
                            )}
                          </PromptInputActionMenuItem>
                        ))}
                      </PromptInputActionMenu>
                    </DropdownMenuGroup>
                  </PromptInputActionMenuContent>
                </PromptInputActionMenu>
              )}
            </PromptInputTools>
          )}
          <PromptInputTools
            className={cn(
              "w-full min-w-0 justify-end sm:w-auto",
              managedWorkerMode && "ml-auto",
            )}
          >
            {!managedWorkerMode && goalObjectiveCounter && (
              <span
                aria-label={t.inputBox.goalLengthCounter
                  .replace("{length}", () =>
                    String(goalObjectiveCounter.length),
                  )
                  .replace("{max}", () => String(goalObjectiveCounter.max))}
                className={cn(
                  "shrink-0 text-xs tabular-nums",
                  goalObjectiveCounter.overLimit
                    ? "text-destructive font-medium"
                    : "text-muted-foreground",
                )}
                data-testid="goal-length-counter"
              >
                {goalObjectiveCounter.length}/{goalObjectiveCounter.max}
              </span>
            )}
            {contextUsageEnabled && (
              <ContextUsageRing
                breakdown={contextUsageBreakdown}
                contextWindow={selectedModel?.context_window}
                modelName={selectedModel?.name}
                onOpen={onContextUsageOpen}
              />
            )}
            {!managedWorkerMode && (
              <ModelPicker
                open={modelDialogOpen}
                onOpenChange={setModelDialogOpen}
              >
                <ModelPickerTrigger asChild>
                  <PromptInputButton
                    className={cn(
                      "max-w-40 min-w-0 sm:max-w-56",
                      status === "streaming" &&
                        canSendBusyInput &&
                        "max-sm:max-w-28",
                    )}
                    disabled={composerLocked}
                  >
                    <div className="flex min-w-0 flex-col text-left">
                      <span className="flex-1 truncate text-left text-xs font-normal">
                        {agentModelUnavailable
                          ? t.modelPicker.title
                          : selectedModel?.display_name}
                      </span>
                    </div>
                  </PromptInputButton>
                </ModelPickerTrigger>
                <ModelPickerContent
                  open={modelDialogOpen}
                  models={models}
                  selectedModelName={selectedModel?.name}
                  onModelSelect={handleModelSelect}
                />
              </ModelPicker>
            )}
            {status === "streaming" && canSendBusyInput && (
              <>
                {!managedWorkerMode && (
                  <PromptInputActionMenu>
                    <PromptInputActionMenuTrigger
                      aria-label={t.inputBox.runInputMode}
                      disabled={composerLocked}
                    >
                      {runInputMode === "queue"
                        ? t.inputBox.queueMode
                        : t.inputBox.steerMode}
                      <ChevronDownIcon className="ml-1 size-3" aria-hidden />
                    </PromptInputActionMenuTrigger>
                    <PromptInputActionMenuContent>
                      <PromptInputActionMenuItem
                        onSelect={() => setRunInputMode("queue")}
                      >
                        <div>
                          <div>{t.inputBox.queueMode}</div>
                          <div className="text-muted-foreground text-xs">
                            {t.inputBox.queueModeHelp}
                          </div>
                        </div>
                        {runInputMode === "queue" && (
                          <CheckIcon className="ml-auto size-4" />
                        )}
                      </PromptInputActionMenuItem>
                      <PromptInputActionMenuItem
                        onSelect={() => setRunInputMode("steer")}
                      >
                        <div>
                          <div>{t.inputBox.steerMode}</div>
                          <div className="text-muted-foreground text-xs">
                            {t.inputBox.steerModeHelp}
                          </div>
                        </div>
                        {runInputMode === "steer" && (
                          <CheckIcon className="ml-auto size-4" />
                        )}
                      </PromptInputActionMenuItem>
                    </PromptInputActionMenuContent>
                  </PromptInputActionMenu>
                )}
                <PromptInputSubmit
                  aria-label={
                    managedWorkerMode
                      ? t.inputBox.queueMode
                      : t.inputBox.runInputSend
                  }
                  title={
                    runInputMode === "queue"
                      ? t.inputBox.queueModeHelp
                      : t.inputBox.steerModeHelp
                  }
                  className="rounded-full"
                  size={managedWorkerMode ? "sm" : "icon-sm"}
                  variant="outline"
                  status={runInputSending ? "submitted" : "ready"}
                  disabled={
                    composerLocked ||
                    voiceListening ||
                    (!textInput.value.trim() &&
                      (managedWorkerMode ||
                        runInputMode !== "queue" ||
                        !attachmentParts.length))
                  }
                >
                  {managedWorkerMode && !runInputSending
                    ? t.inputBox.queueMode
                    : undefined}
                </PromptInputSubmit>
              </>
            )}
            {voiceCapability && (
              <VoiceInputButton
                disabled={composerLocked && !voiceListening}
                phase={voicePhase}
                supported={voiceInputSupported}
                onToggle={toggleVoiceInput}
              />
            )}
            <PromptInputSubmit
              className="rounded-full"
              disabled={
                (status === "streaming"
                  ? isComposerDisabled ||
                    polishingInput ||
                    mentionBusy ||
                    runInputSending
                  : composerLocked || voiceListening) ||
                stopDenied ||
                sendDenied ||
                (status !== "streaming" &&
                  (modelBlocksSubmit || conversationReferencesUnavailable))
              }
              variant="outline"
              status={status}
              aria-label={submitTitle ?? t.inputBox.send}
              title={submitTitle}
              onClick={(e) => {
                if (status === "streaming") {
                  e.preventDefault();
                  handleStopStreaming();
                }
              }}
            />
          </PromptInputTools>
        </PromptInputFooter>
      </PromptInput>
      {!isWelcomeMode && (
        <div className="bg-background absolute right-0 -bottom-[17px] left-0 z-0 h-4"></div>
      )}

      {isWelcomeMode &&
        searchParams.get("mode") !== "skill" &&
        !showCommandSuggestions &&
        !showMentions && (
          <div className="flex items-center justify-center pt-2">
            <SuggestionList onSelectPlaceholder={onSelectPlaceholder} />
          </div>
        )}

      <p
        className={cn(
          "text-muted-foreground/67 z-10 px-4 text-center text-xs leading-4",
          !isWelcomeMode && "absolute top-full right-0 left-0",
        )}
      >
        {t.inputBox.disclaimer}
      </p>

      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t.inputBox.followupConfirmTitle}</DialogTitle>
            <DialogDescription>
              {t.inputBox.followupConfirmDescription}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmOpen(false)}>
              {t.common.cancel}
            </Button>
            <Button
              variant="secondary"
              onClick={() => confirmFollowupSend("append")}
            >
              {t.inputBox.followupConfirmAppend}
            </Button>
            <Button onClick={() => confirmFollowupSend("replace")}>
              {t.inputBox.followupConfirmReplace}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function SuggestionList({
  onSelectPlaceholder,
}: {
  onSelectPlaceholder: (newText: string) => void;
}) {
  const { t } = useI18n();
  const menuPromptRef = useRef<string | undefined>(undefined);
  const handleSuggestionClick = useCallback(
    (prompt: string | undefined) => {
      if (prompt) onSelectPlaceholder(prompt);
    },
    [onSelectPlaceholder],
  );
  return (
    <Suggestions className="min-h-16 w-full max-w-full justify-center px-4 sm:w-fit sm:px-0">
      <ConfettiButton
        className="text-muted-foreground cursor-pointer rounded-full px-4 text-xs font-normal"
        variant="outline"
        size="sm"
        onClick={() => handleSuggestionClick(t.inputBox.surpriseMePrompt)}
      >
        <SparklesIcon className="size-4" /> {t.inputBox.surpriseMe}
      </ConfettiButton>
      {t.inputBox.suggestions.map((suggestion) => (
        <Suggestion
          key={suggestion.suggestion}
          icon={suggestion.icon}
          suggestion={suggestion.suggestion}
          onClick={() => handleSuggestionClick(suggestion.prompt)}
        />
      ))}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Suggestion icon={PlusIcon} suggestion={t.common.create} />
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="start"
          onCloseAutoFocus={(event) => {
            const prompt = menuPromptRef.current;
            menuPromptRef.current = undefined;
            if (!prompt) return;
            event.preventDefault();
            handleSuggestionClick(prompt);
          }}
        >
          <DropdownMenuGroup>
            {t.inputBox.suggestionsCreate.map((suggestion, index) =>
              "type" in suggestion && suggestion.type === "separator" ? (
                <DropdownMenuSeparator key={index} />
              ) : (
                !("type" in suggestion) && (
                  <DropdownMenuItem
                    key={suggestion.suggestion}
                    onSelect={() => {
                      if (
                        findSuggestionTemplatePlaceholder(suggestion.prompt)
                      ) {
                        menuPromptRef.current = suggestion.prompt;
                      } else {
                        handleSuggestionClick(suggestion.prompt);
                      }
                    }}
                  >
                    {suggestion.icon && <suggestion.icon className="size-4" />}
                    {suggestion.suggestion}
                  </DropdownMenuItem>
                )
              ),
            )}
          </DropdownMenuGroup>
        </DropdownMenuContent>
      </DropdownMenu>
    </Suggestions>
  );
}

function AddAttachmentsButton({
  className,
  disabled,
  uploadLimits,
}: {
  className?: string;
  disabled?: boolean;
  uploadLimits?: UploadLimits;
}) {
  const { t } = useI18n();
  const attachments = usePromptInputAttachments();
  const tooltipContent = uploadLimits
    ? t.uploads.limitsHint(
        uploadLimits.max_files,
        formatUploadSize(uploadLimits.max_file_size),
        formatUploadSize(uploadLimits.max_total_size),
      )
    : t.inputBox.addAttachments;
  return (
    <Tooltip content={<span className="block max-w-80">{tooltipContent}</span>}>
      <PromptInputButton
        aria-label={t.inputBox.addAttachments}
        className={cn("px-2!", className)}
        data-testid="add-attachments-button"
        disabled={disabled}
        onClick={() => attachments.openFileDialog()}
      >
        <PaperclipIcon className="size-3" />
      </PromptInputButton>
    </Tooltip>
  );
}

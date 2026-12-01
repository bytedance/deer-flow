import { useQueryClient } from "@tanstack/react-query";
import {
  Code2Icon,
  CopyIcon,
  EyeIcon,
  LoaderIcon,
  PackageIcon,
  PencilIcon,
  PencilOffIcon,
  RotateCcwIcon,
  SaveIcon,
  SquareArrowOutUpRightIcon,
  XIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import {
  Artifact,
  ArtifactAction,
  ArtifactActions,
  ArtifactContent,
  ArtifactHeader,
  ArtifactTitle,
} from "@/components/ai-elements/artifact";
import { Button } from "@/components/ui/button";
import { Select, SelectItem } from "@/components/ui/select";
import {
  SelectContent,
  SelectGroup,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { CodeEditor } from "@/components/workspace/code-editor";
import {
  ArtifactRequestError,
  updateArtifactContent,
} from "@/core/artifacts/api";
import {
  canEditOpenedArtifact,
  createArtifactDraft,
  reconcileArtifactDraft,
} from "@/core/artifacts/editing";
import { useArtifactContent } from "@/core/artifacts/hooks";
import {
  getArtifactViewState,
  getTabularDelimiter,
  parseWriteFileArtifact,
} from "@/core/artifacts/preview";
import { urlOfArtifact } from "@/core/artifacts/utils";
import {
  resolveArtifactOpenURL,
  resolveStoredArtifactLanguage,
} from "@/core/artifacts/viewer";
import { useAuth } from "@/core/auth/AuthProvider";
import { writeTextToClipboard } from "@/core/clipboard";
import { useArtifactPreviewRenderer } from "@/core/extensions/artifact-previews";
import { useI18n } from "@/core/i18n/hooks";
import { findToolCallResult } from "@/core/messages/utils";
import { installSkill, SkillRequestError } from "@/core/skills/api";
import {
  canBrowserPreviewFile,
  checkCodeFile,
  getFileExtension,
  getFileName,
} from "@/core/utils/files";
import { env } from "@/env";
import { cn } from "@/lib/utils";

import { FileTypeIcon } from "../file-type-icon";
import { useThread } from "../messages/context";
import { Tooltip } from "../tooltip";

import { ArtifactDownloadButton } from "./artifact-download-button";
import {
  ArtifactFilePreview,
  ArtifactPreviewError,
  formatArtifactBytes,
} from "./artifact-file-preview";
import { useArtifacts } from "./context";
import { PluginArtifactPreview } from "./plugin-artifact-preview";
import { useArtifactSelection } from "./use-artifact-selection";

const WRITE_FILE_PREVIEW_REFRESH_INTERVAL_MS = 3000;

export function ArtifactFileDetail({
  className,
  filepath: filepathFromProps,
  threadId,
}: {
  className?: string;
  filepath: string;
  threadId: string;
}) {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { user } = useAuth();
  const isAdmin = user?.system_role === "admin";
  const {
    artifacts,
    setOpen,
    select,
    drafts,
    setDrafts,
    editingPath,
    setEditingPath,
  } = useArtifacts();
  const { thread, isMock } = useThread();
  const isWriteFile = useMemo(() => {
    return filepathFromProps.startsWith("write-file:");
  }, [filepathFromProps]);
  // `write-file:` URLs come from messages and from the panel's persisted
  // selection, so parse them through the guarded helper instead of `new URL`
  // + `decodeURIComponent` directly: a malformed value must degrade to the
  // raw string, not throw during render.
  const parsedWriteFile = useMemo(
    () => (isWriteFile ? parseWriteFileArtifact(filepathFromProps) : undefined),
    [filepathFromProps, isWriteFile],
  );
  const filepath = parsedWriteFile?.path ?? filepathFromProps;
  const filename = getFileName(filepath);
  const { match: pluginPreview } = useArtifactPreviewRenderer(filepath);
  // Keep these local because ChatBox replaces context artifacts with thread state.
  const [openedPresentedFilepaths, setOpenedPresentedFilepaths] = useState<
    string[]
  >(() => {
    if (isWriteFile || artifacts.includes(filepath)) {
      return [];
    }
    return [filepath];
  });
  useEffect(() => {
    if (isWriteFile || artifacts.includes(filepath)) {
      return;
    }
    setOpenedPresentedFilepaths((current) => {
      if (current.includes(filepath)) {
        return current;
      }
      return [...current, filepath];
    });
  }, [artifacts, filepath, isWriteFile]);
  const artifactOptions = useMemo(() => {
    if (isWriteFile) {
      return artifacts;
    }
    const currentIsPresented = !artifacts.includes(filepath);
    const presentedFilepaths =
      currentIsPresented && !openedPresentedFilepaths.includes(filepath)
        ? [...openedPresentedFilepaths, filepath]
        : openedPresentedFilepaths;
    const presentedSet = new Set(presentedFilepaths);
    return [
      ...presentedFilepaths,
      ...artifacts.filter((artifact) => !presentedSet.has(artifact)),
    ];
  }, [artifacts, filepath, isWriteFile, openedPresentedFilepaths]);
  const isSkillFile = useMemo(() => {
    return filepath.endsWith(".skill");
  }, [filepath]);
  const { isCodeFile, language } = useMemo(() => {
    if (isWriteFile) {
      const codeResult = checkCodeFile(filepath);
      // Non-code browser-previewable files (PDF, images, audio, video)
      // should render in the inline iframe (unsandboxed for PDF), not the
      // code editor.
      if (!codeResult.isCodeFile && canBrowserPreviewFile(filepath)) {
        return codeResult;
      }
      let language = codeResult.language;
      language ??= "text";
      return { isCodeFile: true, language };
    }
    // Shared with the standalone viewer route so both agree on which stored
    // artifacts are markdown (notably .skill archives, which hold a SKILL.md).
    const language = resolveStoredArtifactLanguage(filepath);
    return language === null
      ? { isCodeFile: false as const, language }
      : { isCodeFile: true as const, language };
  }, [filepath, isWriteFile]);
  const canPreviewInBrowser = useMemo(() => {
    return canBrowserPreviewFile(filepath);
  }, [filepath]);
  const isTabular = getTabularDelimiter(language) !== null;
  const isSupportPreview =
    language === "html" || language === "markdown" || isTabular;
  const toolResult = (() => {
    const toolCallId = parsedWriteFile?.toolCallId;
    if (!toolCallId) {
      return undefined;
    }
    return findToolCallResult(
      toolCallId,
      thread.messages,
      parsedWriteFile?.messageId,
    );
  })();
  const artifactViewState = getArtifactViewState({
    filepath: filepathFromProps,
    isSupportPreview:
      isSupportPreview &&
      (!isTabular || !isWriteFile || toolResult?.trim() === "OK"),
    toolResult,
  });
  const {
    content,
    url,
    sha256,
    truncated,
    previewBytes,
    totalBytes,
    fullContentRequested,
    loadFullContent,
    isLoading,
    error,
  } = useArtifactContent({
    threadId,
    filepath: filepathFromProps,
    enabled: isCodeFile && !isWriteFile,
  });

  const displayContent = content ?? "";
  const isWritingFile = isWriteFile && toolResult === undefined;
  const visibleContent = useThrottledValue(
    displayContent,
    isWritingFile ? WRITE_FILE_PREVIEW_REFRESH_INTERVAL_MS : 0,
    filepathFromProps,
  );

  const [isSaving, setIsSaving] = useState(false);
  const activeDraft = drafts[filepath] ?? createArtifactDraft(filepath);
  const isDirty = activeDraft.draftContent !== activeDraft.baselineContent;
  const hasUnsavedDrafts = Object.values(drafts).some(
    (draft) => draft.draftContent !== draft.baselineContent,
  );
  const isEditing = editingPath === filepath;
  const canEdit =
    content !== undefined &&
    !truncated &&
    !isLoading &&
    !error &&
    canEditOpenedArtifact({
      filepath,
      isCodeFile,
      isWriteFile,
      isSkillFile,
      isMock: Boolean(isMock),
      hasRevision: typeof sha256 === "string" && sha256.length === 64,
      isStaticWebsite: env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true",
    });
  const editorContent = isDirty ? activeDraft.draftContent : visibleContent;

  useEffect(() => {
    // A byte-range preview can carry the same full-file ETag as the complete
    // response. Only complete content can establish an editing baseline.
    if (
      content === undefined ||
      sha256 === undefined ||
      isWriteFile ||
      truncated
    ) {
      return;
    }
    setDrafts((current) => {
      const existing = current[filepath] ?? createArtifactDraft(filepath);
      const next = reconcileArtifactDraft(existing, { content, sha256 });
      if (next === existing) {
        return current;
      }
      return { ...current, [filepath]: next };
    });
  }, [content, filepath, isWriteFile, setDrafts, sha256, truncated]);

  const [viewMode, setViewMode] = useState<"code" | "preview">(
    isEditing ? "code" : artifactViewState.initialViewMode,
  );
  const [isInstalling, setIsInstalling] = useState(false);
  const isLoadingFullContent = fullContentRequested && isLoading;
  const effectiveViewMode =
    truncated && language === "html" ? "code" : viewMode;
  const selection = useArtifactSelection({
    filepath,
    threadId,
    ownerId: user?.id,
    source: editorContent,
    revision: activeDraft.baselineSha256,
    enabled:
      isCodeFile &&
      !isWriteFile &&
      !isSkillFile &&
      !isMock &&
      !isLoading &&
      !error &&
      !thread.isLoading &&
      !isSaving &&
      env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true",
    editable:
      canEdit &&
      !thread.isLoading &&
      !isSaving &&
      !activeDraft.conflict &&
      activeDraft.baselineSha256 === sha256,
  });
  useEffect(() => {
    setViewMode(isEditing ? "code" : artifactViewState.initialViewMode);
  }, [artifactViewState.initialViewMode, filepathFromProps, isEditing]);

  const confirmDiscard = useCallback(() => {
    return !isDirty || window.confirm(t.artifactEditing.discardChanges);
  }, [isDirty, t.artifactEditing.discardChanges]);

  const discardDraft = useCallback(() => {
    const hasCompleteContent =
      !truncated && content !== undefined && sha256 !== undefined;
    const latestContent = hasCompleteContent
      ? content
      : activeDraft.baselineContent;
    const latestSha256 = hasCompleteContent
      ? sha256
      : activeDraft.baselineSha256;
    setDrafts((current) => ({
      ...current,
      [filepath]: {
        ...activeDraft,
        baselineContent: latestContent,
        baselineSha256: latestSha256,
        draftContent: latestContent,
        conflict: false,
      },
    }));
    setEditingPath(null);
  }, [
    activeDraft,
    content,
    filepath,
    setDrafts,
    setEditingPath,
    sha256,
    truncated,
  ]);

  const handleSave = useCallback(async () => {
    if (
      !canEdit ||
      !isDirty ||
      isSaving ||
      thread.isLoading ||
      activeDraft.conflict ||
      activeDraft.baselineSha256 === null
    ) {
      return;
    }

    const submittedDraftContent = activeDraft.draftContent;
    const submittedBaselineSha256 = activeDraft.baselineSha256;
    setIsSaving(true);
    try {
      const result = await updateArtifactContent({
        threadId,
        filepath,
        content: submittedDraftContent,
        expectedSha256: submittedBaselineSha256,
      });
      // A refetch started before or during the save can still return old bytes.
      // Cancel both preview and full reads before publishing the saved revision.
      await queryClient.cancelQueries({
        queryKey: ["artifact", filepathFromProps, threadId, isMock],
      });
      setDrafts((current) => ({
        ...current,
        [filepath]: (() => {
          const currentDraft = current[filepath] ?? activeDraft;
          const changedSinceSubmit =
            currentDraft.draftContent !== submittedDraftContent ||
            currentDraft.baselineSha256 !== submittedBaselineSha256;
          return {
            ...currentDraft,
            baselineContent: submittedDraftContent,
            baselineSha256: result.sha256,
            draftContent: changedSinceSubmit
              ? currentDraft.draftContent
              : submittedDraftContent,
            conflict: false,
          };
        })(),
      }));
      queryClient.setQueryData(
        ["artifact", filepathFromProps, threadId, isMock, fullContentRequested],
        (
          current:
            | { content?: string; url?: string; sha256?: string }
            | undefined,
        ) => ({
          ...current,
          content: submittedDraftContent,
          sha256: result.sha256,
        }),
      );
      toast.success(t.artifactEditing.saved);
    } catch (error) {
      if (error instanceof ArtifactRequestError && error.status === 412) {
        setDrafts((current) => ({
          ...current,
          [filepath]: { ...(current[filepath] ?? activeDraft), conflict: true },
        }));
        void queryClient.invalidateQueries({
          queryKey: ["artifact", filepathFromProps, threadId, isMock],
        });
        toast.error(t.artifactEditing.conflict);
      } else if (
        error instanceof ArtifactRequestError &&
        error.status === 409
      ) {
        toast.error(t.artifactEditing.runInProgress);
      } else {
        toast.error(
          error instanceof Error ? error.message : t.artifactEditing.saveFailed,
        );
      }
    } finally {
      setIsSaving(false);
    }
  }, [
    activeDraft,
    canEdit,
    filepath,
    filepathFromProps,
    fullContentRequested,
    isDirty,
    isMock,
    isSaving,
    queryClient,
    setDrafts,
    t.artifactEditing,
    thread.isLoading,
    threadId,
  ]);

  const handleInstallSkill = useCallback(async () => {
    if (isInstalling) return;

    setIsInstalling(true);
    try {
      const result = await installSkill({
        thread_id: threadId,
        path: filepath,
      });
      if (result.success) {
        toast.success(result.message);
      } else {
        toast.error(result.message ?? "Failed to install skill");
      }
    } catch (error) {
      console.error("Failed to install skill:", error);
      if (error instanceof SkillRequestError && error.isAdminRequired) {
        toast.error(t.settings.skills.installAdminRequired);
      } else {
        toast.error("Failed to install skill");
      }
    } finally {
      setIsInstalling(false);
    }
  }, [threadId, filepath, isInstalling, t]);
  return (
    <Artifact className={cn("@container/artifact", className)}>
      <ArtifactHeader className="shrink-0 flex-wrap gap-x-2 gap-y-1 px-2 @lg/artifact:grid @lg/artifact:grid-cols-[minmax(0,1fr)_auto_auto]">
        <div className="flex min-w-0 basis-full items-center gap-1">
          <FileTypeIcon filename={filepath} compact />
          <ArtifactTitle className="min-w-0">
            {isWriteFile ? (
              <div className="px-2 wrap-anywhere">{filename}</div>
            ) : (
              <Select
                value={filepath}
                onValueChange={(nextFilepath) => {
                  if (confirmDiscard()) {
                    if (isDirty) {
                      discardDraft();
                    }
                    select(nextFilepath);
                  }
                }}
              >
                <SelectTrigger
                  title={filename}
                  className="max-w-full border-none bg-transparent! shadow-none select-none focus:outline-0 active:outline-0 *:data-[slot=select-value]:block *:data-[slot=select-value]:truncate"
                >
                  <SelectValue placeholder="Select a file" />
                </SelectTrigger>
                <SelectContent className="max-w-[calc(100vw-2rem)] wrap-anywhere select-none">
                  <SelectGroup>
                    {artifactOptions.map((option) => (
                      <SelectItem key={option} value={option}>
                        {getFileName(option)}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                </SelectContent>
              </Select>
            )}
          </ArtifactTitle>
        </div>
        <div className="flex max-w-full flex-wrap items-center gap-2 empty:hidden">
          {artifactViewState.canPreview && (!truncated || isTabular) && (
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={viewMode}
              onValueChange={(value) => {
                if (value) {
                  setViewMode(value as "code" | "preview");
                }
              }}
            >
              <ToggleGroupItem
                value="code"
                aria-label={t.artifactPreview.viewSource}
              >
                <Code2Icon />
              </ToggleGroupItem>
              <ToggleGroupItem
                value="preview"
                aria-label={
                  isTabular ? t.artifactTable.title : t.common.preview
                }
              >
                <EyeIcon />
              </ToggleGroupItem>
            </ToggleGroup>
          )}
          {(isSaving || isDirty || activeDraft.conflict) && (
            <span
              className={cn(
                "text-muted-foreground max-w-32 truncate text-xs",
                activeDraft.conflict && "text-destructive",
              )}
              aria-live="polite"
            >
              {isSaving
                ? t.artifactEditing.saving
                : activeDraft.conflict
                  ? t.artifactEditing.conflictShort
                  : t.artifactEditing.unsaved}
            </span>
          )}
        </div>
        <div className="ml-auto min-w-0 @lg/artifact:col-start-3">
          <ArtifactActions className="flex-wrap justify-end">
            {canEdit && !isEditing && (
              <ArtifactAction
                icon={PencilIcon}
                label={t.common.edit}
                tooltip={t.common.edit}
                disabled={thread.isLoading}
                onClick={() => {
                  setViewMode("code");
                  setEditingPath(filepath);
                }}
              />
            )}
            {canEdit && isEditing && (
              <ArtifactAction
                className={cn(
                  isDirty && !activeDraft.conflict && "text-primary",
                )}
                icon={isSaving ? LoaderIcon : SaveIcon}
                label={t.common.save}
                tooltip={
                  thread.isLoading
                    ? t.artifactEditing.runInProgress
                    : activeDraft.conflict
                      ? t.artifactEditing.conflict
                      : t.common.save
                }
                disabled={
                  !isDirty ||
                  isSaving ||
                  thread.isLoading ||
                  activeDraft.conflict
                }
                onClick={() => void handleSave()}
              />
            )}
            {isEditing && (
              <ArtifactAction
                icon={PencilOffIcon}
                label={t.artifactEditing.exit}
                tooltip={t.artifactEditing.exit}
                disabled={isSaving}
                onClick={() => setEditingPath(null)}
              />
            )}
            {canEdit && isEditing && (
              <ArtifactAction
                icon={RotateCcwIcon}
                label={t.artifactEditing.discard}
                tooltip={t.artifactEditing.discard}
                disabled={isSaving}
                onClick={() => {
                  if (confirmDiscard()) {
                    discardDraft();
                  }
                }}
              />
            )}
            {!isEditing &&
              !isWriteFile &&
              filepath.endsWith(".skill") &&
              isAdmin && (
                <Tooltip content={t.toolCalls.skillInstallTooltip}>
                  <ArtifactAction
                    icon={isInstalling ? LoaderIcon : PackageIcon}
                    label={t.common.install}
                    tooltip={t.common.install}
                    disabled={
                      isInstalling ||
                      env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true"
                    }
                    onClick={handleInstallSkill}
                  />
                </Tooltip>
              )}
            {!isEditing && !isWriteFile && (
              <ArtifactAction
                icon={SquareArrowOutUpRightIcon}
                label={t.common.openInNewWindow}
                tooltip={
                  isTabular && isDirty
                    ? t.artifactTable.savedVersion
                    : t.common.openInNewWindow
                }
                onClick={() => {
                  const w = window.open(
                    resolveArtifactOpenURL({
                      filepath,
                      threadId,
                      isMock,
                      hasPluginPreview: !!pluginPreview,
                    }),
                    "_blank",
                    "noopener,noreferrer",
                  );
                  if (w) w.opener = null;
                }}
              />
            )}
            {!isEditing && isCodeFile && (
              <ArtifactAction
                icon={CopyIcon}
                label={t.clipboard.copyToClipboard}
                disabled={!content || truncated}
                onClick={() => {
                  void (async () => {
                    const didCopy = await writeTextToClipboard(
                      editorContent ?? "",
                    );
                    if (!didCopy) {
                      toast.error(t.clipboard.failedToCopyToClipboard);
                      return;
                    }

                    toast.success(t.clipboard.copiedToClipboard);
                  })().catch(() => {
                    toast.error(t.clipboard.failedToCopyToClipboard);
                  });
                }}
                tooltip={t.clipboard.copyToClipboard}
              />
            )}
            {!isEditing && !isWriteFile && (
              <ArtifactDownloadButton
                filepath={filepath}
                threadId={threadId}
                isMock={isMock}
                compact
              />
            )}
            <ArtifactAction
              icon={XIcon}
              label={t.common.close}
              onClick={() => {
                if (
                  !hasUnsavedDrafts ||
                  window.confirm(t.artifactEditing.discardChanges)
                ) {
                  setDrafts({});
                  setEditingPath(null);
                  setOpen(false);
                }
              }}
              tooltip={t.common.close}
            />
          </ArtifactActions>
        </div>
      </ArtifactHeader>
      <ArtifactContent className="flex flex-col p-0">
        {selection.toolbar}
        {truncated && !(isTabular && effectiveViewMode === "preview") && (
          <div className="border-border bg-muted/40 flex shrink-0 items-center justify-between gap-3 border-b px-4 py-2 text-sm">
            <span className="text-muted-foreground">
              {t.artifactPreview.limited(
                formatArtifactBytes(previewBytes) ?? "1 MiB",
                formatArtifactBytes(totalBytes),
              )}
            </span>
            <Button size="sm" variant="outline" onClick={loadFullContent}>
              {t.artifactPreview.loadFullFile}
            </Button>
          </div>
        )}
        {isLoadingFullContent && (
          <div className="border-border text-muted-foreground flex shrink-0 items-center gap-2 border-b px-4 py-2 text-sm">
            <LoaderIcon className="size-4 animate-spin" />
            {t.artifactPreview.loadingFullFile}
          </div>
        )}
        <div className="min-h-0 flex-1">
          {error && (
            <ArtifactPreviewError
              filepath={filepath}
              threadId={threadId}
              isMock={isMock}
              message={t.artifactPreview.previewFailed}
              downloadLabel={t.common.download}
            />
          )}
          {artifactViewState.canPreview &&
            !error &&
            (isTabular || effectiveViewMode === "preview") &&
            (!isLoading || isTabular) &&
            (!truncated || language === "markdown" || isTabular) &&
            (language === "markdown" || language === "html" || isTabular) && (
              <ArtifactFilePreview
                content={editorContent}
                language={language ?? "text"}
                scrollKey={`${threadId}:${filepathFromProps}`}
                artifact={{ filepath, threadId, isMock }}
                url={url}
                truncated={truncated}
                active={effectiveViewMode === "preview" && !isLoading}
                onTextSelection={selection.onTextSelection}
              />
            )}
          {isCodeFile &&
            !error &&
            effectiveViewMode === "code" &&
            !truncated &&
            !isLoading && (
              <CodeEditor
                className="size-full resize-none rounded-none border-none"
                value={editorContent ?? ""}
                readonly={!isEditing}
                disabled={thread.isLoading || isSaving}
                autoFocus={isEditing}
                onChange={(nextContent) => {
                  setDrafts((current) => ({
                    ...current,
                    [filepath]: {
                      ...(current[filepath] ?? activeDraft),
                      draftContent: nextContent,
                    },
                  }));
                }}
                onSave={() => void handleSave()}
                onSelectionChange={selection.onSourceSelection}
                language={language}
              />
            )}
          {isCodeFile &&
            !error &&
            truncated &&
            effectiveViewMode === "code" && (
              <pre className="size-full overflow-auto p-4 font-mono text-sm whitespace-pre-wrap">
                {visibleContent}
              </pre>
            )}
          {!isCodeFile && canPreviewInBrowser && (
            <iframe
              className="size-full"
              // PDFs render WITHOUT the sandbox attribute: Chromium blocks
              // its built-in PDF viewer inside ``sandbox=""``. This is safe
              // because the endpoint declares ``application/pdf`` and sends
              // ``X-Content-Type-Options: nosniff``, so the bytes cannot be
              // reinterpreted as active markup, and the PDFium viewer
              // exposes no same-origin script surface. Active content
              // (HTML/XML family) never reaches this branch — the backend
              // serves it as an attachment.
              sandbox={getFileExtension(filepath) === "pdf" ? undefined : ""}
              src={urlOfArtifact({ filepath, threadId, isMock })}
              // Accessible name for the frame (WCAG frame titles); the PDF
              // branch must not be located by a bare ``iframe:not([title])``.
              title={filename}
            />
          )}
          {!isCodeFile && !canPreviewInBrowser && (
            <PluginArtifactPreview
              filepath={filepath}
              threadId={threadId}
              isMock={isMock}
              isRunning={thread.isLoading}
            />
          )}
        </div>
      </ArtifactContent>
    </Artifact>
  );
}

function useThrottledValue(
  value: string,
  intervalMs: number,
  resetKey: string,
) {
  const [throttledValue, setThrottledValue] = useState(value);
  const latestValueRef = useRef(value);
  const lastFlushAtRef = useRef(0);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const resetKeyRef = useRef(resetKey);

  useEffect(() => {
    latestValueRef.current = value;

    if (resetKeyRef.current !== resetKey) {
      resetKeyRef.current = resetKey;
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
        timeoutRef.current = null;
      }
      lastFlushAtRef.current = Date.now();
      setThrottledValue(value);
      return;
    }

    if (intervalMs <= 0) {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
        timeoutRef.current = null;
      }
      lastFlushAtRef.current = Date.now();
      setThrottledValue(value);
      return;
    }

    const now = Date.now();
    const elapsed = now - lastFlushAtRef.current;
    if (lastFlushAtRef.current === 0 || elapsed >= intervalMs) {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
        timeoutRef.current = null;
      }
      lastFlushAtRef.current = now;
      setThrottledValue(value);
      return;
    }

    if (timeoutRef.current) {
      return;
    }

    timeoutRef.current = setTimeout(() => {
      timeoutRef.current = null;
      lastFlushAtRef.current = Date.now();
      setThrottledValue(latestValueRef.current);
    }, intervalMs - elapsed);
  }, [intervalMs, resetKey, value]);

  useEffect(() => {
    return () => {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
      }
    };
  }, []);

  return intervalMs <= 0 || resetKeyRef.current !== resetKey
    ? value
    : throttledValue;
}

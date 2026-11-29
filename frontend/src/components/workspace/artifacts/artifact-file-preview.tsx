"use client";

import { RotateCwIcon } from "lucide-react";
import dynamic from "next/dynamic";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { defaultUrlTransform, type UrlTransform } from "streamdown";

import { Button } from "@/components/ui/button";
import { FileTypeIcon } from "@/components/workspace/file-type-icon";
import { prepareHtmlPreview } from "@/core/artifacts/html-assets";
import {
  getTabularDelimiter,
  appendHtmlPreviewScrollRestoration,
  createHtmlPreviewScrollKey,
  HTML_PREVIEW_SCROLL_MESSAGE_SOURCE,
} from "@/core/artifacts/preview";
import { rehypeArtifactSourceRanges } from "@/core/artifacts/selection-dom";
import {
  type ArtifactImageContext,
  resolveArtifactImageURL,
} from "@/core/artifacts/utils";
import { extractCitationSources } from "@/core/citations/sources";
import { useI18n } from "@/core/i18n/hooks";
import {
  SafeStreamdown,
  toStreamdownComponents,
} from "@/core/streamdown/components";
import { getFileExtensionDisplayName, getFileName } from "@/core/utils/files";

import { ArtifactLink } from "../citations/artifact-link";
import { CitationSourcesPanel } from "../citations/citation-sources-panel";

import { ArtifactDownloadButton } from "./artifact-download-button";
import { artifactMarkdownPlugins } from "./markdown-preview-plugins";

export function ArtifactPreviewError({
  filepath,
  threadId,
  isMock,
  message,
  downloadLabel,
  onRetry,
}: {
  filepath: string;
  threadId: string;
  isMock?: boolean;
  message: string;
  downloadLabel: string;
  onRetry?: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="flex size-full items-center justify-center p-6">
      <div className="flex max-w-sm flex-col items-center gap-4 text-center">
        <p className="text-muted-foreground text-sm">{message}</p>
        <div className="flex flex-wrap justify-center gap-2">
          {onRetry && (
            <Button variant="outline" onClick={onRetry}>
              <RotateCwIcon className="size-4" />
              {t.artifactPreview.retry}
            </Button>
          )}
          <ArtifactDownloadButton
            filepath={filepath}
            threadId={threadId}
            isMock={isMock}
            label={downloadLabel}
          />
        </div>
      </div>
    </div>
  );
}

export function formatArtifactBytes(bytes: number | undefined) {
  if (bytes === undefined) return undefined;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

export function ArtifactDownloadFallback({
  filepath,
  threadId,
  isMock,
}: {
  filepath: string;
  threadId: string;
  isMock?: boolean;
}) {
  const filename = getFileName(filepath);
  const fileType = getFileExtensionDisplayName(filepath);
  const { t } = useI18n();

  return (
    <div className="flex size-full items-center justify-center p-6">
      <div className="flex max-w-sm flex-col items-center gap-4 text-center">
        <FileTypeIcon filename={filepath} className="size-16 [&>svg]:size-9" />
        <div className="space-y-1">
          <div className="font-medium break-all">{filename}</div>
          <div className="text-muted-foreground text-sm">{fileType}</div>
        </div>
        <p className="text-muted-foreground text-sm">
          {t.artifactPreview.unavailable}
        </p>
        <ArtifactDownloadButton
          filepath={filepath}
          threadId={threadId}
          isMock={isMock}
        />
      </div>
    </div>
  );
}

const ArtifactTablePreview = dynamic(() =>
  import("./artifact-table-preview").then(
    (module) => module.ArtifactTablePreview,
  ),
);

function SvgArtifactImage({
  content,
  filename,
}: {
  content: string;
  filename: string;
}) {
  const { t } = useI18n();
  // Image mode disables SVG scripts. A data URL also gives the image an opaque
  // origin if the user opens it separately through the browser's image menu.
  const src = useMemo(
    () => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(content)}`,
    [content],
  );
  const [failedSrc, setFailedSrc] = useState<string>();
  if (failedSrc === src) {
    return (
      <p className="text-muted-foreground p-6 text-sm" role="status">
        {t.artifactPreview.previewFailed}
      </p>
    );
  }
  return (
    <img
      alt={filename}
      className="size-full object-contain"
      src={src}
      onError={() => setFailedSrc(src)}
    />
  );
}

export function ArtifactFilePreview({
  content,
  language,
  scrollKey,
  url,
  artifact,
  truncated = false,
  active = true,
  onTextSelection,
}: {
  content: string;
  language: string;
  scrollKey: string;
  url?: string;
  artifact?: ArtifactImageContext;
  truncated?: boolean;
  active?: boolean;
  onTextSelection?: (container: HTMLElement) => void;
}) {
  const { t } = useI18n();
  const selectionPlugins = useMemo(
    () =>
      [
        ...(artifactMarkdownPlugins.rehypePlugins ?? []),
        [rehypeArtifactSourceRanges, { source: content }],
      ] as typeof artifactMarkdownPlugins.rehypePlugins,
    [content],
  );
  const { filepath, threadId, isMock } = artifact ?? {};
  const transformUrl = useCallback<UrlTransform>(
    (src, key, node) =>
      defaultUrlTransform(
        node.tagName === "img" && key === "src" && filepath && threadId
          ? resolveArtifactImageURL(src, { filepath, threadId, isMock })
          : src,
        key,
        node,
      ),
    [filepath, threadId, isMock],
  );
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const scrollPositionRef = useRef({ x: 0, y: 0 });
  const scrollMessageKey = useMemo(
    () => createHtmlPreviewScrollKey(scrollKey),
    [scrollKey],
  );
  const previewIdentity = useMemo(
    () => ({ content, language, scrollKey, url }),
    [content, language, scrollKey, url],
  );
  const [htmlPreview, setHtmlPreview] = useState<{
    identity: typeof previewIdentity;
    url?: string;
    failedResources?: number;
    error?: boolean;
  }>();
  const currentPreview =
    htmlPreview?.identity === previewIdentity ? htmlPreview : undefined;
  const citationSources = useMemo(
    () =>
      language === "markdown" ? extractCitationSources(content ?? "") : [],
    [content, language],
  );

  useEffect(() => {
    scrollPositionRef.current = { x: 0, y: 0 };
  }, [scrollMessageKey]);

  useEffect(() => {
    if (language !== "html") {
      return;
    }

    const handleMessage = (event: MessageEvent) => {
      if (event.source !== iframeRef.current?.contentWindow) {
        return;
      }
      if (!isArtifactScrollMessage(event.data, scrollMessageKey)) {
        return;
      }

      if (event.data.type === "save") {
        const x = scrollCoordinate(event.data.x);
        const y = scrollCoordinate(event.data.y);
        if (x !== undefined && y !== undefined) {
          scrollPositionRef.current = { x, y };
        }
        return;
      }

      iframeRef.current?.contentWindow?.postMessage(
        {
          source: HTML_PREVIEW_SCROLL_MESSAGE_SOURCE,
          key: scrollMessageKey,
          type: "restore",
          ...scrollPositionRef.current,
        },
        "*",
      );
    };

    window.addEventListener("message", handleMessage);
    return () => {
      window.removeEventListener("message", handleMessage);
    };
  }, [language, scrollMessageKey]);

  useEffect(() => {
    if (language !== "html") {
      return;
    }
    const controller = new AbortController();
    const reader = new FileReader();
    const showError = () => {
      if (!controller.signal.aborted)
        setHtmlPreview({ identity: previewIdentity, error: true });
    };
    reader.onerror = showError;
    void prepareHtmlPreview(content, url, controller.signal).then(
      (prepared) => {
        if (controller.signal.aborted) {
          return;
        }
        const html = appendHtmlPreviewScrollRestoration(
          prepared.content,
          scrollKey,
        );
        // A data document has an opaque origin and honors the artifact's doctype,
        // including quirks mode for HTML fragments. srcdoc forces standards mode.
        reader.onload = () => {
          if (!controller.signal.aborted && typeof reader.result === "string") {
            setHtmlPreview({
              identity: previewIdentity,
              url: reader.result,
              failedResources: prepared.failedResources,
            });
          }
        };
        reader.readAsDataURL(
          new Blob([html], { type: "text/html;charset=utf-8" }),
        );
      },
      showError,
    );

    return () => {
      controller.abort();
      reader.abort();
    };
  }, [content, language, scrollKey, url, previewIdentity]);

  if (language === "svg" && !truncated) {
    return (
      <SvgArtifactImage
        content={content}
        filename={filepath ? getFileName(filepath) : t.common.preview}
      />
    );
  }
  const delimiter = getTabularDelimiter(language);
  if (delimiter !== null) {
    return (
      <ArtifactTablePreview
        content={content}
        delimiter={delimiter}
        truncated={truncated}
        identity={scrollKey}
        active={active}
      />
    );
  }
  if (language === "markdown") {
    return (
      <div
        className="size-full overflow-auto px-4 py-3"
        onMouseUp={(event) => onTextSelection?.(event.currentTarget)}
        onKeyUp={(event) => onTextSelection?.(event.currentTarget)}
        onTouchEnd={(event) => onTextSelection?.(event.currentTarget)}
        data-testid="artifact-markdown-preview"
      >
        <SafeStreamdown
          // Streamdown memoizes blocks by content, not the image URL resolver.
          key={JSON.stringify([scrollKey, filepath, threadId, Boolean(isMock)])}
          className="min-w-0"
          {...artifactMarkdownPlugins}
          mode={onTextSelection ? "static" : undefined}
          rehypePlugins={
            onTextSelection
              ? selectionPlugins
              : artifactMarkdownPlugins.rehypePlugins
          }
          urlTransform={transformUrl}
          components={toStreamdownComponents({ a: ArtifactLink })}
        >
          {content ?? ""}
        </SafeStreamdown>
        <CitationSourcesPanel sources={citationSources} className="mb-4" />
      </div>
    );
  }
  if (language === "html") {
    return (
      <div className="flex size-full flex-col">
        {(!currentPreview?.url || !!currentPreview.failedResources) && (
          <p className="text-muted-foreground px-4 py-2 text-sm" role="status">
            {currentPreview?.error
              ? t.artifactPreview.previewFailed
              : currentPreview?.failedResources
                ? t.artifactPreview.resourcesUnavailable
                : t.artifactPreview.loadingPreview}
          </p>
        )}
        <iframe
          ref={iframeRef}
          className="min-h-0 w-full flex-1"
          title="Artifact preview"
          // allow-scripts is needed for the scroll-restoration injected
          // script (appendHtmlPreviewScrollRestoration) which communicates
          // via postMessage. allow-same-origin is deliberately omitted: the
          // opaque origin prevents access to parent.document and cookies,
          // and postMessage(..., "*") works fine from it.
          sandbox="allow-scripts allow-forms"
          src={currentPreview?.url}
        />
      </div>
    );
  }
  return null;
}

function isArtifactScrollMessage(
  data: unknown,
  key: string,
): data is {
  type: "save" | "restore-request";
  x?: unknown;
  y?: unknown;
} {
  return (
    typeof data === "object" &&
    data !== null &&
    "source" in data &&
    data.source === HTML_PREVIEW_SCROLL_MESSAGE_SOURCE &&
    "key" in data &&
    data.key === key &&
    "type" in data &&
    (data.type === "save" || data.type === "restore-request")
  );
}

function scrollCoordinate(value: unknown) {
  return typeof value === "number" && Number.isFinite(value)
    ? value
    : undefined;
}

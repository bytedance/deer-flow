import type { BaseStream } from "@langchain/langgraph-sdk/react";

import { fetch } from "@/core/api/fetcher";
import { getToolCalls } from "@/core/messages/tool-calls";
import { getFileExtension } from "@/core/utils/files";

import type { AgentThreadState } from "../threads";

import { previewDataUrl } from "./binary-preview";
import { buildWriteFileDraftContent, parseWriteFileArtifact } from "./preview";
import { urlOfArtifact } from "./utils";

function fnv1aHash(value: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, "0");
}

async function sha256OfText(content: string): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    // crypto.subtle is only exposed in secure contexts (HTTPS or localhost).
    // On a non-secure origin such as http://<lan-ip>:<port> it is undefined, so
    // hashing would throw and break artifact preview + inline editing
    // (issue #4864). The Gateway returns the real SHA-256 via the ETag header,
    // so this fallback is only a last-resort fingerprint used for draft
    // reconciliation when that header is absent.
    return fnv1aHash(content);
  }
  const digest = await subtle.digest(
    "SHA-256",
    new TextEncoder().encode(content),
  );
  return Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

export const ARTIFACT_PREVIEW_MAX_BYTES = 1024 * 1024;

export function parseContentRange(value: string | null) {
  const match = value?.match(/^bytes (?:(\d+)-(\d+)|\*)\/(\d+)$/);
  if (!match) return undefined;
  return {
    end: match[2] === undefined ? undefined : Number(match[2]),
    total: Number(match[3]),
  };
}

export async function loadArtifactContent({
  filepath,
  threadId,
  isMock,
  full = false,
  signal,
}: {
  filepath: string;
  threadId: string;
  isMock?: boolean;
  full?: boolean;
  signal?: AbortSignal;
}) {
  let enhancedFilepath = filepath;
  if (filepath.endsWith(".skill")) {
    enhancedFilepath = filepath + "/SKILL.md";
  }
  const url = urlOfArtifact({ filepath: enhancedFilepath, threadId, isMock });
  const response = await fetch(url, {
    cache: "no-store",
    signal,
    headers: full
      ? undefined
      : { Range: `bytes=0-${ARTIFACT_PREVIEW_MAX_BYTES - 1}` },
  });
  const contentRange = parseContentRange(response.headers.get("Content-Range"));
  if (response.status === 416 && contentRange?.total === 0) {
    return {
      content: "",
      url,
      truncated: false,
      previewBytes: 0,
      totalBytes: 0,
      sha256:
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", // SHA-256 of empty content (keeps empty artifacts editable on non-secure origins)
    };
  }
  if (!response.ok) {
    throw new Error(`Failed to load artifact: ${response.status}`);
  }

  const bytes = await response.arrayBuffer();
  const truncated =
    !full &&
    response.status === 206 &&
    (contentRange?.end === undefined ||
      contentRange.total > contentRange.end + 1);
  // A bounded text excerpt may end partway through an encoded character.
  const isSvg = getFileExtension(filepath) === "svg";
  const bom =
    isSvg && bytes.byteLength >= 2 ? new DataView(bytes).getUint16(0) : 0;
  const encoding =
    bom === 0xfffe ? "utf-16le" : bom === 0xfeff ? "utf-16be" : "utf-8";
  const content = new TextDecoder(encoding).decode(bytes, {
    stream: truncated,
  });
  const etag = response.headers.get("etag");
  const sha256 =
    etag?.match(/^(?:W\/)?"([0-9a-fA-F]{64})"$/)?.[1]?.toLowerCase() ??
    (!truncated ? await sha256OfText(content) : undefined);
  const contentLengthHeader = response.headers.get("Content-Length");
  const contentLength =
    contentLengthHeader === null ? undefined : Number(contentLengthHeader);
  return {
    content,
    url,
    // The image decoder needs the original XML declaration and encoded bytes.
    ...(isSvg &&
      !truncated && { svgImageUrl: previewDataUrl(bytes, "image/svg+xml") }),
    sha256,
    truncated,
    previewBytes: bytes.byteLength,
    totalBytes:
      contentRange?.total ??
      (contentLength !== undefined && Number.isFinite(contentLength)
        ? contentLength
        : undefined),
  };
}

export function loadArtifactContentFromToolCall({
  url: urlString,
  thread,
}: {
  url: string;
  thread: BaseStream<AgentThreadState>;
}) {
  const target = parseWriteFileArtifact(urlString);
  if (!target) {
    return undefined;
  }

  const draftContent = buildWriteFileDraftContent({
    filepath: urlString,
    messages: thread.messages,
  });
  if (draftContent !== undefined) {
    return draftContent;
  }

  const { messageId, toolCallId } = target;
  if (messageId && toolCallId) {
    const message = thread.messages.find((message) => message.id === messageId);
    if (message?.type === "ai" && message.tool_calls) {
      const toolCall = getToolCalls(message).find(
        (toolCall) => toolCall.id === toolCallId,
      );
      if (toolCall) {
        return toolCall.args.content;
      }
    }
  }
}

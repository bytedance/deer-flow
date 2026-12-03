import { createReadStream, existsSync } from "node:fs";
import { readFile, realpath, stat } from "node:fs/promises";
import path from "node:path";
import { Readable } from "node:stream";

import {
  isDemoThreadId,
  resolveStaticDemoArtifact,
} from "@/core/threads/static-demo";

const DEMO_THREADS_PREFIX = "/demo/threads/";

const MIME_TYPES_BY_EXTENSION: Readonly<Record<string, string>> = {
  ".css": "text/css; charset=utf-8",
  ".csv": "text/csv; charset=utf-8",
  ".gif": "image/gif",
  ".html": "text/html; charset=utf-8",
  ".ico": "image/x-icon",
  ".jpeg": "image/jpeg",
  ".jpg": "image/jpeg",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
  ".mp3": "audio/mpeg",
  ".mp4": "video/mp4",
  ".ogg": "audio/ogg",
  ".pdf": "application/pdf",
  ".png": "image/png",
  ".svg": "image/svg+xml",
  ".txt": "text/plain; charset=utf-8",
  ".wav": "audio/wav",
  ".webm": "video/webm",
  ".webp": "image/webp",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".xml": "application/xml; charset=utf-8",
  ".zip": "application/zip",
};

export type ByteRangeResult =
  | { kind: "invalid" }
  | { kind: "unsatisfiable" }
  | { kind: "multiple" }
  | { kind: "range"; start: number; end: number };

export type StaticDemoArtifactFile = {
  filePath: string;
  size: number;
  mtimeMs: number;
  filename: string;
  contentType: string;
  etag: string;
  lastModified: string;
};

function resolveDemoThreadsRoot(): string {
  const cwd = process.cwd();
  const directRoot = path.resolve(cwd, "public", "demo", "threads");
  if (existsSync(/* turbopackIgnore: true */ directRoot)) {
    return directRoot;
  }
  const nestedRoot = path.resolve(cwd, "frontend", "public", "demo", "threads");
  if (existsSync(/* turbopackIgnore: true */ nestedRoot)) {
    return nestedRoot;
  }
  return directRoot;
}

function isWithinRoot(rootDir: string, candidatePath: string): boolean {
  const relativePath = path.relative(rootDir, candidatePath);
  return (
    relativePath.length > 0 &&
    !relativePath.startsWith("..") &&
    !path.isAbsolute(relativePath)
  );
}

function hasUnsafeSegment(segments: readonly string[]): boolean {
  return segments.some(
    (segment) =>
      segment.length === 0 ||
      segment === "." ||
      segment === ".." ||
      segment.includes("/") ||
      segment.includes("\\") ||
      segment.includes("\0"),
  );
}

async function resolveContainedFile(
  relativeSegments: readonly string[],
): Promise<string | null> {
  if (relativeSegments.length === 0 || hasUnsafeSegment(relativeSegments)) {
    return null;
  }
  const rootDir = resolveDemoThreadsRoot();
  const candidatePath = path.resolve(rootDir, ...relativeSegments);
  if (!isWithinRoot(rootDir, candidatePath)) {
    return null;
  }
  try {
    const [realRoot, realCandidate] = await Promise.all([
      realpath(/* turbopackIgnore: true */ rootDir),
      realpath(/* turbopackIgnore: true */ candidatePath),
    ]);
    if (!isWithinRoot(realRoot, realCandidate)) {
      return null;
    }
    return realCandidate;
  } catch {
    return null;
  }
}

export async function readStaticDemoThread(
  threadId: string,
): Promise<Record<string, unknown> | null> {
  if (!isDemoThreadId(threadId)) {
    return null;
  }
  const filePath = await resolveContainedFile([threadId, "thread.json"]);
  if (!filePath) {
    return null;
  }
  try {
    const raw = await readFile(/* turbopackIgnore: true */ filePath, "utf8");
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      Array.isArray(parsed)
    ) {
      return null;
    }
    return parsed as Record<string, unknown>;
  } catch {
    return null;
  }
}

export function contentTypeForPath(filePath: string): string {
  const extension = path.extname(filePath).toLowerCase();
  return MIME_TYPES_BY_EXTENSION[extension] ?? "application/octet-stream";
}

export async function resolveStaticDemoArtifactFile(
  threadId: string,
  artifactSegments: readonly string[],
): Promise<StaticDemoArtifactFile | null> {
  const publicPath = resolveStaticDemoArtifact(threadId, artifactSegments);
  if (!publicPath?.startsWith(DEMO_THREADS_PREFIX)) {
    return null;
  }
  const relativeSegments = publicPath
    .slice(DEMO_THREADS_PREFIX.length)
    .split("/");
  const filePath = await resolveContainedFile(relativeSegments);
  if (!filePath) {
    return null;
  }
  try {
    const fileStat = await stat(/* turbopackIgnore: true */ filePath);
    if (!fileStat.isFile()) {
      return null;
    }
    const mtimeMs = fileStat.mtimeMs;
    return {
      filePath,
      size: fileStat.size,
      mtimeMs,
      filename: path.basename(filePath),
      contentType: contentTypeForPath(filePath),
      etag: `"${fileStat.size.toString(16)}-${Math.trunc(mtimeMs).toString(16)}"`,
      lastModified: fileStat.mtime.toUTCString(),
    };
  } catch {
    return null;
  }
}

export function matchesIfRange(
  ifRangeHeader: string | null,
  etag: string,
  mtimeMs: number,
): boolean {
  if (!ifRangeHeader) {
    return true;
  }
  const trimmed = ifRangeHeader.trim();
  if (!trimmed) {
    return true;
  }
  if (trimmed.startsWith("W/")) {
    return false;
  }
  if (trimmed.startsWith('"')) {
    return trimmed === etag;
  }
  const parsedDate = Date.parse(trimmed);
  if (Number.isNaN(parsedDate)) {
    return false;
  }
  return Math.floor(mtimeMs / 1000) === Math.floor(parsedDate / 1000);
}

export function parseByteRangeHeader(
  rangeHeader: string,
  totalSize: number,
): ByteRangeResult {
  const match = /^bytes=(.*)$/i.exec(rangeHeader.trim());
  if (!match?.[1]) {
    return { kind: "invalid" };
  }
  const specs = match[1]
    .split(",")
    .map((spec) => spec.trim())
    .filter(Boolean);
  if (specs.length === 0) {
    return { kind: "invalid" };
  }

  const ranges: { start: number; end: number }[] = [];
  for (const spec of specs) {
    const parsed = parseByteRangeSpec(spec, totalSize);
    if (parsed.kind === "invalid") {
      return parsed;
    }
    if (parsed.kind === "range") {
      ranges.push({ start: parsed.start, end: parsed.end });
    }
  }
  if (ranges.length === 0) {
    return { kind: "unsatisfiable" };
  }

  ranges.sort((left, right) => left.start - right.start);
  const merged = [ranges[0]!];
  for (const range of ranges.slice(1)) {
    const last = merged[merged.length - 1]!;
    if (range.start <= last.end + 1) {
      last.end = Math.max(last.end, range.end);
    } else {
      merged.push(range);
    }
  }
  if (merged.length > 1) {
    return { kind: "multiple" };
  }
  return { kind: "range", start: merged[0]!.start, end: merged[0]!.end };
}

function parseByteRangeSpec(spec: string, totalSize: number): ByteRangeResult {
  const rangeMatch = /^(\d*)-(\d*)$/.exec(spec);
  if (!rangeMatch) {
    return { kind: "invalid" };
  }
  const [, startText, endText] = rangeMatch;
  if (!startText && !endText) {
    return { kind: "invalid" };
  }

  if (!startText && endText) {
    const suffixLength = Number.parseInt(endText, 10);
    if (
      !Number.isSafeInteger(suffixLength) ||
      suffixLength <= 0 ||
      totalSize <= 0
    ) {
      return { kind: "unsatisfiable" };
    }
    return {
      kind: "range",
      start: Math.max(0, totalSize - suffixLength),
      end: totalSize - 1,
    };
  }

  const start = Number.parseInt(startText!, 10);
  if (!Number.isSafeInteger(start) || start < 0) {
    return { kind: "invalid" };
  }
  if (start >= totalSize) {
    return { kind: "unsatisfiable" };
  }

  if (!endText) {
    return { kind: "range", start, end: totalSize - 1 };
  }

  const parsedEnd = Number.parseInt(endText, 10);
  if (!Number.isSafeInteger(parsedEnd) || parsedEnd < start) {
    return { kind: "unsatisfiable" };
  }
  return {
    kind: "range",
    start,
    end: Math.min(parsedEnd, totalSize - 1),
  };
}

function createReadableBody(
  filePath: string,
  signal: AbortSignal,
  options?: { start: number; end: number },
): ReadableStream<Uint8Array> {
  const nodeStream = createReadStream(
    /* turbopackIgnore: true */ filePath,
    options,
  );
  const handleAbort = () => {
    nodeStream.destroy();
  };
  if (signal.aborted) {
    nodeStream.destroy();
  } else {
    signal.addEventListener("abort", handleAbort, { once: true });
    nodeStream.once("close", () => {
      signal.removeEventListener("abort", handleAbort);
    });
  }
  return Readable.toWeb(nodeStream) as ReadableStream<Uint8Array>;
}

export function createStaticDemoArtifactResponse(
  file: StaticDemoArtifactFile,
  options: {
    rangeHeader: string | null;
    ifRangeHeader: string | null;
    download: boolean;
    signal: AbortSignal;
  },
): Response {
  const headers = new Headers({
    "Accept-Ranges": "bytes",
    "Content-Type": file.contentType,
    ETag: file.etag,
    "Last-Modified": file.lastModified,
  });

  if (options.download) {
    const safeFilename = file.filename.replace(/["\\\r\n]/g, "_");
    headers.set(
      "Content-Disposition",
      `attachment; filename="${safeFilename}"`,
    );
  }

  if (
    options.rangeHeader &&
    matchesIfRange(options.ifRangeHeader, file.etag, file.mtimeMs)
  ) {
    const parsed = parseByteRangeHeader(options.rangeHeader, file.size);
    if (parsed.kind === "unsatisfiable") {
      const unsatisfiableHeaders = new Headers({
        "Accept-Ranges": "bytes",
        "Content-Range": `bytes */${file.size}`,
        "Content-Length": "0",
      });
      return new Response(null, {
        status: 416,
        headers: unsatisfiableHeaders,
      });
    }
    if (parsed.kind === "range") {
      const chunkLength = parsed.end - parsed.start + 1;
      headers.set("Content-Length", String(chunkLength));
      headers.set(
        "Content-Range",
        `bytes ${parsed.start}-${parsed.end}/${file.size}`,
      );
      return new Response(
        createReadableBody(file.filePath, options.signal, {
          start: parsed.start,
          end: parsed.end,
        }),
        { status: 206, headers },
      );
    }
  }

  headers.set("Content-Length", String(file.size));
  if (file.size === 0) {
    return new Response(new Uint8Array(0), { status: 200, headers });
  }
  return new Response(createReadableBody(file.filePath, options.signal), {
    status: 200,
    headers,
  });
}

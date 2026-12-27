import { uploadFiles, type UploadedFileInfo } from "./api";
import {
  promptInputFilePartToFile,
  type PromptInputFilePart,
} from "./prompt-input-files";

export type AttachmentUploadStatus =
  | "pending"
  | "uploading"
  | "uploaded"
  | "failed"
  | "cancelled";

export type AttachmentUploadFailure = {
  part: PromptInputFilePart;
  cause: unknown;
};

export type AttachmentUploadErrorCode =
  | "inactive"
  | "thread_changed"
  | "not_ready"
  | "failed";

const sessionErrorMessages: Record<AttachmentUploadErrorCode, string> = {
  inactive: "Upload session is inactive",
  thread_changed: "Upload thread changed",
  not_ready: "Attachments are not ready",
  failed: "Failed to upload files.",
};

function failureMessage(cause: unknown): string | undefined {
  const message = cause instanceof Error ? cause.message : cause;
  return typeof message === "string" && message.trim() ? message : undefined;
}

/** Machine-readable session state and original per-file failures, separate from display text. */
export class AttachmentUploadError extends Error {
  constructor(
    readonly code: AttachmentUploadErrorCode,
    readonly failures: readonly AttachmentUploadFailure[] = [],
  ) {
    const cause = failures[0]?.cause;
    super(failureMessage(cause) ?? sessionErrorMessages[code], { cause });
    this.name = "AttachmentUploadError";
  }
}

type Entry = {
  status: AttachmentUploadStatus;
  result?: UploadedFileInfo;
  cause?: unknown;
  controller?: AbortController;
  promise?: Promise<void>;
};

/** One composer, one authenticated thread. Successful uploads survive a failed send. */
export class AttachmentUploadSession {
  // The draft owns its Files. A live session must not keep discarded files alive.
  private fileEntries = new WeakMap<File, Entry>();
  private urlEntries = new Map<string, Entry>();
  private inFlight = new Set<Entry>();
  private listeners = new Set<() => void>();
  private version = 0;
  private active = true;
  private threadId?: string;
  private cancellations = 0;
  constructor(private upload = uploadFiles) {}
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };
  snapshot = () => this.version;
  private emit() {
    this.version++;
    this.listeners.forEach((listener) => listener());
  }
  private getEntry(part: PromptInputFilePart) {
    return part.file
      ? this.fileEntries.get(part.file)
      : this.urlEntries.get(part.url);
  }
  private setEntry(part: PromptInputFilePart, entry: Entry) {
    if (part.file) this.fileEntries.set(part.file, entry);
    else this.urlEntries.set(part.url, entry);
  }
  status(part: PromptInputFilePart): AttachmentUploadStatus {
    return this.getEntry(part)?.status ?? "pending";
  }
  error(part: PromptInputFilePart): string | undefined {
    return failureMessage(this.getEntry(part)?.cause);
  }
  activate() {
    this.active = true;
  }
  deactivate() {
    this.cancellations++;
    this.active = false;
    for (const entry of this.inFlight) {
      entry.controller?.abort();
      if (entry.status === "uploading") entry.status = "cancelled";
    }
    this.emit();
  }
  cancel(part: PromptInputFilePart) {
    this.cancellations++;
    this.getEntry(part)?.controller?.abort();
    this.setEntry(part, { status: "cancelled" });
    this.emit();
  }
  async retry(part: PromptInputFilePart) {
    if (!this.threadId || !this.active) return;
    await this.start(part);
  }
  private start(part: PromptInputFilePart): Promise<void> {
    const current = this.getEntry(part);
    if (current?.status === "uploaded") return Promise.resolve();
    if (current?.status === "uploading") return current.promise!;
    const controller = new AbortController();
    const entry: Entry = { status: "uploading", controller };
    this.setEntry(part, entry);
    this.inFlight.add(entry);
    entry.promise = (async () => {
      try {
        if (!this.active || !this.threadId)
          throw new Error("Upload session is inactive");
        const file = await promptInputFilePartToFile(part, controller.signal);
        controller.signal.throwIfAborted();
        if (!file) throw new Error("Unable to prepare attachment");
        const response = await this.upload(
          this.threadId,
          [file],
          controller.signal,
        );
        controller.signal.throwIfAborted();
        if (!this.active || this.getEntry(part) !== entry) return;
        const result = response.files[0];
        if (
          !result ||
          response.files.length !== 1 ||
          response.skipped_files?.length
        )
          throw new Error("Attachment was not stored");
        entry.result = result;
        entry.status = "uploaded";
      } catch (error) {
        if (this.getEntry(part) === entry) {
          entry.status = controller.signal.aborted ? "cancelled" : "failed";
          if (entry.status === "failed") entry.cause = error;
        }
      } finally {
        this.inFlight.delete(entry);
        entry.controller = undefined;
        this.emit();
      }
    })();
    this.emit();
    return entry.promise;
  }
  async uploadAll(
    threadId: string,
    parts: PromptInputFilePart[],
  ): Promise<UploadedFileInfo[]> {
    if (!this.active) throw new AttachmentUploadError("inactive");
    if (this.threadId && this.threadId !== threadId)
      throw new AttachmentUploadError("thread_changed");
    this.threadId = threadId;
    const cancellations = this.cancellations;
    // Three workers bound memory and requests. A cancelled queued item stays cancelled this attempt.
    const queue = parts.map((part) => {
      if (["failed", "cancelled"].includes(this.status(part)))
        this.setEntry(part, { status: "pending" });
      return part;
    });
    this.emit();
    await Promise.all(
      Array.from({ length: Math.min(3, queue.length) }, async () => {
        while (queue.length && this.active) {
          const part = queue.shift()!;
          if (this.status(part) !== "cancelled") await this.start(part);
        }
      }),
    );
    if (
      !this.active ||
      cancellations !== this.cancellations ||
      parts.some((part) => this.status(part) !== "uploaded")
    ) {
      const failures = parts.flatMap((part) => {
        const entry = this.getEntry(part);
        return entry?.status === "failed" ? [{ part, cause: entry.cause }] : [];
      });
      throw new AttachmentUploadError(
        failures.length ? "failed" : "not_ready",
        failures,
      );
    }
    return parts.map((part) => this.getEntry(part)!.result!);
  }
}

import { CheckCircle2Icon, Loader2Icon, UploadIcon, XIcon } from "lucide-react";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import { useI18n } from "@/core/i18n/hooks";
import type { HumanInputField } from "@/core/messages/human-input";
import { uploadFiles } from "@/core/uploads/api";

export type FileSelection =
  | { status: "uploading" | "failed" | "invalid"; filename: string }
  | { status: "uploaded"; filename: string; receipt: string }
  | undefined;

export function ClarificationFileInput({
  field,
  controlId,
  threadId,
  requestId,
  disabled,
  selection,
  onChange,
}: {
  field: HumanInputField;
  controlId: string;
  threadId: string;
  requestId: string;
  disabled: boolean;
  selection: FileSelection;
  onChange: (selection: FileSelection) => void;
}) {
  const {
    t: { humanInput: t },
  } = useI18n();
  const current = useRef<AbortController | null>(null);
  useEffect(() => () => current.current?.abort(), [threadId, requestId]);
  const uploading = selection?.status === "uploading";
  const failed =
    selection?.status === "failed" || selection?.status === "invalid";

  async function choose(files: FileList | null) {
    if (disabled || !files?.length) return;
    current.current?.abort();
    const file = files[0]!;
    if (
      files.length !== 1 ||
      (field.accept?.length &&
        !field.accept.some((ext) => file.name.toLowerCase().endsWith(ext)))
    ) {
      onChange({ status: "invalid", filename: file.name });
      return;
    }
    const controller = new AbortController();
    current.current = controller;
    onChange({ status: "uploading", filename: file.name });
    try {
      const result = await uploadFiles(threadId, [file], controller.signal, {
        requestId,
        field: field.name,
      });
      if (controller.signal.aborted) return;
      const stored = result.files[0];
      if (
        result.success &&
        result.files.length === 1 &&
        stored?.filename &&
        stored.clarification_receipt
      ) {
        onChange({
          status: "uploaded",
          filename: stored.filename,
          receipt: stored.clarification_receipt,
        });
        return;
      }
    } catch {
      if (controller.signal.aborted) return;
    }
    onChange({ status: "failed", filename: file.name });
  }

  return (
    <div className="space-y-2">
      <div
        className="border-border text-muted-foreground focus-within:ring-ring/50 hover:bg-muted/50 relative flex min-h-14 items-center gap-2 rounded-md border border-dashed px-3 py-2 text-sm focus-within:ring-2"
        onDragOver={(event) => {
          event.preventDefault();
          event.stopPropagation();
        }}
        onDrop={(event) => {
          event.preventDefault();
          event.stopPropagation();
          void choose(event.dataTransfer.files);
        }}
      >
        <UploadIcon className="size-4 shrink-0" aria-hidden />
        <span>
          {t.fileChoose} {field.accept?.join(", ")}
        </span>
        <input
          className="absolute inset-0 size-full cursor-pointer opacity-0 disabled:cursor-default"
          id={controlId}
          type="file"
          disabled={disabled}
          accept={field.accept?.join(",")}
          aria-required={field.required}
          aria-invalid={failed}
          aria-describedby={selection ? controlId + "-status" : undefined}
          onChange={(event) => {
            void choose(event.currentTarget.files);
            event.currentTarget.value = "";
          }}
        />
      </div>
      {selection && (
        <div className="flex items-center gap-2 text-sm">
          {uploading && (
            <Loader2Icon
              className="size-4 motion-safe:animate-spin"
              aria-hidden
            />
          )}
          {selection.status === "uploaded" && (
            <CheckCircle2Icon className="size-4" aria-hidden />
          )}
          <div
            className="min-w-0 flex-1"
            id={controlId + "-status"}
            role="status"
          >
            <div className="truncate" title={selection.filename}>
              {selection.filename}
            </div>
            <div
              className={failed ? "text-destructive" : "text-muted-foreground"}
            >
              {uploading
                ? t.fileUploading
                : selection.status === "invalid"
                  ? t.fileInvalid
                  : failed
                    ? t.fileFailed
                    : t.fileUploaded}
            </div>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            disabled={disabled}
            aria-label={uploading ? t.fileCancel : t.fileRemove}
            onClick={() => {
              current.current?.abort();
              onChange(undefined);
            }}
          >
            <XIcon className="size-4" />
          </Button>
        </div>
      )}
    </div>
  );
}

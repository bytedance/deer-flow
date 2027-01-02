"use client";

import {
  CheckCircle2Icon,
  CheckIcon,
  Loader2Icon,
  MessageCircleQuestionMarkIcon,
  ShieldCheckIcon,
  XIcon,
} from "lucide-react";
import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useI18n } from "@/core/i18n/hooks";
import {
  buildHumanInputFormSubmissionValue,
  buildHumanInputFormSummary,
  buildInitialHumanInputFormValues,
  createHitlApprovalResponses,
  createHumanInputOptionResponse,
  createHumanInputTextResponse,
  parseApprovalArgsSummary,
  readHumanInputFormValue,
  type HitlApprovalDecision,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
  type HumanInputField,
  type HumanInputFormValue,
  type HumanInputOption,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import { isIMEComposing } from "@/lib/ime";
import { cn } from "@/lib/utils";

import {
  ClarificationFileInput,
  type FileSelection,
} from "./clarification-file-input";
import { MarkdownContent } from "./markdown-content";
import { createMarkdownLinkComponent } from "./markdown-link";
import { ToolCallDetails } from "./tool-call-details";

export type HumanInputSubmitResult = boolean | void;

export function shouldSubmitHumanInputTextOnKeyDown(
  event: KeyboardEvent<HTMLTextAreaElement>,
  isComposing = false,
) {
  return (
    event.key === "Enter" &&
    !event.shiftKey &&
    !isIMEComposing(event, isComposing)
  );
}

function isEmptyFieldValue(value: HumanInputFormValue | undefined) {
  if (value === undefined) {
    return true;
  }
  if (typeof value === "string") {
    return value.trim().length === 0;
  }
  if (Array.isArray(value)) {
    return value.length === 0;
  }
  return value === false;
}

export function findMissingRequiredFields(
  fields: HumanInputField[],
  values: Record<string, HumanInputFormValue>,
) {
  // Own-property reads only: field names like "toString" must never resolve
  // to inherited Object.prototype members and satisfy required validation.
  return fields.filter(
    (field) =>
      field.required &&
      isEmptyFieldValue(readHumanInputFormValue(values, field.name)),
  );
}

function FormFieldInput({
  field,
  value,
  disabled,
  selectPlaceholder,
  controlId,
  labelId,
  invalid,
  errorId,
  onChange,
}: {
  field: HumanInputField;
  value: HumanInputFormValue | undefined;
  disabled: boolean;
  selectPlaceholder: string;
  controlId: string;
  labelId: string;
  invalid: boolean;
  errorId?: string;
  onChange: (value: HumanInputFormValue) => void;
}) {
  const stringValue = typeof value === "string" ? value : "";
  const ariaProps = {
    "aria-required": field.required || undefined,
    "aria-invalid": invalid || undefined,
    "aria-describedby": invalid ? errorId : undefined,
  };

  if (field.type === "textarea") {
    return (
      <Textarea
        id={controlId}
        className="min-h-20 resize-y text-sm"
        disabled={disabled}
        placeholder={field.placeholder}
        value={stringValue}
        onChange={(event) => onChange(event.target.value)}
        {...ariaProps}
      />
    );
  }

  if (field.type === "select") {
    return (
      <Select
        disabled={disabled}
        value={stringValue}
        onValueChange={(next) => onChange(next)}
      >
        <SelectTrigger
          id={controlId}
          className="w-full"
          aria-labelledby={labelId}
          {...ariaProps}
        >
          <SelectValue placeholder={field.placeholder ?? selectPlaceholder} />
        </SelectTrigger>
        <SelectContent>
          {(field.options ?? []).map((option) => (
            <SelectItem key={option.id} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    );
  }

  if (field.type === "multi_select") {
    const selectedValues = Array.isArray(value) ? value : [];
    return (
      <div
        id={controlId}
        className="flex flex-wrap gap-2"
        role="group"
        aria-labelledby={labelId}
        aria-describedby={invalid ? errorId : undefined}
      >
        {(field.options ?? []).map((option) => {
          const selected = selectedValues.includes(option.value);
          return (
            <Button
              key={option.id}
              className={cn(
                "h-8 w-fit rounded-md px-2.5 text-left leading-5 whitespace-normal",
                selected && "border-primary/40 bg-primary/10",
              )}
              aria-pressed={selected}
              disabled={disabled}
              type="button"
              variant="outline"
              onClick={() => {
                onChange(
                  selected
                    ? selectedValues.filter((entry) => entry !== option.value)
                    : [...selectedValues, option.value],
                );
              }}
            >
              <span
                className={cn(
                  "border-border flex size-3.5 shrink-0 items-center justify-center rounded-sm border",
                  selected &&
                    "border-primary bg-primary text-primary-foreground",
                )}
                aria-hidden
              >
                {selected ? <CheckIcon className="size-2.5" /> : null}
              </span>
              {option.label}
            </Button>
          );
        })}
      </div>
    );
  }

  return (
    <Input
      id={controlId}
      className="text-sm"
      disabled={disabled}
      placeholder={field.placeholder}
      type={
        field.type === "number"
          ? "number"
          : field.type === "date"
            ? "date"
            : "text"
      }
      value={stringValue}
      onChange={(event) => onChange(event.target.value)}
      {...ariaProps}
    />
  );
}

export function HumanInputCard({
  request,
  disabled = false,
  pending = false,
  answeredResponse = null,
  threadId,
  allowFileUploads = false,
  onSubmit,
}: {
  request: HumanInputRequest;
  disabled?: boolean;
  pending?: boolean;
  answeredResponse?: HumanInputResponse | null;
  threadId?: string;
  allowFileUploads?: boolean;
  onSubmit?: (
    response: HumanInputResponse,
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
}) {
  const { t } = useI18n();
  const markdownComponents = useMemo(
    () => ({ a: createMarkdownLinkComponent(threadId) }),
    [threadId],
  );
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [isComposing, setIsComposing] = useState(false);
  const [formValues, setFormValues] = useState<
    Record<string, HumanInputFormValue>
  >(() => buildInitialHumanInputFormValues(request.fields ?? []));
  const [invalidFieldNames, setInvalidFieldNames] = useState<Set<string>>(
    () => new Set(),
  );
  const titleId = useId();
  const textInputId = useId();
  const formFieldIdBase = useId();
  const formErrorId = `${formFieldIdBase}-error`;
  const isForm = request.input_mode === "form";
  const allowText =
    request.input_mode === "free_text" ||
    request.input_mode === "choice_with_other";
  const options = request.options ?? [];
  const fields = request.fields ?? [];
  const [selections, setSelections] = useState<Record<string, FileSelection>>(
    {},
  );
  const submittingFiles = useRef(false);
  const fileFields = fields.filter((field) => field.type === "file");
  const canUpload = Boolean(allowFileUploads && threadId);
  const filesBlocked = fileFields.some(({ name, required }) => {
    const selection = selections[name];
    return (
      !canUpload || (selection ? selection.status !== "uploaded" : required)
    );
  });
  const readOnly = !onSubmit;
  const isDisabled =
    disabled || pending || Boolean(answeredResponse) || readOnly;
  const statusLabel = answeredResponse
    ? t.humanInput.answered
    : pending
      ? t.humanInput.pending
      : readOnly
        ? t.humanInput.readOnly
        : null;

  const submitResponse = async (response: HumanInputResponse) => {
    if (isDisabled || !onSubmit) {
      return;
    }
    setError("");
    const result = await onSubmit(response);
    if (result !== false && response.response_kind === "text") {
      setText("");
    }
  };

  const handleOptionClick = (option: HumanInputOption) => {
    void submitResponse(createHumanInputOptionResponse(request, option));
  };

  const handleFormValueChange = (name: string, value: HumanInputFormValue) => {
    const remaining = new Set(invalidFieldNames);
    remaining.delete(name);
    setInvalidFieldNames(remaining);
    // Keep the error node mounted while other fields are still invalid —
    // their aria-describedby must keep pointing at an existing element.
    if (remaining.size === 0) {
      setError("");
    }
    setFormValues((previous) => ({ ...previous, [name]: value }));
  };

  const handleFormSubmit = (event: { preventDefault(): void }) => {
    event.preventDefault();
    if (isDisabled || filesBlocked || submittingFiles.current) return;
    const values = { ...formValues };
    const uploads: Record<string, { filename: string; receipt: string }> = {};
    for (const field of fileFields) {
      const selection = selections[field.name];
      if (selection?.status === "uploaded") {
        values[field.name] = selection.filename;
        uploads[field.name] = {
          filename: selection.filename,
          receipt: selection.receipt,
        };
      }
    }
    const missing = findMissingRequiredFields(fields, values);
    if (missing.length > 0) {
      setInvalidFieldNames(new Set(missing.map((field) => field.name)));
      setError(t.humanInput.requiredError);
      return;
    }
    // Per the request-side-only protocol scope, form answers are submitted as
    // a readable v1 text response — no structured response kind is introduced.
    // The submitted value carries a JSON block keyed by stable field names so
    // the model can reconstruct the mapping unambiguously.
    if (!buildHumanInputFormSummary(request, values).trim()) {
      setError(t.humanInput.emptyError);
      return;
    }
    const response = createHumanInputTextResponse(
      request,
      buildHumanInputFormSubmissionValue(request, values),
    );
    if (fileFields.length && response.response_kind === "text") {
      response.uploads = uploads;
      submittingFiles.current = true;
    }
    void submitResponse(response).finally(() => {
      submittingFiles.current = false;
    });
  };

  const handleTextSubmit = (event: { preventDefault(): void }) => {
    event.preventDefault();
    const value = text.trim();
    if (!value) {
      setError(t.humanInput.emptyError);
      return;
    }
    void submitResponse(createHumanInputTextResponse(request, value));
  };

  const handleTextKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (shouldSubmitHumanInputTextOnKeyDown(event, isComposing)) {
      event.preventDefault();
      const value = text.trim();
      if (!value) {
        setError(t.humanInput.emptyError);
        return;
      }
      void submitResponse(createHumanInputTextResponse(request, value));
    }
  };

  const submitFooter = (
    <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
      {error ? (
        <p className="text-destructive text-sm" id={formErrorId} role="alert">
          {error}
        </p>
      ) : answeredResponse ? (
        <p className="text-muted-foreground text-sm" aria-live="polite">
          {t.humanInput.answeredValue(answeredResponse.value)}
        </p>
      ) : (
        <span />
      )}
      <Button
        className="min-w-24"
        disabled={isDisabled || filesBlocked}
        type="submit"
        variant="secondary"
      >
        {pending ? <Loader2Icon className="size-4 animate-spin" /> : null}
        {t.humanInput.submit}
      </Button>
    </div>
  );

  return (
    <section
      aria-labelledby={titleId}
      className="border-border bg-card/70 text-card-foreground rounded-lg border p-4 shadow-xs"
      data-testid="human-input-card"
    >
      <div className="flex items-start gap-3">
        <div className="bg-primary/10 text-primary mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md">
          <MessageCircleQuestionMarkIcon className="size-4" />
        </div>
        <div className="min-w-0 flex-1 space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 space-y-1">
              <h2 id={titleId} className="text-sm leading-5 font-medium">
                {request.title ?? t.toolCalls.needYourHelp}
              </h2>
              {request.context ? (
                <div className="text-muted-foreground text-sm leading-6">
                  <MarkdownContent
                    content={request.context}
                    isLoading={false}
                    components={markdownComponents}
                  />
                </div>
              ) : null}
            </div>
            {statusLabel ? (
              <Badge
                className={cn(
                  "h-6 rounded-md px-2",
                  pending && "gap-1.5",
                  answeredResponse &&
                    "border-primary/20 bg-primary/10 text-primary",
                )}
                variant={answeredResponse ? "outline" : "secondary"}
              >
                {pending ? (
                  <Loader2Icon className="size-3 animate-spin" />
                ) : null}
                {answeredResponse ? (
                  <CheckCircle2Icon className="size-3" />
                ) : null}
                {statusLabel}
              </Badge>
            ) : null}
          </div>

          <div className="text-foreground text-sm leading-6">
            <MarkdownContent
              content={request.question}
              isLoading={false}
              components={markdownComponents}
            />
          </div>

          {isForm ? (
            <form className="space-y-4" onSubmit={handleFormSubmit}>
              {fields.map((field, index) => {
                const controlId = `${formFieldIdBase}-${index}`;
                const labelId = `${controlId}-label`;
                const fieldValue = readHumanInputFormValue(
                  formValues,
                  field.name,
                );
                const invalid = invalidFieldNames.has(field.name);

                if (field.type === "checkbox") {
                  const checked = fieldValue === true;
                  // Native checkbox: real role/checked semantics for assistive
                  // technology instead of an aria-pressed button. No HTML
                  // `required` attribute — native constraint validation would
                  // intercept the form's custom submit handling.
                  return (
                    <label
                      key={field.name}
                      className="flex w-fit cursor-pointer items-center gap-2 text-sm leading-5"
                      htmlFor={controlId}
                    >
                      <input
                        id={controlId}
                        checked={checked}
                        className="accent-primary size-4"
                        disabled={isDisabled}
                        type="checkbox"
                        aria-required={field.required || undefined}
                        aria-invalid={invalid || undefined}
                        aria-describedby={invalid ? formErrorId : undefined}
                        onChange={(event) =>
                          handleFormValueChange(
                            field.name,
                            event.target.checked,
                          )
                        }
                      />
                      {field.label}
                      {field.required ? (
                        <>
                          <span className="text-destructive" aria-hidden>
                            *
                          </span>
                          <span className="sr-only">
                            {t.humanInput.requiredA11yLabel}
                          </span>
                        </>
                      ) : null}
                    </label>
                  );
                }

                return (
                  <div key={field.name} className="space-y-1.5">
                    <label
                      className="text-sm leading-5 font-medium"
                      htmlFor={controlId}
                      id={labelId}
                    >
                      {field.label}
                      {field.required ? (
                        <>
                          <span className="text-destructive ml-0.5" aria-hidden>
                            *
                          </span>
                          <span className="sr-only">
                            {t.humanInput.requiredA11yLabel}
                          </span>
                        </>
                      ) : null}
                    </label>
                    {field.type === "file" ? (
                      canUpload && threadId ? (
                        <ClarificationFileInput
                          controlId={controlId}
                          field={field}
                          requestId={request.request_id}
                          threadId={threadId}
                          disabled={isDisabled}
                          selection={selections[field.name]}
                          onChange={(selection) =>
                            setSelections((previous) => ({
                              ...previous,
                              [field.name]: selection,
                            }))
                          }
                        />
                      ) : (
                        <p className="text-muted-foreground text-sm">
                          {t.humanInput.fileUnavailable}
                        </p>
                      )
                    ) : (
                      <FormFieldInput
                        controlId={controlId}
                        disabled={isDisabled}
                        errorId={formErrorId}
                        field={field}
                        invalid={invalid}
                        labelId={labelId}
                        selectPlaceholder={t.humanInput.selectPlaceholder}
                        value={fieldValue}
                        onChange={(value) =>
                          handleFormValueChange(field.name, value)
                        }
                      />
                    )}
                  </div>
                );
              })}
              {submitFooter}
            </form>
          ) : null}

          {!isForm && options.length > 0 ? (
            <div className="grid gap-2">
              {options.map((option) => (
                <Button
                  key={option.id}
                  className="min-h-11 w-full justify-start rounded-md px-3 py-2 text-left leading-5 whitespace-normal"
                  disabled={isDisabled}
                  type="button"
                  variant="outline"
                  onClick={() => handleOptionClick(option)}
                >
                  <span className="min-w-0 wrap-break-word whitespace-pre-wrap">
                    {option.label}
                  </span>
                </Button>
              ))}
            </div>
          ) : null}

          {allowText ? (
            <form className="space-y-2" onSubmit={handleTextSubmit}>
              <label className="sr-only" htmlFor={textInputId}>
                {t.humanInput.otherLabel}
              </label>
              <Textarea
                id={textInputId}
                aria-invalid={Boolean(error)}
                aria-describedby={error ? `${textInputId}-error` : undefined}
                className="min-h-20 resize-y text-sm"
                disabled={isDisabled}
                placeholder={t.humanInput.otherPlaceholder}
                value={text}
                onChange={(event) => {
                  setText(event.target.value);
                  if (error) {
                    setError("");
                  }
                }}
                onCompositionEnd={() => setIsComposing(false)}
                onCompositionStart={() => setIsComposing(true)}
                onKeyDown={handleTextKeyDown}
              />
              <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
                {error ? (
                  <p
                    className="text-destructive text-sm"
                    id={`${textInputId}-error`}
                  >
                    {error}
                  </p>
                ) : answeredResponse ? (
                  <p
                    className="text-muted-foreground text-sm"
                    aria-live="polite"
                  >
                    {t.humanInput.answeredValue(answeredResponse.value)}
                  </p>
                ) : (
                  <span />
                )}
                <Button
                  className="min-w-24"
                  disabled={isDisabled}
                  type="submit"
                  variant="secondary"
                >
                  {pending ? (
                    <Loader2Icon className="size-4 animate-spin" />
                  ) : null}
                  {t.humanInput.submit}
                </Button>
              </div>
            </form>
          ) : null}

          {!allowText && !isForm && answeredResponse ? (
            <p className="text-muted-foreground text-sm" aria-live="polite">
              {t.humanInput.answeredValue(answeredResponse.value)}
            </p>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function isReplacement(
  value: unknown,
): value is { old_str: string; new_str: string } {
  return (
    typeof value === "object" &&
    value !== null &&
    "old_str" in value &&
    typeof value.old_str === "string" &&
    "new_str" in value &&
    typeof value.new_str === "string"
  );
}

function approvalReplacements(args: Record<string, unknown>) {
  if (!("edits" in args)) return isReplacement(args) ? [args] : [];
  if (
    "old_str" in args ||
    "new_str" in args ||
    "replace_all" in args ||
    !Array.isArray(args.edits)
  ) {
    return [];
  }
  const edits: unknown[] = args.edits;
  return edits.every(isReplacement) &&
    edits.every((edit) => edit.old_str !== "")
    ? edits
    : [];
}

export function ToolApprovalCard({
  request,
  disabled = false,
  onSubmit,
}: {
  request: HitlApprovalRequest;
  disabled?: boolean;
  onSubmit?: (
    request: HitlApprovalRequest,
    responses: HitlApprovalResponse[],
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
}) {
  const { t } = useI18n();
  const copy = t.humanInput.approval;
  const titleId = useId();
  const reasonId = useId();
  const [decisionState, setDecisionState] = useState<{
    requestId: string;
    values: Record<string, HitlApprovalDecision | undefined>;
  }>({ requestId: request.request_id, values: {} });
  const [rejectionReason, setRejectionReason] = useState("");
  const [argumentState, setArgumentState] = useState<{
    requestId: string;
    values: Record<string, string>;
  }>({ requestId: request.request_id, values: {} });
  const [submitting, setSubmitting] = useState(false);
  const [answeredRequestId, setAnsweredRequestId] = useState<string | null>(
    null,
  );
  const [error, setError] = useState("");
  const decisions =
    decisionState.requestId === request.request_id ? decisionState.values : {};
  const answered = answeredRequestId === request.request_id;
  const readOnly = !onSubmit;
  const isDisabled = disabled || submitting || answered || readOnly;
  const allowApprove = request.allowed_decisions.includes("approve");
  const allowReject = request.allowed_decisions.includes("reject");
  const argumentTexts =
    argumentState.requestId === request.request_id ? argumentState.values : {};
  const editedArguments: Record<string, Record<string, unknown> | undefined> =
    {};
  for (const action of request.actions) {
    if (decisions[action.tool_call_id] !== "edit") continue;
    try {
      const parsed: unknown = JSON.parse(
        argumentTexts[action.tool_call_id] ?? JSON.stringify(action.args ?? {}),
      );
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed))
        editedArguments[action.tool_call_id] = parsed as Record<
          string,
          unknown
        >;
    } catch {
      /* An invalid edit keeps Submit disabled. */
    }
  }
  const responses = createHitlApprovalResponses(
    request,
    decisions,
    rejectionReason,
    editedArguments,
  );

  const submitBatch = async (batch: HitlApprovalResponse[] | null) => {
    if (isDisabled || !onSubmit || batch?.length !== request.actions.length) {
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      const result = await onSubmit(request, batch);
      if (result === false) {
        setError(copy.submitFailed);
      } else {
        setAnsweredRequestId(request.request_id);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setSubmitting(false);
    }
  };

  const setDecision = (toolCallId: string, decision: HitlApprovalDecision) => {
    setDecisionState((current) => ({
      requestId: request.request_id,
      values: {
        ...(current.requestId === request.request_id ? current.values : {}),
        [toolCallId]: decision,
      },
    }));
  };

  const submitAll = (decision: HitlApprovalDecision) =>
    submitBatch(
      createHitlApprovalResponses(
        request,
        Object.fromEntries(
          request.actions.map((action) => [action.tool_call_id, decision]),
        ),
        rejectionReason,
      ),
    );

  if (request.legacyToolCallIds) {
    return (
      <section
        aria-labelledby={titleId}
        className="border-border bg-card/70 text-card-foreground space-y-3 rounded-lg border p-4 shadow-xs"
        data-testid="tool-approval-card"
      >
        <h2 id={titleId} className="text-sm font-medium">
          {copy.title}
        </h2>
        <p className="text-muted-foreground text-sm">{copy.legacyRecovery}</p>
        <ul className="list-inside list-disc text-sm">
          {request.actions.map((action) => (
            <li key={action.tool_call_id}>{action.tool_name}</li>
          ))}
        </ul>
        {error ? (
          <p role="alert" className="text-destructive text-sm">
            {error}
          </p>
        ) : null}
        <Button
          disabled={isDisabled}
          onClick={() => void submitAll("reject")}
          type="button"
          variant="outline"
        >
          {copy.rejectAll}
        </Button>
      </section>
    );
  }
  return (
    <section
      aria-labelledby={titleId}
      className="border-border bg-card/70 text-card-foreground rounded-lg border p-4 shadow-xs"
      data-testid="tool-approval-card"
    >
      <div className="flex items-start gap-3">
        <div className="bg-primary/10 text-primary mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md">
          <ShieldCheckIcon className="size-4" />
        </div>
        <div className="min-w-0 flex-1 space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="space-y-1">
              <h2 id={titleId} className="text-sm leading-5 font-medium">
                {copy.title}
              </h2>
              <p className="text-muted-foreground text-sm leading-6">
                {copy.description}
              </p>
              {request.transport === "live" ? (
                <p className="text-muted-foreground text-xs">
                  {copy.childApproval}
                </p>
              ) : null}
            </div>
            {answered || submitting || readOnly ? (
              <Badge variant={answered ? "outline" : "secondary"}>
                {submitting ? (
                  <Loader2Icon className="size-3 animate-spin" />
                ) : null}
                {answered ? <CheckCircle2Icon className="size-3" /> : null}
                {answered
                  ? t.humanInput.answered
                  : submitting
                    ? t.humanInput.pending
                    : t.humanInput.readOnly}
              </Badge>
            ) : null}
          </div>

          <div className="space-y-3">
            {request.actions.map((action) => {
              const args =
                action.args ?? parseApprovalArgsSummary(action.args_summary);
              const replacements =
                action.tool_name === "str_replace"
                  ? approvalReplacements(args)
                  : [];
              return (
                <div
                  className="border-border/70 rounded-md border p-3"
                  data-testid={`approval-action-${action.tool_call_id}`}
                  key={action.tool_call_id}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-mono text-sm font-medium">
                      {action.tool_name}
                    </span>
                    <div
                      className="flex flex-wrap gap-1"
                      aria-label={action.tool_name}
                    >
                      {action.grant_allowed &&
                      request.allowed_decisions.includes("approve_thread") ? (
                        <Button
                          type="button"
                          size="sm"
                          variant={
                            decisions[action.tool_call_id] === "approve_thread"
                              ? "secondary"
                              : "outline"
                          }
                          disabled={isDisabled}
                          aria-pressed={
                            decisions[action.tool_call_id] === "approve_thread"
                          }
                          onClick={() =>
                            setDecision(action.tool_call_id, "approve_thread")
                          }
                        >
                          {copy.approveThread}
                        </Button>
                      ) : null}
                      {action.args &&
                      request.allowed_decisions.includes("edit") ? (
                        <Button
                          type="button"
                          size="sm"
                          variant={
                            decisions[action.tool_call_id] === "edit"
                              ? "secondary"
                              : "outline"
                          }
                          disabled={isDisabled}
                          aria-pressed={
                            decisions[action.tool_call_id] === "edit"
                          }
                          onClick={() =>
                            setDecision(action.tool_call_id, "edit")
                          }
                        >
                          {copy.editArguments}
                        </Button>
                      ) : null}
                      {allowApprove ? (
                        <Button
                          aria-pressed={
                            decisions[action.tool_call_id] === "approve"
                          }
                          disabled={isDisabled}
                          onClick={() =>
                            setDecision(action.tool_call_id, "approve")
                          }
                          size="sm"
                          type="button"
                          variant={
                            decisions[action.tool_call_id] === "approve"
                              ? "secondary"
                              : "outline"
                          }
                        >
                          <CheckIcon className="size-3.5" />
                          {copy.approve}
                        </Button>
                      ) : null}
                      {allowReject ? (
                        <Button
                          aria-pressed={
                            decisions[action.tool_call_id] === "reject"
                          }
                          disabled={isDisabled}
                          onClick={() =>
                            setDecision(action.tool_call_id, "reject")
                          }
                          size="sm"
                          type="button"
                          variant={
                            decisions[action.tool_call_id] === "reject"
                              ? "secondary"
                              : "outline"
                          }
                        >
                          <XIcon className="size-3.5" />
                          {copy.reject}
                        </Button>
                      ) : null}
                    </div>
                  </div>
                  <ToolCallDetails
                    args={args}
                    callId={action.tool_call_id}
                    name={action.tool_name}
                    pendingResultLabel={copy.waiting}
                  >
                    {replacements.length > 0 ? (
                      <div className="grid gap-2">
                        {replacements.map(({ old_str, new_str }, index) => (
                          <div
                            className="grid gap-2"
                            data-testid="approval-diff"
                            key={index}
                          >
                            <pre className="bg-destructive/10 max-h-64 overflow-auto rounded p-2 font-mono text-xs whitespace-pre-wrap">
                              {old_str
                                .split("\n")
                                .map((line) => `- ${line}`)
                                .join("\n")}
                            </pre>
                            <pre className="bg-primary/10 max-h-64 overflow-auto rounded p-2 font-mono text-xs whitespace-pre-wrap">
                              {new_str
                                .split("\n")
                                .map((line) => `+ ${line}`)
                                .join("\n")}
                            </pre>
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </ToolCallDetails>
                  {action.reason ? (
                    <p className="text-muted-foreground mt-2 text-sm">
                      {action.reason}
                    </p>
                  ) : null}
                  {action.args ? (
                    <details className="mt-2 text-xs">
                      <summary>{copy.fullArguments}</summary>
                      <pre className="max-h-80 overflow-auto whitespace-pre-wrap">
                        {JSON.stringify(action.args, null, 2)}
                      </pre>
                    </details>
                  ) : null}
                  {decisions[action.tool_call_id] === "approve_thread" ? (
                    <p className="text-muted-foreground mt-2 text-xs">
                      {copy.grantScope}
                    </p>
                  ) : null}
                  {decisions[action.tool_call_id] === "edit" ? (
                    <div className="mt-2 space-y-2">
                      <Textarea
                        aria-label={copy.editArguments + " " + action.tool_name}
                        className="min-h-40 font-mono text-xs"
                        disabled={isDisabled}
                        value={
                          argumentTexts[action.tool_call_id] ??
                          JSON.stringify(action.args ?? {}, null, 2)
                        }
                        onChange={(event) =>
                          setArgumentState({
                            requestId: request.request_id,
                            values: {
                              ...argumentTexts,
                              [action.tool_call_id]: event.target.value,
                            },
                          })
                        }
                      />
                      {!editedArguments[action.tool_call_id] ? (
                        <p role="alert" className="text-destructive text-xs">
                          {copy.invalidArguments}
                        </p>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>

          {allowReject ? (
            <div className="space-y-1.5">
              <label className="text-sm font-medium" htmlFor={reasonId}>
                {copy.reasonLabel}
              </label>
              <Textarea
                className="min-h-20 resize-y text-sm"
                disabled={isDisabled}
                id={reasonId}
                maxLength={2000}
                placeholder={copy.reasonPlaceholder}
                value={rejectionReason}
                onChange={(event) => setRejectionReason(event.target.value)}
              />
            </div>
          ) : null}

          {error ? (
            <p className="text-destructive text-sm" role="alert">
              {error}
            </p>
          ) : null}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {allowReject ? (
              <Button
                disabled={isDisabled}
                onClick={() => void submitAll("reject")}
                type="button"
                variant="outline"
              >
                {copy.rejectAll}
              </Button>
            ) : null}
            {allowApprove ? (
              <Button
                disabled={
                  isDisabled || Object.values(decisions).includes("edit")
                }
                onClick={() => void submitAll("approve")}
                type="button"
                variant="secondary"
              >
                {copy.approveAll}
              </Button>
            ) : null}
            <Button
              disabled={isDisabled || responses === null}
              onClick={() => void submitBatch(responses)}
              type="button"
            >
              {submitting ? (
                <Loader2Icon className="size-4 animate-spin" />
              ) : null}
              {copy.submitDecisions}
            </Button>
          </div>
        </div>
      </div>
    </section>
  );
}

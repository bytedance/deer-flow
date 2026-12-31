import { Trash2 } from "lucide-react";
import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useI18n } from "@/core/i18n/hooks";
import {
  type PendingProjectRuleChange,
  type ProjectRule,
  type useProjectMemoryAction,
} from "@/core/projects/memory";

export function ProjectRuleReview({
  proposal,
  action,
  editable,
  disabled,
  onError,
}: {
  proposal: PendingProjectRuleChange;
  action: ReturnType<typeof useProjectMemoryAction>;
  editable: boolean;
  disabled: boolean;
  onError: () => void;
}) {
  const { t } = useI18n();
  const copy = t.projects.ruleTracking;
  const id = useId();
  const [effectiveOn, setEffectiveOn] = useState(proposal.effective_on ?? "");
  const [replacement, setReplacement] = useState(proposal.suggested_text ?? "");
  const today = new Date().toISOString().slice(0, 10);
  const canConfirm = !!effectiveOn && effectiveOn <= today && !disabled;
  const successorText = replacement.trim();
  const verbatim =
    successorText.length > 0 &&
    Array.from(successorText).length <= 300 &&
    proposal.source_quote.includes(successorText);

  function confirm(replace: boolean) {
    action.mutate(
      {
        kind: "confirm",
        proposal,
        effectiveOn,
        ...(replace ? { successorText } : {}),
      },
      { onError },
    );
  }

  return (
    <li className="space-y-3 p-4">
      <div className="@container">
        <div className="grid @lg:grid-cols-2">
          <div className="min-w-0 space-y-1 pb-3 @lg:pe-4 @lg:pb-0">
            <h4 className="text-muted-foreground text-sm font-medium">
              {copy.current}
            </h4>
            <p className="text-sm wrap-break-word whitespace-pre-wrap">
              {proposal.old_content}
            </p>
          </div>
          <div className="border-border min-w-0 space-y-1 border-t pt-3 @lg:border-s @lg:border-t-0 @lg:ps-4 @lg:pt-0">
            <h4 className="text-muted-foreground text-sm font-medium">
              {copy.quote}
            </h4>
            <blockquote className="text-sm wrap-break-word whitespace-pre-wrap">
              {proposal.source_quote}
            </blockquote>
          </div>
        </div>
      </div>
      {!editable && proposal.effective_on && (
        <p className="text-sm">
          {copy.effectiveDate}{" "}
          <time dateTime={proposal.effective_on}>{proposal.effective_on}</time>
        </p>
      )}
      {editable && (
        <>
          <div className="space-y-1">
            <label
              htmlFor={`${id}-effective-on`}
              className="block text-sm font-medium"
            >
              {copy.effectiveDate}
            </label>
            <Input
              id={`${id}-effective-on`}
              type="date"
              max={today}
              className="w-auto"
              value={effectiveOn}
              disabled={disabled}
              onChange={(event) => setEffectiveOn(event.target.value)}
            />
          </div>
          <div className="space-y-1">
            <label
              htmlFor={`${id}-replacement`}
              className="block text-sm font-medium"
            >
              {copy.replacement}
            </label>
            <Textarea
              id={`${id}-replacement`}
              value={replacement}
              aria-describedby={`${id}-replacement-hint`}
              aria-invalid={successorText.length > 0 && !verbatim}
              disabled={disabled}
              onChange={(event) => setReplacement(event.target.value)}
            />
            <p
              id={`${id}-replacement-hint`}
              className="text-muted-foreground text-sm"
            >
              {copy.replacementHint}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              size="sm"
              disabled={!canConfirm || !verbatim}
              onClick={() => confirm(true)}
            >
              {copy.replace}
            </Button>
            <Button
              variant="outline"
              size="sm"
              disabled={!canConfirm}
              onClick={() => confirm(false)}
            >
              {copy.withdraw}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              disabled={disabled}
              onClick={() =>
                action.mutate(
                  { kind: "ignore", proposalId: proposal.id },
                  { onError },
                )
              }
            >
              {copy.ignore}
            </Button>
          </div>
        </>
      )}
    </li>
  );
}

export function TrackedProjectRule({
  rule,
  disabled,
  onDelete,
}: {
  rule: ProjectRule;
  disabled: boolean;
  onDelete?: (onSuccess: () => void) => void;
}) {
  const { t } = useI18n();
  const copy = t.projects.ruleTracking;
  const [confirming, setConfirming] = useState(false);
  return (
    <li className="space-y-1 p-4">
      <div className="flex items-start justify-between gap-3">
        <p className="min-w-0 text-sm wrap-break-word whitespace-pre-wrap">
          {rule.content ?? copy.unavailable}
        </p>
        {onDelete && (
          <Dialog open={confirming} onOpenChange={setConfirming}>
            <DialogTrigger asChild>
              <Button
                variant="ghost"
                size="icon-sm"
                disabled={disabled}
                aria-label={copy.deleteLabel(rule.content)}
              >
                <Trash2 className="size-3.5" />
              </Button>
            </DialogTrigger>
            <DialogContent>
              <DialogHeader>
                <DialogTitle>{copy.deleteTitle}</DialogTitle>
                <DialogDescription>{copy.deleteDescription}</DialogDescription>
              </DialogHeader>
              {rule.content && (
                <blockquote className="border-s-2 ps-3 text-sm wrap-break-word whitespace-pre-wrap">
                  {rule.content}
                </blockquote>
              )}
              <DialogFooter>
                <Button variant="outline" onClick={() => setConfirming(false)}>
                  {t.common.cancel}
                </Button>
                <Button
                  variant="destructive"
                  disabled={disabled}
                  onClick={() => onDelete(() => setConfirming(false))}
                >
                  {copy.delete}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        )}
      </div>
      <dl className="text-muted-foreground flex flex-wrap gap-x-4 gap-y-1 text-sm">
        <div>
          <dt className="sr-only">{copy.history}</dt>
          <dd>{copy[rule.state]}</dd>
        </div>
        {rule.effective_on && (
          <div className="flex gap-1">
            <dt>{copy.effectiveDate}</dt>
            <dd>
              <time dateTime={rule.effective_on}>{rule.effective_on}</time>
            </dd>
          </div>
        )}
        {rule.retired_on && (
          <div className="flex gap-1">
            <dt>{copy.retirementDate}</dt>
            <dd>
              <time dateTime={rule.retired_on}>{rule.retired_on}</time>
            </dd>
          </div>
        )}
      </dl>
    </li>
  );
}

/**
 * Regex matching known suggestion template placeholders.
 *
 * These are the exact placeholder tokens used in suggestion prompt templates
 * defined in the i18n locale files (e.g., zh-CN.ts, en-US.ts).
 *
 * Update this pattern whenever new placeholder tokens are added to templates.
 */
export const SUGGESTION_TEMPLATE_PLACEHOLDER_PATTERN =
  /\[(?:主题|来源|topic|source)\]/i;

type TextRange = { start: number; end: number };
type DraftEdit = TextRange & { delta: number };

export type SuggestionTemplatePlaceholder = TextRange & { text: string };

export function readSuggestionTemplatePlaceholder(
  value: unknown,
  draft: string,
): SuggestionTemplatePlaceholder | undefined {
  if (!value || typeof value !== "object") return;
  const { start, end, text } = value as Partial<SuggestionTemplatePlaceholder>;
  if (
    typeof start !== "number" ||
    !Number.isInteger(start) ||
    start < 0 ||
    typeof text !== "string" ||
    end !== start + text.length ||
    draft.slice(start, end) !== text ||
    SUGGESTION_TEMPLATE_PLACEHOLDER_PATTERN.exec(text)?.[0] !== text
  ) {
    return;
  }
  return { start, end, text };
}

function suggestionDraftEdit(
  before: string,
  after: string,
  selection?: TextRange,
): DraftEdit | undefined {
  const delta = after.length - before.length;
  const sameText = before === after;
  // The selection identifies the actual occurrence when an edit inserts or
  // removes text identical to the placeholder beside it.
  if (
    selection &&
    (!sameText || selection.start !== selection.end) &&
    selection.end + delta >= selection.start &&
    before.slice(0, selection.start) === after.slice(0, selection.start) &&
    before.slice(selection.end) === after.slice(selection.end + delta)
  ) {
    return { ...selection, delta };
  }
  if (sameText) return;
  let start = 0;
  let end = before.length;
  while (
    start < Math.min(before.length, after.length) &&
    before[start] === after[start]
  ) {
    start++;
  }
  while (
    end > start &&
    end + delta > start &&
    before[end - 1] === after[end + delta - 1]
  ) {
    end--;
  }
  return { start, end, delta };
}

function offsetSuggestionTemplatePlaceholder(
  placeholder: SuggestionTemplatePlaceholder,
  offset: number,
): SuggestionTemplatePlaceholder {
  return offset
    ? {
        ...placeholder,
        start: placeholder.start + offset,
        end: placeholder.end + offset,
      }
    : placeholder;
}

function moveSuggestionTemplatePlaceholderThroughEdit(
  placeholder: SuggestionTemplatePlaceholder | undefined,
  edit: DraftEdit,
  draft: string,
): SuggestionTemplatePlaceholder | undefined {
  if (!placeholder) return;

  // A whole-field edit replaces the placeholder. A partial edit can keep it
  // at an edge outside the selection, provided the full field still matches.
  const keepsStart = edit.start > placeholder.start;
  const keepsEnd = edit.end < placeholder.end;
  if (!keepsStart && !keepsEnd) return;
  if (keepsStart && keepsEnd && edit.delta !== 0) return;

  const moved = offsetSuggestionTemplatePlaceholder(
    placeholder,
    keepsStart ? 0 : edit.delta,
  );
  if (draft.slice(moved.start, moved.end) === moved.text) return moved;
}

export function moveSuggestionTemplatePlaceholder(
  placeholder: SuggestionTemplatePlaceholder,
  before: string,
  after: string,
  selection?: TextRange,
): SuggestionTemplatePlaceholder | undefined {
  const edit = suggestionDraftEdit(before, after, selection);
  return edit
    ? moveSuggestionTemplatePlaceholderThroughEdit(placeholder, edit, after)
    : placeholder;
}

/** Moves a marker through disjoint edits measured in the same original text. */
export function moveSuggestionTemplatePlaceholderThroughEdits(
  placeholder: SuggestionTemplatePlaceholder | undefined,
  edits: readonly DraftEdit[],
): SuggestionTemplatePlaceholder | undefined {
  if (!placeholder) return;

  let offset = 0;
  for (const { start, end, delta } of edits) {
    if (end <= placeholder.start) offset += delta;
    else if (start < placeholder.end) return;
  }
  return offsetSuggestionTemplatePlaceholder(placeholder, offset);
}

type SuggestionTemplateEdit = {
  start: number;
  removed: string;
  inserted: string;
  before: SuggestionTemplatePlaceholder | undefined;
  after: SuggestionTemplatePlaceholder | undefined;
  partialEdit:
    | (DraftEdit & { placeholder: SuggestionTemplatePlaceholder })
    | undefined;
};

/** Tracks field provenance alongside the browser's native edit history. */
export class SuggestionTemplateEditHistory {
  private edits: SuggestionTemplateEdit[] = [];
  private position = 0;

  constructor(public draft: string) {}

  record(
    text: string,
    before: SuggestionTemplatePlaceholder | undefined,
    selection?: TextRange,
  ) {
    const edit = suggestionDraftEdit(this.draft, text, selection);
    if (!edit) return before;
    let after = moveSuggestionTemplatePlaceholderThroughEdit(
      before,
      edit,
      text,
    );
    let partialEdit: SuggestionTemplateEdit["partialEdit"];
    if (before && !after) {
      const overlaps = edit.start < before.end && edit.end > before.start;
      if (overlaps && (edit.start > before.start || edit.end < before.end)) {
        partialEdit = { ...edit, placeholder: before };
      }
    } else if (!before) {
      // Only consecutive edits inside the replacement can restore the field.
      // Its original range stays fixed. The accumulated delta gives the end
      // of the replacement in the current draft.
      const previous = this.edits[this.position - 1]?.partialEdit;
      if (
        previous &&
        edit.start >= previous.start &&
        edit.end <= previous.end + previous.delta
      ) {
        const combined = { ...previous, delta: previous.delta + edit.delta };
        after = moveSuggestionTemplatePlaceholderThroughEdit(
          combined.placeholder,
          combined,
          text,
        );
        if (!after) partialEdit = combined;
      }
    }
    this.edits.length = this.position;
    this.edits.push({
      start: edit.start,
      removed: this.draft.slice(edit.start, edit.end),
      inserted: text.slice(edit.start, edit.end + edit.delta),
      before,
      after,
      partialEdit,
    });
    this.position++;
    this.draft = text;
    return after;
  }

  restore(text: string, undo: boolean, selection?: TextRange) {
    let position = this.position;
    let draft = this.draft;
    // One native undo or redo can span multiple input events. Replay their
    // changes in order to reach the value the browser actually restored.
    for (;;) {
      const edit = this.edits[undo ? position - 1 : position];
      if (!edit) return;
      position += undo ? -1 : 1;
      const { start } = edit;
      const [removed, inserted] = undo
        ? [edit.inserted, edit.removed]
        : [edit.removed, edit.inserted];
      draft =
        draft.slice(0, start) + inserted + draft.slice(start + removed.length);
      if (draft !== text) continue;
      if (this.draft === text && removed === inserted) {
        const end = start + inserted.length;
        if (selection?.start !== (undo ? start : end) || selection.end !== end)
          return;
      }
      this.position = position;
      this.draft = text;
      return { placeholder: undo ? edit.before : edit.after };
    }
  }
}

/**
 * Locates the placeholder in a suggestion template at insertion time.
 *
 * Returns the start/end character indices of the placeholder if found,
 * or `null` if the text contains no known placeholder tokens.
 */
export function findSuggestionTemplatePlaceholder(
  text: string,
): { start: number; end: number } | null {
  const match = SUGGESTION_TEMPLATE_PLACEHOLDER_PATTERN.exec(text);
  if (!match) {
    return null;
  }

  return {
    start: match.index,
    end: match.index + match[0].length,
  };
}

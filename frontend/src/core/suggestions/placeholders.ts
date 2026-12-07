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
  selectionBefore: TextRange | undefined;
  selectionAfter: TextRange | undefined;
  partialEdit:
    | (DraftEdit & { placeholder: SuggestionTemplatePlaceholder })
    | undefined;
};

type SuggestionTemplateInput = {
  inputType?: string;
  selectionBefore?: TextRange;
  selectionAfter?: TextRange;
};

/** Tracks field provenance alongside the browser's native edit history. */
export class SuggestionTemplateEditHistory {
  private edits: SuggestionTemplateEdit[] = [];
  private position = 0;
  private draggedField:
    | { text: string; placeholder: SuggestionTemplatePlaceholder }
    | undefined;

  constructor(public draft: string) {}

  endDrag() {
    this.draggedField = undefined;
  }

  record(
    text: string,
    before: SuggestionTemplatePlaceholder | undefined,
    {
      inputType,
      selectionBefore,
      selectionAfter,
    }: SuggestionTemplateInput = {},
  ) {
    const drop = inputType === "insertFromDrop" ? this.draggedField : undefined;
    this.endDrag();
    const delta = text.length - this.draft.length;
    let selection = selectionBefore;
    if (selectionAfter && drop && delta >= drop.text.length) {
      // Use the browser's drop position when the same text occurs nearby.
      const end = selectionAfter.end;
      const start = end - delta;
      if (start >= 0 && text.slice(start, end).trim() === drop.text) {
        selection = { start, end: start };
      }
    } else if (delta < 0 && selection && selection.start === selection.end) {
      const caret = selectionAfter?.start;
      if (caret !== undefined && caret === selectionAfter?.end) {
        selection = { start: caret, end: caret - delta };
      }
    }
    const edit = suggestionDraftEdit(this.draft, text, selection);
    if (!edit) return before;
    const removed = this.draft.slice(edit.start, edit.end);
    const inserted = text.slice(edit.start, edit.end + edit.delta);
    let after = moveSuggestionTemplatePlaceholderThroughEdit(
      before,
      edit,
      text,
    );
    let partialEdit: SuggestionTemplateEdit["partialEdit"];
    if (drop?.text === inserted.trim()) {
      const start = edit.start + inserted.length - inserted.trimStart().length;
      after = offsetSuggestionTemplatePlaceholder(drop.placeholder, start);
    } else if (
      inputType === "deleteByDrag" &&
      before &&
      !inserted &&
      edit.start <= before.start &&
      edit.end >= before.end
    ) {
      // Smart drag editing can remove spacing that is absent from the drop.
      const start = edit.start + removed.length - removed.trimStart().length;
      this.draggedField = {
        text: removed.trim(),
        placeholder: offsetSuggestionTemplatePlaceholder(before, -start),
      };
    } else if (before && !after) {
      const overlaps = edit.start < before.end && edit.end > before.start;
      if (overlaps && (edit.start > before.start || edit.end < before.end)) {
        partialEdit = { ...edit, placeholder: before };
      }
    } else if (!before) {
      // A consecutive edit can extend the replacement at either edge. Convert
      // its end back to the original draft before combining the ranges.
      const previous = this.edits[this.position - 1]?.partialEdit;
      if (
        previous &&
        edit.end >= previous.start &&
        edit.start <= previous.end + previous.delta
      ) {
        const start = Math.min(previous.start, edit.start);
        const end = Math.max(previous.end, edit.end - previous.delta);
        const { placeholder } = previous;
        if (start > placeholder.start || end < placeholder.end) {
          partialEdit = {
            start,
            end,
            delta: previous.delta + edit.delta,
            placeholder,
          };
          after = moveSuggestionTemplatePlaceholderThroughEdit(
            placeholder,
            partialEdit,
            text,
          );
        }
      }
    }
    this.edits.length = this.position;
    this.edits.push({
      start: edit.start,
      removed,
      inserted,
      before,
      after,
      selectionBefore,
      selectionAfter,
      partialEdit: after ? undefined : partialEdit,
    });
    this.position++;
    this.draft = text;
    return after;
  }

  restore(text: string, undo: boolean, selection?: TextRange) {
    this.endDrag();
    let position = this.position;
    let draft = this.draft;
    let match: number | undefined;
    // One native undo or redo can span multiple input events. Replay their
    // changes and use the selection to distinguish identical draft values.
    for (;;) {
      const edit = this.edits[undo ? position - 1 : position];
      if (!edit) break;
      position += undo ? -1 : 1;
      const { start } = edit;
      const [removed, inserted] = undo
        ? [edit.inserted, edit.removed]
        : [edit.removed, edit.inserted];
      draft =
        draft.slice(0, start) + inserted + draft.slice(start + removed.length);
      if (draft !== text) continue;
      const expected = undo ? edit.selectionBefore : edit.selectionAfter;
      if (
        selection &&
        selection.start === expected?.start &&
        selection.end === expected.end
      ) {
        match = position;
        break;
      }
      if (this.draft === text && removed === inserted) {
        const end = start + inserted.length;
        if (
          selection?.start !== (undo ? start : end) ||
          selection.end !== end
        ) {
          continue;
        }
      }
      match ??= position;
      if (!selection) break;
    }
    if (match === undefined) return;
    this.position = match;
    this.draft = text;
    return {
      placeholder: undo
        ? this.edits[match]!.before
        : this.edits[match - 1]!.after,
    };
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

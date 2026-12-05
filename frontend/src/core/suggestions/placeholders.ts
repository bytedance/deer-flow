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

export function moveSuggestionTemplatePlaceholder(
  placeholder: SuggestionTemplatePlaceholder,
  before: string,
  after: string,
  selection?: TextRange,
): SuggestionTemplatePlaceholder | undefined {
  if (before === after && (!selection || selection.start === selection.end)) {
    return placeholder;
  }
  const delta = after.length - before.length;
  let start = 0;
  let end = before.length;
  // The selection identifies the actual occurrence when an edit inserts or
  // removes text identical to the placeholder beside it.
  if (
    selection &&
    selection.end + delta >= selection.start &&
    before.slice(0, selection.start) === after.slice(0, selection.start) &&
    before.slice(selection.end) === after.slice(selection.end + delta)
  ) {
    ({ start, end } = selection);
  } else {
    if (before === after) return placeholder;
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
  }

  return moveSuggestionTemplatePlaceholderThroughEdits(placeholder, [
    { start, end, delta },
  ]);
}

/** Moves a marker through disjoint edits measured in the same original text. */
export function moveSuggestionTemplatePlaceholderThroughEdits(
  placeholder: SuggestionTemplatePlaceholder | undefined,
  edits: ReadonlyArray<TextRange & { delta: number }>,
): SuggestionTemplatePlaceholder | undefined {
  if (!placeholder) return;

  let offset = 0;
  for (const { start, end, delta } of edits) {
    if (end <= placeholder.start) offset += delta;
    else if (start < placeholder.end) return;
  }
  return offset
    ? {
        ...placeholder,
        start: placeholder.start + offset,
        end: placeholder.end + offset,
      }
    : placeholder;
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

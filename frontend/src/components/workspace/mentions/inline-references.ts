import type { ConversationReference } from "@/core/conversation-references";
import {
  extensionMentionId,
  parseExtensionMention,
} from "@/core/extensions/mentions";

export const MAX_EXPLICIT_SKILLS = 16;
export const REFERENCE_TRAILING_BREAK_ATTRIBUTE =
  "data-reference-trailing-break";

export type InlineReference = {
  kind: "skill" | "file" | "conversation" | "extension";
  id: string;
  label: string;
  start: number;
  end: number;
};

const pattern =
  /@\[([^\]]*)\]\(ref:(skill|file|conversation|extension):([^)]*)\)/g;

export function referenceToken(
  kind: InlineReference["kind"],
  id: string,
  label: string,
) {
  const encode = (value: string) =>
    encodeURIComponent(value).replace(
      /[!'()*]/g,
      (char) => `%${char.charCodeAt(0).toString(16)}`,
    );
  return `@[${encode(label)}](ref:${kind}:${encode(id)})`;
}

export function inlineReferences(text: string): InlineReference[] {
  const result: InlineReference[] = [];
  for (const match of text.matchAll(pattern)) {
    try {
      result.push({
        kind: match[2] as InlineReference["kind"],
        id: decodeURIComponent(match[3]!),
        label: decodeURIComponent(match[1]!),
        start: match.index,
        end: match.index + match[0].length,
      });
    } catch {
      /* Malformed pasted text remains ordinary text. */
    }
  }
  return result;
}

export function findUniqueTextOutsideReferences(draft: string, text: string) {
  if (!text) return;
  const references = inlineReferences(draft);
  let match: number | undefined;
  let start = draft.indexOf(text);
  while (start !== -1) {
    const end = start + text.length;
    if (!references.some((ref) => start < ref.end && end > ref.start)) {
      if (match !== undefined) return;
      match = start;
    }
    start = draft.indexOf(text, start + 1);
  }
  return match;
}

export function readableReferences(text: string) {
  let value = text;
  for (const reference of inlineReferences(text).reverse()) {
    value =
      value.slice(0, reference.start) +
      `@${reference.label}` +
      value.slice(reference.end);
  }
  return value;
}

/** Restore display labels in one pass so replacement tokens cannot match again. */
export function restoreReferenceLabels(original: string, rewritten: string) {
  const remaining = inlineReferences(original);
  if (!remaining.length) return rewritten;
  const labels = [...new Set(remaining.map((ref) => ref.label))]
    .sort((a, b) => b.length - a.length)
    .map((label) => label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  // Longest labels win; a short label cannot consume a longer word or slug.
  const pattern = new RegExp(
    `@(?:${labels.join("|")})(?![\\p{L}\\p{M}\\p{N}_-])`,
    "gu",
  );
  const restored = rewritten.replace(pattern, (label) => {
    const index = remaining.findIndex((ref) => `@${ref.label}` === label);
    if (index < 0) return label;
    const [ref] = remaining.splice(index, 1);
    return referenceToken(ref!.kind, ref!.id, ref!.label);
  });
  // A rewrite may omit a label; retain that explicit selection in draft order.
  return [
    ...remaining.map((ref) => referenceToken(ref.kind, ref.id, ref.label)),
    restored,
  ].join(" ");
}

export function readReferenceEditor(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? "";
  if (node instanceof HTMLElement) {
    if (node.dataset.reference) return node.dataset.reference;
    if (node.tagName === "BR") {
      return node.hasAttribute(REFERENCE_TRAILING_BREAK_ATTRIBUTE) ? "" : "\n";
    }
  }
  return Array.from(node.childNodes, readReferenceEditor).join("");
}

export function referenceCaret(root: HTMLElement): number | null {
  const selection = window.getSelection();
  return selection?.isCollapsed
    ? (referenceSelection(root, selection)?.start ?? null)
    : null;
}

export function referenceSelection(
  root: HTMLElement,
  selection = window.getSelection(),
) {
  if (!selection?.rangeCount) return;
  const range = selection.getRangeAt(0);
  if (!root.contains(range.commonAncestorContainer)) return;
  const before = range.cloneRange();
  before.selectNodeContents(root);
  before.setEnd(range.startContainer, range.startOffset);
  const start = readReferenceEditor(before.cloneContents()).length;
  return {
    start,
    end: range.collapsed
      ? start
      : start + readReferenceEditor(range.cloneContents()).length,
  };
}

/** Select the adjacent object so native deletion also retains browser undo. */
export function selectReferenceForDeletion(
  root: HTMLElement,
  key: "Backspace" | "Delete",
): boolean {
  const caret = referenceCaret(root);
  if (caret === null) return false;
  for (const token of root.querySelectorAll<HTMLElement>("[data-reference]")) {
    const before = document.createRange();
    before.selectNodeContents(root);
    before.setEndBefore(token);
    const start = readReferenceEditor(before.cloneContents()).length;
    const boundary =
      key === "Backspace" ? start + token.dataset.reference!.length : start;
    if (caret !== boundary) continue;
    const range = document.createRange();
    range.selectNode(token);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    return true;
  }
  return false;
}

function referencePositionAt(root: Node, offset: number): [Node, number] {
  for (const [index, node] of Array.from(root.childNodes).entries()) {
    const length = readReferenceEditor(node).length;
    if (offset > length) {
      offset -= length;
      continue;
    }
    if (node.nodeType === Node.TEXT_NODE) return [node, offset];
    if (
      node instanceof HTMLElement &&
      (node.dataset.reference || node.tagName === "BR")
    ) {
      return [root, offset === 0 ? index : index + 1];
    }
    return referencePositionAt(node, offset);
  }
  return [root, root.childNodes.length];
}

export function focusReferenceAt(
  root: HTMLElement,
  start: number,
  end = start,
) {
  root.focus();
  const range = document.createRange();
  range.setStart(...referencePositionAt(root, start));
  if (end === start) range.collapse(true);
  else range.setEnd(...referencePositionAt(root, end));
  const selection = window.getSelection();
  selection?.removeAllRanges();
  selection?.addRange(range);
}

export function renderReferenceEditor(root: HTMLElement, text: string) {
  if (readReferenceEditor(root) === text) return;
  const caret = referenceCaret(root);
  const fragment = document.createDocumentFragment();
  let end = 0;
  for (const ref of inlineReferences(text)) {
    fragment.append(document.createTextNode(text.slice(end, ref.start)));
    const token = document.createElement("span");
    token.contentEditable = "false";
    token.dataset.reference = text.slice(ref.start, ref.end);
    token.dataset.referenceKind = ref.kind;
    token.dataset.testid =
      ref.kind === "file"
        ? "project-attachment-chip"
        : ref.kind === "conversation"
          ? "conversation-reference-chip"
          : ref.kind === "extension"
            ? "extension-mention-chip"
            : "inline-skill-reference";
    token.className =
      "inline-flex items-baseline gap-1 align-baseline font-medium select-all " +
      (ref.kind === "skill"
        ? "text-blue-600 dark:text-blue-400"
        : ref.kind === "file"
          ? "text-rose-600 dark:text-rose-400"
          : ref.kind === "extension"
            ? "text-teal-600 dark:text-teal-400"
            : "text-violet-600 dark:text-violet-400");
    const icon = document.createElement("span");
    icon.setAttribute("aria-hidden", "true");
    icon.textContent =
      ref.kind === "skill"
        ? "✦"
        : ref.kind === "file"
          ? "▤"
          : ref.kind === "extension"
            ? "◈"
            : "◉";
    token.append(icon, document.createTextNode(ref.label));
    token.setAttribute("aria-label", `@${ref.label}`);
    fragment.append(token);
    end = ref.end;
  }
  fragment.append(document.createTextNode(text.slice(end)));
  root.replaceChildren(fragment);
  if (caret !== null) focusReferenceAt(root, Math.min(caret, text.length));
}

export function reconcileConversationReferences(
  text: string,
  known: ConversationReference[],
  capability: {
    enabled: boolean;
    maxReferences: number;
    isLoading: boolean;
    isSuccess: boolean;
  },
  threadId: string,
): {
  text: string;
  references: ConversationReference[];
  edits: Array<{ start: number; end: number; delta: number }>;
} {
  const edits: Array<{ start: number; end: number; delta: number }> = [];
  // Only a successful discovery may destructively normalize the draft.
  // Preserve known metadata while pending/failed, including across editor changes.
  if (!capability.isSuccess || capability.isLoading) {
    const ids = new Set(
      inlineReferences(text)
        .filter((ref) => ref.kind === "conversation")
        .map((ref) => ref.id),
    );
    return {
      text,
      references: known.filter((ref) => ids.has(ref.threadId)),
      edits,
    };
  }
  const references = new Map<string, ConversationReference>();
  const limit = capability.enabled ? capability.maxReferences : 0;
  const tokens = inlineReferences(text).filter(
    (ref) => ref.kind === "conversation",
  );
  for (const ref of tokens) {
    if (
      !ref.id ||
      ref.id === threadId ||
      references.has(ref.id) ||
      references.size >= limit
    )
      continue;
    references.set(
      ref.id,
      known.find((item) => item.threadId === ref.id) ?? {
        threadId: ref.id,
        title: ref.label,
      },
    );
  }
  // Disabled, self, and over-limit references become honest ordinary text.
  for (const ref of tokens.reverse()) {
    if (references.has(ref.id)) continue;
    const { start, end, label } = ref;
    const replacement = `@${label}`;
    edits.push({ start, end, delta: replacement.length - (end - start) });
    text = text.slice(0, start) + replacement + text.slice(end);
  }
  return { text, references: [...references.values()], edits };
}

/** Only references still present in the draft are submitted. */
export function extensionMentionMetadata(text: string) {
  const references = new Map<
    string,
    NonNullable<ReturnType<typeof parseExtensionMention>>
  >();
  for (const ref of inlineReferences(text)) {
    if (ref.kind !== "extension") continue;
    const mention = parseExtensionMention(ref.id, ref.label);
    if (mention) references.set(extensionMentionId(mention), mention);
  }
  return references.size
    ? { extension_mentions: [...references.values()] }
    : {};
}

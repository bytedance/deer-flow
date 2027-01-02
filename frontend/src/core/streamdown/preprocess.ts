import { INTERNAL_MARKER_TAGS } from "@/core/messages/utils";
import {
  FENCE_MARKER_RE,
  INDENTED_CODE_RE,
  isClosingFence,
} from "@/core/streamdown/fences";

import { normalizeMermaidMarkdown } from "./mermaid";

const MERMAID_BLOCK_HINT_RE = /mermaid/i;

// marked's blockquote tokenizer (used by Streamdown to split content into
// memoizable blocks) recurses once per nesting level and overflows the call
// stack at roughly 2,000 levels, replacing the whole chat route with an error
// page. 100 levels is far beyond any legitimate content while keeping a wide
// margin below the crash threshold.
const MAX_BLOCKQUOTE_DEPTH = 100;
const DEEP_BLOCKQUOTE_HINT_RE = new RegExp(
  `^(?:[ \\t]*>){${MAX_BLOCKQUOTE_DEPTH + 1}}`,
  "m",
);
// Only up to 3 leading spaces can start a blockquote; 4+ (or a tab) is an
// indented code block, where ">" runs are literal content.
const BLOCKQUOTE_PREFIX_RE = /^ {0,3}(?:[ \t]*>)+/;
const CODE_FENCE_RE = /^ {0,3}(?:```|~~~)/;

// marked's list tokenizer recurses once per nesting level too (list ->
// blockTokens -> list -> ...). In the browser's tighter stack a deeply nested
// list overflows during render and throws "Maximum call stack size exceeded"
// from inside Streamdown's lexing useMemo (see issue #3393); on larger stacks
// the same input instead goes quadratic and exhausts the heap. Each list level
// requires at least ~2 columns of indentation, so capping leading whitespace at
// 200 columns bounds the effective nesting near 100 levels — far beyond any
// legitimate content while keeping marked safe. Anything indented past this is
// pathological nesting, not prose or code.
const MAX_LIST_INDENT = 200;
const DEEP_INDENT_HINT_RE = new RegExp(`^[ \\t]{${MAX_LIST_INDENT + 1},}`, "m");

export function capBlockquoteNesting(markdown: string): string {
  if (!DEEP_BLOCKQUOTE_HINT_RE.test(markdown)) {
    return markdown;
  }

  let insideFence = false;
  return markdown
    .split("\n")
    .map((line) => {
      if (CODE_FENCE_RE.test(line)) {
        insideFence = !insideFence;
        return line;
      }
      // ">" runs inside fenced or indented code blocks are literal text, not
      // nesting — rewriting them would silently corrupt code content.
      if (insideFence || INDENTED_CODE_RE.test(line)) {
        return line;
      }
      const match = BLOCKQUOTE_PREFIX_RE.exec(line);
      if (!match) {
        return line;
      }
      const prefix = match[0];
      let depth = 0;
      for (let i = 0; i < prefix.length; i++) {
        if (prefix[i] === ">") {
          depth += 1;
          if (depth > MAX_BLOCKQUOTE_DEPTH) {
            return line.slice(0, i) + line.slice(prefix.length);
          }
        }
      }
      return line;
    })
    .join("\n");
}

export function capListNesting(markdown: string): string {
  if (!DEEP_INDENT_HINT_RE.test(markdown)) {
    return markdown;
  }

  let insideFence = false;
  return markdown
    .split("\n")
    .map((line) => {
      if (CODE_FENCE_RE.test(line)) {
        insideFence = !insideFence;
        return line;
      }
      // Indentation inside fenced code is literal layout (ASCII art, pasted
      // source); collapsing it would corrupt the rendered block.
      if (insideFence) {
        return line;
      }
      const whitespace = /^[ \t]*/.exec(line)![0];
      if (whitespace.length <= MAX_LIST_INDENT) {
        return line;
      }
      return " ".repeat(MAX_LIST_INDENT) + line.slice(whitespace.length);
    })
    .join("\n");
}

// Cap every runaway nesting construct that can take down a message render
// before marked sees the content.
export function capMarkdownNesting(markdown: string): string {
  return capListNesting(capBlockquoteNesting(markdown));
}

type MathDelimiter = {
  close: "\\)" | "\\]";
  replacement: "$" | "$$";
  // Line break and indentation around the `$$` of a display formula that spans
  // several lines. Empty if the delimiters stay where they are.
  lineBreak: string;
};

type DelimiterState = {
  openBlock: MathDelimiter | null;
  inlineCodeDelimiterLength: number | null;
};

function consumeBacktickRun(line: string, index: number): number {
  let runLength = 0;
  while (line[index + runLength] === "`") {
    runLength += 1;
  }
  return runLength;
}

/** Whether only indentation and list markers come before a formula. */
function startsText(before: string): boolean {
  return /^[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*$/.test(before);
}

/**
 * Whether the "\(" or "\[" that ends at `start` really opens a formula. A
 * bracket that is never closed stays text, so it cannot hide what follows.
 * `column` is where the text of its list item starts.
 */
function opensFormula(
  lines: string[],
  index: number,
  start: number,
  column: number,
): boolean {
  const first = lines[index]!;
  const open = first.slice(start - 2, start);
  const isDisplay = open === "\\[";
  let sawBlankLine = false;
  let inNewParagraph = false;
  let leftItem = false;

  for (let i = index; i < lines.length; i++) {
    const text = i === index ? first.slice(start) : lines[i]!;
    if (i > index) {
      if (!text.trim()) {
        sawBlankLine = true;
        continue;
      }
      inNewParagraph = sawBlankLine;
      leftItem ||= indentOf(text) < column;
      if (inNewParagraph && (leftItem || !isDisplay)) return false;
      if (OPENING_FENCE_RE.test(text.trimStart())) return false;
    }
    // The next bracket of the same kind decides. "\\" is a TeX line break.
    for (const [bracket] of text.matchAll(/\\[\\()[\]]/g)) {
      if (bracket === open) return false;
      if (bracket === (isDisplay ? "\\]" : "\\)")) return true;
    }
  }

  // The message ends first. A display formula may still be streaming in, but
  // "\[ ] task" is not one. "E[X]" and "(0, 1]" can be part of a formula.
  const isEscapedBracket = /^[^([\]]*\]/.test(first.slice(start));
  return isDisplay && !isEscapedBracket && !inNewParagraph && !leftItem;
}

/** Add a delimiter. With a line break, it gets a line of its own. */
function addDelimiter(
  before: string,
  { replacement, lineBreak }: MathDelimiter,
  after: string,
): string {
  if (!lineBreak) return before + replacement;
  return (
    before +
    (startsText(before) ? "" : lineBreak) +
    replacement +
    (after.trim() ? lineBreak : "")
  );
}

function convertLatexDelimitersInLine(
  lines: string[],
  index: number,
  state: DelimiterState,
  lineBreak: string,
): { line: string; state: DelimiterState } {
  const line = lines[index]!;
  let result = "";
  let i = 0;
  let inlineCodeDelimiterLength = state.inlineCodeDelimiterLength;
  let currentBlock = state.openBlock;

  while (i < line.length) {
    if (line[i] === "`") {
      const runLength = consumeBacktickRun(line, i);
      result += line.slice(i, i + runLength);
      if (!currentBlock) {
        if (inlineCodeDelimiterLength === null) {
          inlineCodeDelimiterLength = runLength;
        } else if (runLength === inlineCodeDelimiterLength) {
          inlineCodeDelimiterLength = null;
        }
      }
      i += runLength;
      continue;
    }

    const two = line.slice(i, i + 2);
    const inInlineCode = inlineCodeDelimiterLength !== null;

    // Consume escaped backslash as a unit — `\\` is never part of a math
    // delimiter, so skip past both characters to avoid the second `\` being
    // mis-paired with a following `(` or `[`.
    if (two === "\\\\" && !inInlineCode) {
      result += two;
      i += 2;
      continue;
    }

    // Close an open math block
    if (!inInlineCode && currentBlock?.close === two) {
      i += 2;
      result = addDelimiter(result, currentBlock, line.slice(i));
      // Spaces before moved text would add to its indentation.
      if (currentBlock.lineBreak) {
        while (line[i] === " " || line[i] === "\t") i += 1;
      }
      currentBlock = null;
      continue;
    }

    // Open a new math block
    if (
      !inInlineCode &&
      !currentBlock &&
      (two === "\\(" || two === "\\[") &&
      opensFormula(lines, index, i + 2, lineBreak.length - 1)
    ) {
      i += 2;
      const isDisplay = two === "\\[";
      const needsOwnLine = isDisplay && !line.includes("\\]", i);
      currentBlock = {
        close: isDisplay ? "\\]" : "\\)",
        replacement: isDisplay ? "$$" : "$",
        lineBreak: needsOwnLine ? lineBreak : "",
      };
      result = addDelimiter(result, currentBlock, line.slice(i));
      continue;
    }

    result += line[i];
    i += 1;
  }

  return {
    line: result,
    state: { openBlock: currentBlock, inlineCodeDelimiterLength },
  };
}

// Indentation, marker and spacing of a list item, up to its text.
const LIST_ITEM_RE = /^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]{1,4}(?=\S)/;
// A backtick fence has no other backticks on its line: "```a``` b" is inline
// code.
const OPENING_FENCE_RE = /^(`{3,}(?=[^`]*$)|~{3,})/;

/** Width of leading whitespace or of a list marker, with tabs expanded. */
function columnWidth(prefix: string): number {
  let column = 0;
  for (const char of prefix) {
    column += char === "\t" ? 4 - (column % 4) : 1;
  }
  return column;
}

function indentOf(line: string): number {
  return columnWidth(/^[ \t]*/.exec(line)![0]);
}

/**
 * Normalize common LLM LaTeX delimiters for remark-math.
 *
 * remark-math recognizes `$...$` and `$$...$$`, but many models output
 * `\(...\)` and `\[...\]`. Convert those delimiters outside fenced/indented
 * code so KaTeX can render equations without corrupting code blocks. The
 * conversion is stateful across lines, because display math normally spans
 * several lines:
 *
 *   \[
 *   ...
 *   \]
 */
export function normalizeLatexMathDelimiters(markdown: string): string {
  if (!/[\\][([\])]/.test(markdown)) {
    return markdown;
  }

  let mathState: DelimiterState = {
    openBlock: null,
    inlineCodeDelimiterLength: null,
  };
  // Marker of the open code fence.
  let fence: string | null = null;
  // Columns where the text of the open list items starts, outermost first.
  const itemColumns: number[] = [];
  // Line break and indentation for text that stays in the current list item.
  let lineBreak = "";

  const lines = markdown.split("\n");
  return lines
    .map((line, index) => {
      const indent = indentOf(line);

      if (!mathState.openBlock) {
        if (!line.trim()) {
          // Inline code cannot span a blank line.
          mathState.inlineCodeDelimiterLength = null;
          return line;
        }

        // Text of the innermost item that this line can still belong to. Nested
        // items and paragraphs are indented too, so only a line indented four
        // columns further than this is code.
        let listColumn = itemColumns.at(-1) ?? 0;

        // A line outside the list item ends the item's fence.
        if (fence && indent >= listColumn) {
          const text = " ".repeat(indent - listColumn) + line.trimStart();
          if (isClosingFence(text, fence)) {
            fence = null;
          }
          return line;
        }

        // Right after a line of text, a less indented line still belongs to that
        // text, so it is not code.
        const continuesText =
          !fence && indent < listColumn && lines[index - 1]!.trim();
        fence = null;
        while (indent < listColumn) {
          itemColumns.pop();
          listColumn = itemColumns.at(-1) ?? 0;
        }
        if (indent >= listColumn + 4 && !continuesText) {
          return line;
        }

        const item = LIST_ITEM_RE.exec(line)?.[0];
        if (item) {
          listColumn = columnWidth(item);
          itemColumns.push(listColumn);
          mathState.inlineCodeDelimiterLength = null;
        }

        const text = item ? line.slice(item.length) : line.trimStart();
        fence = OPENING_FENCE_RE.exec(text)?.[1] ?? null;
        if (fence) {
          return line;
        }

        // In a quote, every line needs a ">", so leave its lines as they are.
        lineBreak = text.startsWith(">")
          ? ""
          : "\n" + " ".repeat(Math.max(indent, listColumn));
      }

      const converted = convertLatexDelimitersInLine(
        lines,
        index,
        mathState,
        lineBreak,
      );
      const formulaColumn = (mathState.openBlock?.lineBreak.length ?? 0) - 1;
      if (line.trim() && indent < formulaColumn) {
        // A less indented line would end the list item before the closing "$$"
        // and turn the rest of the message into a formula.
        converted.line = " ".repeat(formulaColumn - indent) + converted.line;
      }
      mathState = converted.state;
      return converted.line;
    })
    .join("\n");
}

function hasUnescapedTexComment(line: string): boolean {
  for (let i = 0; i < line.length; i++) {
    if (line[i] !== "%") {
      continue;
    }

    let backslashCount = 0;
    for (let j = i - 1; j >= 0 && line[j] === "\\"; j--) {
      backslashCount += 1;
    }

    if (backslashCount % 2 === 0) {
      return true;
    }
  }

  return false;
}

function flattenDisplayMathBody(lines: string[]): string[] {
  if (lines.some(hasUnescapedTexComment)) {
    return lines;
  }

  return [lines.map((line) => line.trim()).join(" ")];
}

/**
 * Keep complete display-math blocks atomic for Streamdown.
 *
 * Streamdown first splits Markdown into render blocks with marked, then runs
 * react-markdown on each block. Multi-line `$$ ... $$` can be split before
 * remark-math sees the matching delimiters, especially in long numbered
 * responses. Compacting the content between the opening and closing `$$`
 * preserves the LaTeX semantics (visual line breaks still come from `\\`,
 * `aligned`, `matrix`, `cases`, etc.) while keeping the display-math block
 * atomic for Streamdown's splitter. The block keeps its indentation, because
 * a formula at column 0 would end the list item it belongs to.
 */
export function compactDisplayMathBlocks(markdown: string): string {
  if (!markdown.includes("$$")) {
    return markdown;
  }

  const output: string[] = [];
  let insideFence = false;
  let mathLines: string[] | null = null;
  let mathIndent = "";
  // Column of a formula right after a list marker, otherwise 0.
  let itemColumn = 0;

  for (const line of markdown.split("\n")) {
    if (mathLines !== null && line.trim() && indentOf(line) < itemColumn) {
      // The list item ends without a closing "$$".
      output.push(...mathLines);
      mathLines = null;
    }

    if (CODE_FENCE_RE.test(line) && mathLines === null) {
      insideFence = !insideFence;
      output.push(line);
      continue;
    }

    if (insideFence || (INDENTED_CODE_RE.test(line) && mathLines === null)) {
      output.push(line);
      continue;
    }

    if (mathLines === null) {
      output.push(line);
      // Opening "$$", alone or right after a list marker.
      const opener = line.trimEnd();
      const before = opener.slice(0, -2);
      if (opener.endsWith("$$") && startsText(before)) {
        mathLines = [];
        mathIndent = " ".repeat(columnWidth(before));
        itemColumn = before.trim() ? mathIndent.length : 0;
      }
      continue;
    }

    if (line.trim() !== "$$") {
      mathLines.push(line);
      continue;
    }

    for (const mathLine of [...flattenDisplayMathBody(mathLines), "$$"]) {
      output.push(mathIndent + mathLine.trimStart());
    }
    mathLines = null;
  }

  if (mathLines !== null) {
    output.push(...mathLines);
  }

  return output.join("\n");
}

export function normalizeStreamdownMathMarkdown(markdown: string): string {
  return compactDisplayMathBlocks(normalizeLatexMathDelimiters(markdown));
}

// Regex matching any opening, closing, or self-closing internal marker tag.
// e.g. <memory>, </memory>, <memory attr="x">, <memory/>
const _INTERNAL_TAG_RE = new RegExp(
  `</?(?:${INTERNAL_MARKER_TAGS.join("|")})(?:\\s[^>]*)?/?>`,
  "g",
);

// Regex matching the start/end of a fenced code block (3+ backticks or tildes).
// Captures the marker string so we can compare character and length.

/**
 * Strip leaked system-internal HTML tags from markdown content.
 *
 * Backend-injected markers like ``<memory>…</memory>`` can occasionally
 * reach the UI renderer (e.g. when a ``hide_from_ui`` reminder leaks through
 * the filter).  React's DOM renderer logs "unrecognized tag" console errors
 * for unknown HTML elements.  This function strips the tag markers while
 * preserving the inner content — unlike {@link stripInternalMarkers} in
 * ``utils.ts``, which removes the entire block.
 *
 * Code-aware: tags inside fenced code blocks (````` `````) and indented code
 * blocks (4-space indent) are left untouched, so user-written meta-discussions
 * about the memory system are not silently stripped.
 *
 * Fence tracking is marker-aware (tracking the opening character and run
 * length) so that a tilde-fenced block containing a shorter backtick run, or a
 * 4-backtick block containing a 3-backtick run, does not prematurely close the
 * fence. A fence line that carries an info string never closes one either, so
 * a `` ```python `` line inside a plain ``` fence stays sample code.
 */
export function stripLeakedSystemTags(markdown: string): string {
  const lines = markdown.split("\n");
  let fenceMarker: string | null = null;

  return lines
    .map((line) => {
      const fenceMatch = FENCE_MARKER_RE.exec(line);
      if (fenceMatch) {
        const marker = fenceMatch[1]!;
        if (fenceMarker === null) {
          // Opening a fenced code block
          fenceMarker = marker;
        } else if (isClosingFence(line, fenceMarker)) {
          // Closing fence: same character, at least as long, no info string
          fenceMarker = null;
        }
        // Otherwise: different fence type or shorter run inside a fence
        // (e.g. ``` inside ~~~~, or `` inside `````) — stay inside.
        return line;
      }
      if (fenceMarker !== null || INDENTED_CODE_RE.test(line)) {
        return line;
      }
      return line.replace(_INTERNAL_TAG_RE, "");
    })
    .join("\n");
}

export function preprocessStreamdownMarkdown(markdown: string): string {
  if (!MERMAID_BLOCK_HINT_RE.test(markdown) || !markdown.includes("-.->")) {
    return markdown;
  }

  return normalizeMermaidMarkdown(markdown);
}

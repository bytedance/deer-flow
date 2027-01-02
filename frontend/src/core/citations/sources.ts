import { parseMarkdownIntoBlocks } from "streamdown";

export type CitationOccurrence = {
  index: number;
  title: string;
};

export type CitationSource = {
  id: string;
  title: string;
  url: string;
  domain: string;
  count: number;
  occurrences: CitationOccurrence[];
  knowledge?: RetrievalSource;
};

export type RetrievalSource = {
  id: string;
  provider: string;
  title: string;
  excerpt: string;
  dataset_name?: string;
  url?: string;
  page?: number;
};

/** Sanitization prefixes fragment destinations to prevent DOM clobbering. */
export function retrievalSourceId(href: string | undefined): string | null {
  return (
    /^#(?:user-content-)?knowledge-source-([a-f0-9]{32})$/.exec(
      href ?? "",
    )?.[1] ?? null
  );
}

/** SDK message objects are immutable; cache per object without retaining history. */
export function createKnowledgeSourceReader() {
  const cache = new WeakMap<object, RetrievalSource[]>();
  return (message: object): RetrievalSource[] => {
    let sources = cache.get(message);
    if (!sources) {
      sources = readKnowledgeSources([message]);
      cache.set(message, sources);
    }
    return sources;
  };
}

const KNOWLEDGE_REFERENCE_RE =
  /(?<!!)\[citation:\s*((?:\\.|[^\]\\])+?)\]\((#knowledge-source-[a-f0-9]{32})\)/gi;

function exceedsTextLimit(text: string, limit: number): boolean {
  // JSON Schema/Pydantic count code points; avoid allocating for short text.
  return text.length > limit && [...text].length > limit;
}

/** Sources are accepted only from evidence-bearing tool artifacts, including replay. */
export function readKnowledgeSources(
  messages: readonly unknown[],
): RetrievalSource[] {
  const sources = new Map<string, RetrievalSource>();
  for (const value of messages) {
    if (!value || typeof value !== "object") continue;
    const message = value as Record<string, unknown>;
    if (message.type !== "tool" || typeof message.content !== "string")
      continue;
    const artifact = message.artifact as Record<string, unknown> | undefined;
    const rawSources = Array.isArray(artifact?.knowledge_sources)
      ? artifact.knowledge_sources
      : artifact?.retrieval_sources;
    if (artifact?.knowledge_sources_version !== 1 || !Array.isArray(rawSources))
      continue;
    for (const raw of rawSources.slice(0, 100) as unknown[]) {
      if (!raw || typeof raw !== "object") continue;
      const source = raw as Record<string, unknown>;
      if (
        typeof source.id !== "string" ||
        !/^[a-f0-9]{32}$/.test(source.id) ||
        typeof source.provider !== "string" ||
        !source.provider.trim() ||
        exceedsTextLimit(source.provider, 100) ||
        typeof source.title !== "string" ||
        !source.title.trim() ||
        exceedsTextLimit(source.title, 500) ||
        typeof source.excerpt !== "string" ||
        !source.excerpt.trim() ||
        exceedsTextLimit(source.excerpt, 100_000) ||
        (source.dataset_name !== undefined &&
          (typeof source.dataset_name !== "string" ||
            exceedsTextLimit(source.dataset_name, 500)))
      )
        continue;
      if (
        source.page !== undefined &&
        (!Number.isSafeInteger(source.page) || (source.page as number) <= 0)
      )
        continue;
      if (
        source.url !== undefined &&
        (typeof source.url !== "string" || !normalizeUrl(source.url))
      )
        continue;
      if (
        !message.content.includes(source.excerpt) ||
        !message.content.includes(`#knowledge-source-${source.id}`)
      )
        continue;
      sources.set(source.id, {
        id: source.id,
        provider: source.provider,
        title: source.title,
        excerpt: source.excerpt,
        ...(typeof source.dataset_name === "string"
          ? { dataset_name: source.dataset_name }
          : {}),
        ...(typeof source.url === "string"
          ? { url: normalizeUrl(source.url)! }
          : {}),
        ...(typeof source.page === "number" ? { page: source.page } : {}),
      });
    }
  }
  return [...sources.values()];
}

// Uses a non-consuming lookbehind (?<!!) to skip image links (![citation:…])
// without eating the boundary char, so back-to-back citations both match. The
// title may hold escaped brackets or a balanced […] group, as in arXiv page
// titles ("[1706.03762] Attention Is All You Need"), but not a nested link:
// Markdown then renders only the inner one. The URL sub-pattern consumes either
// non-paren chars or a balanced (…) group, so disambiguation URLs like
// .../Foo_(a)_(b) survive rather than truncating at the first inner paren.
const CITATION_LINK_RE =
  /(?<!!)\[citation:\s*((?:\\.|\[(?:\\.|[^[\]\\])*\](?!\()|[^[\]\\])+?)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)/gi;

const GENERIC_CITATION_TITLES = new Set(["source", "来源"]);

export function extractCitationSources(
  markdown: string,
  knowledgeSources: readonly RetrievalSource[] = [],
): CitationSource[] {
  if (!markdown) {
    return [];
  }

  const searchable = maskCitationCode(markdown);
  const sourcesByUrl = new Map<string, CitationSource>();
  const referenceLabelsAt = createReferenceLabelReader(markdown, searchable);

  for (const match of searchable.matchAll(CITATION_LINK_RE)) {
    const rawTitle = (match[1] ?? "").trim();
    const rawUrl = match[2] ?? "";
    const url = normalizeUrl(rawUrl);
    if (!url) {
      continue;
    }

    const index = match.index ?? 0;
    if (
      rawTitle.includes("[") &&
      hasReferenceLink(rawTitle, referenceLabelsAt(index))
    ) {
      continue;
    }

    const domain = extractDomain(url);
    const title = normalizeTitle(rawTitle, domain);
    const existing = sourcesByUrl.get(url);

    if (existing) {
      existing.count += 1;
      existing.occurrences.push({ index, title });
      continue;
    }

    sourcesByUrl.set(url, {
      id: url,
      title,
      url,
      domain,
      count: 1,
      occurrences: [{ index, title }],
    });
  }

  const evidenceById = new Map(
    knowledgeSources.map((source) => [source.id, source]),
  );
  for (const match of searchable.matchAll(KNOWLEDGE_REFERENCE_RE)) {
    const reference = match[2]!;
    const evidence = evidenceById.get(
      reference.slice("#knowledge-source-".length),
    );
    if (!evidence) continue;
    const index = match.index ?? 0;
    const existing = sourcesByUrl.get(reference);
    if (existing) {
      existing.count += 1;
      existing.occurrences.push({ index, title: evidence.title });
    } else {
      sourcesByUrl.set(reference, {
        id: reference,
        title: evidence.title,
        url: reference,
        domain: evidence.provider,
        count: 1,
        occurrences: [{ index, title: evidence.title }],
        knowledge: evidence,
      });
    }
  }
  return Array.from(sourcesByUrl.values()).sort(
    (a, b) => a.occurrences[0]!.index - b.occurrences[0]!.index,
  );
}

export function formatCitationMarkdownReference(
  source: CitationSource,
): string {
  // Link text may contain balanced brackets, but a stray "[" or "]" would end
  // it early; escape both so a copied reference keeps the visible title.
  const title = source.title.replace(/([\\[\]])/g, "\\$1");
  // A bare link destination stops at an unbalanced parenthesis. The
  // angle-bracket form keeps URLs with parentheses valid.
  const url = /[()]/.test(source.url) ? `<${source.url}>` : source.url;
  return `[${title}](${url})`;
}

// `[text][label]`, `[label][]` or `[label]`. The lookahead leaves "[label]"
// unread: without a definition it may start a reference itself. Escapes and
// images, which a link may contain, are consumed without a capture.
const REFERENCE_RE =
  /\\.|!\[(?:\\.|[^[\]\\])*\](?:\[(?:\\.|[^[\]\\])*\])?|\[((?:\\.|[^[\]\\])*)\](?=(?:\[((?:\\.|[^[\]\\])*)\])?)/g;
const CONTAINER_PREFIX_RE =
  /^(?:[ \t]*(?:>|(?:[-+*]|\d{1,9}[.)])(?=[ \t])))*[ \t]*/;
const DEFINITION_RE =
  /^\[(?!\^)((?:\\.|[^[\]\\])+)\]:[ \t]*(?:$|(?:<[^<>]*>|[^\s<]\S*)(?:[ \t]+["'(].*|[ \t]*)$)/;

// Whether a bracket group of the title is a link of its own, which leaves the
// citation around it without a badge.
function hasReferenceLink(title: string, labels: Set<string>): boolean {
  for (const [, text, label] of title.matchAll(REFERENCE_RE)) {
    const name = label === "" ? text : (label ?? text);
    if (name && labels.has(normalizeLabel(name))) {
      return true;
    }
  }
  return false;
}

// Streamdown renders each block on its own, so a definition only resolves
// references in the same block, such as one quote or list. Blocks are split on
// first use: few titles have brackets.
function createReferenceLabelReader(markdown: string, searchable: string) {
  let blocks: { end: number; labels: Set<string> }[] | undefined;
  return (index: number): Set<string> => {
    blocks ??= searchable.includes("]:")
      ? splitReferenceBlocks(markdown, searchable)
      : [];
    return blocks.find((block) => index < block.end)?.labels ?? new Set();
  };
}

function splitReferenceBlocks(markdown: string, searchable: string) {
  let texts: string[];
  try {
    texts = parseMarkdownIntoBlocks(markdown);
  } catch {
    // Deep nesting overflows the lexer's stack. StreamdownFallbackBoundary
    // catches that for the message, but not for this call outside of it.
    return [];
  }
  let end = 0;
  return texts.map((text) => {
    const start = end;
    // The lexer turns CRLF into LF; step over each "\r" it dropped.
    for (const char of text) {
      if (char === "\n" && markdown.startsWith("\r\n", end)) end += 1;
      end += char.length;
    }
    return { end, labels: definedLabels(searchable.slice(start, end)) };
  });
}

function definedLabels(block: string): Set<string> {
  const labels = new Set<string>();
  // A definition cannot interrupt a paragraph, but a new list item can.
  let inParagraph = false;
  for (const line of block.split(/\r?\n/)) {
    const prefix = CONTAINER_PREFIX_RE.exec(line)![0];
    const content = line.slice(prefix.length);
    const definition =
      !inParagraph || /[^\s>]/.test(prefix)
        ? DEFINITION_RE.exec(content)
        : null;
    if (definition) {
      labels.add(normalizeLabel(definition[1] ?? ""));
    }
    inParagraph =
      !definition &&
      content.trim() !== "" &&
      !ATX_HEADING_RE.test(content) &&
      !THEMATIC_BREAK_RE.test(content) &&
      // The prefix takes the markers of `* * *`.
      !THEMATIC_BREAK_RE.test(line);
  }
  return labels;
}

function normalizeLabel(label: string): string {
  return label.trim().replace(/\s+/g, " ").toLowerCase();
}

function normalizeTitle(title: string, domain: string): string {
  const compact = title
    .replace(/\\([\\[\]])/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
  if (!compact || GENERIC_CITATION_TITLES.has(compact.toLowerCase())) {
    return domain;
  }
  return compact;
}

function normalizeUrl(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol !== "http:" && url.protocol !== "https:") {
      return null;
    }
    if (url.username || url.password) return null;
    return url.href;
  } catch {
    return null;
  }
}

function extractDomain(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./i, "");
  } catch {
    return url;
  }
}

// Blanks out code regions so example citations inside code aren't scraped as
// real sources, while preserving string length (and newlines) so occurrence
// indices stay aligned with the original markdown.
export function maskCitationCode(markdown: string): string {
  return maskInlineCode(maskFencedCodeBlocks(markdown));
}

// A fence can be nested in a list item or a blockquote, so its marker may sit
// behind container prefixes and the indentation a container gives it. Only the
// column-0 shape was recognised before, and indented fences were blanked by
// accident because whole-document backtick pairing happened to close them.
// Anchored: a backtick run further into a line is inline code, not an opener.
// A list marker only opens a container when whitespace follows it, so `-```md`
// is paragraph text rather than a fence opener.
//
// The container prefix is scanned, not matched. A space can be read either as
// padding of the marker it precedes or as a step of its own, so an alternation
// over `>`, list markers and spaces describes the same prefix many ways: a line
// of repeated markers with no fence after it makes the engine try them all,
// which is exponential in the marker count and never finishes for the thousands
// of markers one deep-quote message carries. This loop visits each position
// once, and skipping padding before a marker loses nothing because a fence
// marker is never a space.
const CONTAINER_QUOTE_RE = />/y;
const CONTAINER_LIST_RE = /(?:[-+*]|\d{1,9}[.)])[ \t]/y;
const FENCE_OPEN_MARKER_RE = /(`{3,}|~{3,})/y;

type FenceOpener = { prefix: string; marker: string; consumed: number };

function fenceOpener(line: string): FenceOpener | null {
  let index = 0;
  for (;;) {
    while (line[index] === " " || line[index] === "\t") {
      index += 1;
    }
    CONTAINER_QUOTE_RE.lastIndex = index;
    if (CONTAINER_QUOTE_RE.test(line)) {
      index += 1;
      continue;
    }
    CONTAINER_LIST_RE.lastIndex = index;
    if (CONTAINER_LIST_RE.test(line)) {
      index = CONTAINER_LIST_RE.lastIndex;
      continue;
    }
    break;
  }
  FENCE_OPEN_MARKER_RE.lastIndex = index;
  const marker = FENCE_OPEN_MARKER_RE.exec(line)?.[0];
  if (marker === undefined) {
    return null;
  }
  return {
    prefix: line.slice(0, index),
    marker,
    consumed: index + marker.length,
  };
}

const BLOCKQUOTE_PREFIX_RE = /^(?:[ \t]*>)+/;
const LIST_ITEM_RE = /^(?:[-+*]|\d{1,9}[.)])[ \t]+/;
// The digits of an ordered marker, so the scanner can tell a `1.` item (which
// may interrupt a paragraph) from a `2.` item (which may not).
const ORDERED_MARKER_DIGITS_RE = /^(\d{1,9})[.)][ \t]+/;

// A closing fence is indentation and a marker and nothing else, so it cannot
// reuse `fenceOpener`: that scan also accepts list markers, which are plain
// content once a fence is open.
const FENCE_CLOSER_RE = /^([ \t]*)(`{3,}|~{3,})/;

// Inline spans end at a block boundary, not just at a blank line: see
// `inlineSpanStarts` for the shapes and the matching scanner in
// core/messages/utils.ts.
const BLANK_LINE_RE = /^(?:[ \t]*>)*[ \t]*$/;
const ATX_HEADING_RE = /^(?:[ \t]*>)*[ \t]{0,3}#{1,6}(?:[ \t]|$)/;
const THEMATIC_BREAK_RE =
  /^(?:[ \t]*>)*[ \t]{0,3}(?:(?:=+|-+)[ \t]*|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|(?:-[ \t]*){3,})$/;
const INTERRUPTING_LIST_RE = /^(?:[ \t]*>)*[ \t]{0,3}(?:[-+*]|1[.)])[ \t]+\S/;

const INLINE_CODE_SPAN_RE = /(`+)[\s\S]*?\1/g;

// Column reached by advancing from `column` through `text`, expanding a tab to
// the next four-column stop the way CommonMark does. Character counts would make
// `-\t` two columns wide when it really reaches column four.
function advanceColumns(column: number, text: string): number {
  let reached = column;
  for (const char of text) {
    reached += char === "\t" ? 4 - (reached % 4) : 1;
  }
  return reached;
}

function indentationColumns(text: string): number {
  let column = 0;
  for (const char of text) {
    if (char !== " " && char !== "\t") {
      break;
    }
    column += char === "\t" ? 4 - (column % 4) : 1;
  }
  return column;
}

// A line split into the block quotes it sits in and the text inside the
// innermost one. One optional space or tab after the last `>` is the quote
// marker's own padding, not indentation, so it is stripped before anything is
// measured: counting it left a closer at the three-column limit reading as four
// columns and rejected.
function quoteContext(line: string): { quoteDepth: number; rest: string } {
  const quoted = BLOCKQUOTE_PREFIX_RE.exec(line)?.[0];
  if (!quoted) {
    return { quoteDepth: 0, rest: line };
  }
  return {
    quoteDepth: quoted.split(">").length - 1,
    rest: line.slice(quoted.length).replace(/^[ \t]?/, ""),
  };
}

function splitIndentation(content: string): { indent: number; body: string } {
  const body = content.replace(/^[ \t]+/, "");
  return {
    indent: indentationColumns(content.slice(0, content.length - body.length)),
    body,
  };
}

// Where a line sits once its blockquote markers are stripped: how deep in the
// quotes it is, the column its content starts at inside them, and the text after
// that indentation. A line that loses a `>` has left the blockquote that held
// the fence, which is why the depth is counted rather than tested as a boolean.
function linePosition(line: string): {
  quoteDepth: number;
  indent: number;
  body: string;
} {
  // After the split on "\n" a CRLF ending still carries its "\r" on the line,
  // and that "\r" is the other half of the ending rather than content: reading
  // it as body made a blank CRLF line nonblank, which cleared an indented run
  // in the middle of a code block.
  const content = line.endsWith("\r") ? line.slice(0, -1) : line;
  const { quoteDepth, rest } = quoteContext(content);
  return { quoteDepth, ...splitIndentation(rest) };
}

// The same measurement with no block quote container assumed: a line inside an
// open fence is literal, so a `>` there is code and keeps the columns it
// occupies. Used to check containment for a fence that was not opened in a
// quote, where stripping the marker made an indented content line read as column
// zero and escape the fence.
function literalPosition(line: string): {
  quoteDepth: number;
  indent: number;
  body: string;
} {
  const content = line.endsWith("\r") ? line.slice(0, -1) : line;
  return { quoteDepth: 0, ...splitIndentation(content) };
}

// Column a fence marker starts at, measured from the content of the innermost
// blockquote. Container prefixes are part of the offset, so `- ```md` and
// `  ```md` both read as column two.
function fenceMarkerColumn(line: string, marker: string): number {
  const rest = quoteContext(line).rest;
  return advanceColumns(0, rest.slice(0, rest.indexOf(marker)));
}

// The closer a line offers, or null when it is literal content. Only
// indentation may precede the marker and nothing but whitespace may follow it.
function closingFence(line: string): { marker: string; column: number } | null {
  const rest = quoteContext(line).rest;
  const match = FENCE_CLOSER_RE.exec(rest);
  if (!match) {
    return null;
  }
  const [, indentation = "", marker = ""] = match;
  if (marker === "" || rest.slice(match[0].length).trim() !== "") {
    return null;
  }
  return { marker, column: indentationColumns(indentation) };
}

// What follows a fence marker on its line. Two CommonMark rules live there: a
// closing fence is bare, and a backtick fence's info string carries no backtick.
// Both are what the scanner in core/messages/utils.ts already enforces.
function fenceTail(line: string, opener: FenceOpener): string {
  return line.slice(opener.consumed);
}

type OpenFence = { quoteDepth: number; column: number };

// How far a line has to be indented past its container's content column to be
// an indented code block rather than a paragraph. One tab already reaches it.
const INDENTED_CODE_COLUMNS = 4;

// The content column of the deepest list item a line's indentation still keeps
// open, popping the items the line has dedented past. The scan loop applies the
// same rule before it reads a new list marker.
function survivingItemColumn(items: number[], indent: number): number {
  while (items.length > 0 && indent < (items[items.length - 1] ?? 0)) {
    items.pop();
  }
  return items[items.length - 1] ?? 0;
}

function maskFencedCodeBlocks(markdown: string): string {
  // Blank a fenced block from its opener to its matching closer — or, while the
  // message is still streaming, to end of input when the fence is unclosed.
  // Marker-aware like the shared FENCE_MARKER_RE: a closer must repeat the
  // opener character and be at least as long, so a shorter run inside the block
  // does not close it early.
  //
  // A fence also cannot outlive the container it was opened in, and the marker's
  // own indentation is not part of that container: up to three columns of it are
  // allowed anywhere, so `  ```md` at the top level keeps swallowing an
  // unindented sample line, while the same two columns inside a list item whose
  // content starts at column two end the fence as soon as a line drops back to
  // column zero. `items` is what tells those two apart.
  const lines = markdown.split("\n");
  let openMarker: string | null = null;
  let fence: OpenFence | null = null;
  let items: number[] = [];
  let itemsQuoteDepth = 0;
  // A quote can sit inside a list item, and the item outlives the quote: the
  // depth-zero stack is parked here while the quote is scanned, so a fence that
  // ends with the quote can measure against the item it sat in.
  let outerItems: number[] | null = null;
  // Leaving a block quote is not the same as reaching free text: a line four
  // columns past the surviving list item — or past column zero when there is
  // none — starts an indented code block, so its citations stay code and must
  // stay blanked. The quote can also end on a blank line, which decides
  // nothing; the exit then stays pending until the first nonblank line
  // classifies it. Blank lines inside such a run need nothing — they carry no
  // text to hide.
  let indentedRun = false;
  // The container column the active run measures its four columns against.
  let runBase = 0;
  // Set when a fence ends because its quote did, on a line too blank to tell
  // an indented code block from ordinary structure.
  let pendingQuoteExit = false;
  // The open paragraph a line may or may not interrupt: -1 when the last
  // structural line ended a block, otherwise the container column its text sits
  // at and the block quote depth it was read at. A container only starts where
  // a paragraph may be interrupted, and an ordered item that does not start at 1
  // may not be: `Intro` then `2. ~~~md` stays one paragraph, so the tilde run on
  // that line opens no fence. The column is what keeps the rule container-aware —
  // after `- item` a `2.` at column zero has dedented out of the item's paragraph
  // and starts a real list — and the depth keeps a line that left the quote (or
  // never carried its marker) out of it.
  let paragraphColumn = -1;
  let paragraphQuote = 0;
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]!;
    // After the split on "\n" a CRLF ending still carries its "\r", and that
    // "\r" is the other half of the line ending rather than content: the
    // line-anchored patterns below and `linePosition` have to read the same
    // CR-normalized line, or a `---\r` setext underline fails the test and keeps
    // a finished paragraph blocking the list that follows it.
    const boundary = line.endsWith("\r") ? line.slice(0, -1) : line;
    const position = linePosition(line);
    const opener = fenceOpener(line);
    if (pendingQuoteExit) {
      if (position.quoteDepth === 0 && position.body === "") {
        paragraphColumn = -1;
        continue;
      }
      pendingQuoteExit = false;
      if (position.quoteDepth === 0) {
        const base = survivingItemColumn(items, position.indent);
        if (position.indent - base >= INDENTED_CODE_COLUMNS) {
          runBase = base;
          indentedRun = true;
          paragraphColumn = -1;
          lines[i] = maskKeepingNewlines(line);
          continue;
        }
      }
    }
    if (indentedRun) {
      if (
        position.quoteDepth === 0 &&
        (position.body === "" ||
          position.indent - runBase >= INDENTED_CODE_COLUMNS)
      ) {
        paragraphColumn = -1;
        if (position.body !== "") {
          lines[i] = maskKeepingNewlines(line);
        }
        continue;
      }
      indentedRun = false;
    }
    if (openMarker) {
      // A fence that was not opened in a quote has no quote container a later
      // line can leave, and its content lines are literal: measuring them
      // through `linePosition()` stripped a leading `>` and its padding, so
      // `  > example` inside a column-two list fence looked dedented to zero.
      // A `>` deeper than the fence's own quote markers is literal code rather
      // than a container the line still sits in: stripping it made the content
      // look dedented past the fence's column and ended the fence one line early.
      const containment =
        fence!.quoteDepth === 0 ? literalPosition(line) : position;
      const overQuoted =
        fence!.quoteDepth > 0 && position.quoteDepth > fence!.quoteDepth;
      const escaped =
        !overQuoted &&
        (containment.quoteDepth < fence!.quoteDepth ||
          (containment.body !== "" && containment.indent < fence!.column));
      if (escaped) {
        const leftTheQuote = fence!.quoteDepth > 0 && position.quoteDepth === 0;
        openMarker = null;
        fence = null;
        if (leftTheQuote) {
          // Returning to depth zero hands the line back to the list items the
          // quote sat in, so the four-column threshold below is measured
          // against the surviving item rather than the document root.
          items = outerItems ?? [];
          outerItems = null;
          itemsQuoteDepth = 0;
          if (position.body === "") {
            pendingQuoteExit = true;
          } else {
            runBase = survivingItemColumn(items, position.indent);
            indentedRun = position.indent - runBase >= INDENTED_CODE_COLUMNS;
            if (indentedRun) {
              lines[i] = maskKeepingNewlines(line);
            }
          }
        }
      } else {
        lines[i] = maskKeepingNewlines(line);
        paragraphColumn = -1;
        // A closer is only a closer when nothing but whitespace follows the
        // marker: ` ```text ` inside a ` ``` ` block is literal content, so
        // blanking it as a fence end would let a citation on the following
        // lines surface as a phantom source.
        const closer = closingFence(line);
        if (
          closer &&
          position.quoteDepth === fence!.quoteDepth &&
          closer.column - fence!.column <= 3 &&
          closer.marker.startsWith(openMarker.charAt(0)) &&
          closer.marker.length >= openMarker.length
        ) {
          openMarker = null;
          fence = null;
        }
        continue;
      }
    }
    // Outside a fence the line is structure again, so it can open or close a
    // list item. Blank lines neither end an item nor start one.
    if (position.quoteDepth !== itemsQuoteDepth) {
      if (position.quoteDepth === 0 && outerItems !== null) {
        // The quote that held the list items has ended but the items outlive it,
        // so the stack parked on entry measures the lines after the exit: a
        // fence opened behind the ending quote still belongs to the item, and a
        // line that drops to column zero leaves it instead of hiding until EOF.
        items = outerItems;
        outerItems = null;
      } else {
        if (itemsQuoteDepth === 0 && position.quoteDepth > 0) {
          outerItems = items;
        }
        items = [];
      }
      itemsQuoteDepth = position.quoteDepth;
    }
    // A line that dedents past the open list items only leaves them when it
    // starts a block of its own. Unindented paragraph text is a lazy
    // continuation: the item stays open, so a fence later at the item's content
    // column still belongs to it and an unindented citation leaves the fence with
    // the item rather than hiding until end of input.
    const lazyParagraph =
      paragraphColumn >= 0 &&
      paragraphQuote === position.quoteDepth &&
      position.indent < paragraphColumn &&
      opener === null &&
      !ATX_HEADING_RE.test(boundary) &&
      !THEMATIC_BREAK_RE.test(boundary) &&
      !INTERRUPTING_LIST_RE.test(boundary);
    if (position.body !== "" && !lazyParagraph) {
      survivingItemColumn(items, position.indent);
    }
    // A line can open several list items at once and the fence belongs to the
    // deepest of them: `- - - ```md` has its content column at six, so applying
    // the marker pattern once recorded column two and the opener check below
    // rejected a valid fence as four columns past its container.
    let markerColumn = position.indent;
    let markerRest = position.body;
    let markersPushed = 0;
    let lazyContinuation = false;
    for (
      let item = LIST_ITEM_RE.exec(markerRest);
      item && markerColumn - (items[items.length - 1] ?? 0) <= 3;
      item = LIST_ITEM_RE.exec(markerRest)
    ) {
      // Only the line's first marker competes with an open paragraph, and only a
      // bullet or a `1.` item may interrupt one: `Intro` followed by `2. ~~~md`
      // is a single paragraph, so the marker is text and the tilde run on that
      // line opens no fence. After a block boundary the same item is a real
      // container again.
      if (
        markersPushed === 0 &&
        position.indent >= paragraphColumn &&
        position.quoteDepth >= paragraphQuote &&
        paragraphColumn >= 0
      ) {
        const digits = ORDERED_MARKER_DIGITS_RE.exec(item[0])?.[1];
        if (digits !== undefined && digits !== "1") {
          lazyContinuation = true;
          break;
        }
      }
      // The item's content column is where its marker text ends in columns, not
      // in characters: `-\t` reaches column four, and reading it as two would
      // keep a citation two spaces in inside a fence the reader already left.
      // That padding tops out at four columns, though: a fifth belongs to an
      // indented code block inside an item whose content starts one column past
      // its marker, so `-     code` opens a column-two item, not a column-six one.
      const padding = /[ \t]+$/.exec(item[0])?.[0] ?? "";
      const markerEnd = advanceColumns(
        markerColumn,
        item[0].slice(0, item[0].length - padding.length),
      );
      const paddedColumn = advanceColumns(markerEnd, padding);
      markerColumn =
        paddedColumn - markerEnd > INDENTED_CODE_COLUMNS
          ? markerEnd + 1
          : paddedColumn;
      items.push(markerColumn);
      markerRest = markerRest.slice(item[0].length);
      markersPushed += 1;
    }
    if (lazyContinuation) {
      // The line is paragraph text, so the same paragraph is still open for the
      // next line to be measured against.
      continue;
    }
    // The opener gets the same three-column budget as the closer: four columns
    // past the container's content column is an indented code block, so a marker
    // there cannot open a fence and everything after it keeps rendering.
    const openerMarker = opener?.marker;
    const containerColumn = items[items.length - 1] ?? 0;
    // `BLOCKQUOTE_PREFIX_RE` only matches from the start of a line, so a quote
    // opened behind a list marker - `- > ```md` - reads as depth zero even
    // though its fence really is quoted. The opener's own prefix is the truth
    // there: each `>` in it is a container the fence sits inside, and a line
    // that drops all of them has left the quote rather than reached free text.
    const prefixQuoteDepth = (opener?.prefix ?? "").split(">").length - 1;
    // A backtick fence's info string cannot hold a backtick, so ` ```md `x` `
    // is paragraph text with an inline span rather than an opener; opening a
    // fence there would blank a citation the reader can actually click. Tilde
    // fences take any info string.
    const openerTail = opener ? fenceTail(line, opener) : "";
    const infoAllowed =
      !openerMarker ||
      openerMarker.startsWith("~") ||
      !openerTail.includes("`");
    if (
      openerMarker &&
      infoAllowed &&
      fenceMarkerColumn(line, openerMarker) - containerColumn <= 3
    ) {
      openMarker = openerMarker;
      fence = {
        quoteDepth: Math.max(prefixQuoteDepth, position.quoteDepth),
        column: containerColumn,
      };
      if (prefixQuoteDepth > position.quoteDepth) {
        // The list items holding that quote are invisible to `quoteDepth`, so
        // park their stack here: when the fence ends on an unquoted line the
        // escape below has nothing else to measure its four columns against.
        outerItems = [...items];
      }
      paragraphColumn = -1;
      lines[i] = maskKeepingNewlines(line);
    } else {
      // Everything else that carries text keeps the paragraph open, which is the
      // state the next line's first container marker has to interrupt. Headings
      // and thematic breaks (including a setext underline) are leaf blocks, a
      // blank line ends the paragraph, and the two predicates read the same
      // CR-normalized line `linePosition` classifies: `THEMATIC_BREAK_RE` is
      // anchored at the end of the line, so an underline `---\r` failed it and
      // kept a finished paragraph blocking the list that followed.
      //
      // A freshly opened item whose content sits four columns past its marker
      // starts with an indented code block instead, which is a leaf too.
      const indentedItemContent =
        markersPushed > 0 &&
        position.indent - containerColumn >= INDENTED_CODE_COLUMNS;
      if (
        position.body !== "" &&
        !indentedItemContent &&
        !ATX_HEADING_RE.test(boundary) &&
        !THEMATIC_BREAK_RE.test(boundary)
      ) {
        paragraphColumn = containerColumn;
        paragraphQuote = position.quoteDepth;
      } else {
        paragraphColumn = -1;
      }
    }
  }
  return lines.join("\n");
}

function maskInlineCode(markdown: string): string {
  // Only mask closed spans: an unclosed backtick run renders as literal text,
  // so a citation after it is a real, rendered link and must not be masked.
  // Pairing stays inside one inline span, because a span cannot reach past the
  // block boundary that ends its line; without that limit a stray backtick in
  // an earlier block steals the opener of a later span and mis-pairs both
  // directions. Chunk offsets tile the input, so occurrence indices stay aligned.
  const starts = inlineSpanStarts(markdown);
  if (starts.length === 1) {
    return markdown.replace(INLINE_CODE_SPAN_RE, maskKeepingNewlines);
  }
  return starts
    .map((start, i) =>
      markdown
        .slice(start, starts[i + 1] ?? markdown.length)
        .replace(INLINE_CODE_SPAN_RE, maskKeepingNewlines),
    )
    .join("");
}

// Offsets where a new inline span context starts, mirroring the delimiters the
// reasoning scanner in core/messages/utils.ts applies: blank lines (including a
// blockquote's empty continuation line), ATX headings, thematic breaks / setext
// underlines and interrupting list items. A heading or break ends a span on
// both sides of its own line; a list item only starts a new context, since its
// own wrapped lines continue the span. An ordered item interrupts only when it
// numbers 1, matching CommonMark.
function inlineSpanStarts(markdown: string): number[] {
  const lines = markdown.split("\n");
  const starts: number[] = [0];
  let offset = 0;
  let closesPrevious = false;
  for (const line of lines) {
    const compact = line.endsWith("\r") ? line.slice(0, -1) : line;
    const closes =
      ATX_HEADING_RE.test(compact) || THEMATIC_BREAK_RE.test(compact);
    if (
      closesPrevious ||
      closes ||
      BLANK_LINE_RE.test(compact) ||
      INTERRUPTING_LIST_RE.test(compact)
    ) {
      if (offset > 0 && offset !== starts[starts.length - 1]) {
        starts.push(offset);
      }
    }
    closesPrevious = closes;
    offset += line.length + 1;
  }
  return starts;
}

function maskKeepingNewlines(block: string): string {
  return block.replace(/[^\n]/g, " ");
}

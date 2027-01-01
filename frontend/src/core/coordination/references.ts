import { type TaskSummary } from "./types";

export const WORKER_REFERENCES_KWARG = "worker_references";
export const MAX_WORKER_REFERENCES = 8;
const MAX_WORKER_TITLE_LENGTH = 120;
const MAX_WORKER_MENTION_SPANS = 32;
const MAX_EDIT_SNAPSHOTS = 64;

export type WorkerMentionSpan = { start: number; end: number };

export type WorkerReference = {
  taskId: string;
  title: string;
  workerThreadId?: string;
  mentionSpans?: WorkerMentionSpan[];
};

export type WorkerReferencePayload = {
  task_id: string;
  title: string;
  worker_thread_id?: string;
  mention_spans?: WorkerMentionSpan[];
};

export function workerDisplayTitle(
  item: TaskSummary,
  fallback: string,
): string {
  const title = (item.task.title ?? item.task.objective)
    .replace(/\s+/g, " ")
    .trim();
  return (
    Array.from(title).slice(0, MAX_WORKER_TITLE_LENGTH).join("") || fallback
  );
}

export function workerIdLabel(taskId: string, sameTitleIds: string[]) {
  const shortId = taskId.slice(0, 8);
  return sameTitleIds.some((id) => id !== taskId && id.slice(0, 8) === shortId)
    ? taskId
    : shortId;
}

export function buildWorkerReferenceMetadata(
  references: readonly WorkerReference[],
): WorkerReferencePayload[] {
  const seen = new Set<string>();
  const result: WorkerReferencePayload[] = [];
  for (const reference of references) {
    if (
      !reference.taskId ||
      reference.taskId.length > 128 ||
      seen.has(reference.taskId)
    )
      continue;
    seen.add(reference.taskId);
    result.push({
      task_id: reference.taskId,
      title: reference.title,
      ...(reference.workerThreadId
        ? { worker_thread_id: reference.workerThreadId }
        : {}),
      ...(reference.mentionSpans?.length
        ? {
            mention_spans: reference.mentionSpans.slice(
              0,
              MAX_WORKER_MENTION_SPANS,
            ),
          }
        : {}),
    });
    if (result.length === MAX_WORKER_REFERENCES) break;
  }
  return result;
}

export function readWorkerReferences(
  additionalKwargs: Record<string, unknown> | undefined,
  text?: string,
): WorkerReference[] {
  const raw = additionalKwargs?.[WORKER_REFERENCES_KWARG];
  if (!Array.isArray(raw)) return [];
  // Older messages already store display offsets. Shift only when the editor
  // restores the original control text and the stored body is its suffix.
  const control = additionalKwargs?.model_control as
    | Record<string, unknown>
    | undefined;
  const offset = control?.worker_span_offset;
  const body = control?.execution_text;
  const restore =
    control?.version === 1 &&
    typeof offset === "number" &&
    Number.isSafeInteger(offset) &&
    offset > 0 &&
    text !== undefined &&
    text === control.original_text &&
    typeof body === "string" &&
    text.trimEnd().slice(offset) === body;
  const seen = new Set<string>();
  const references: WorkerReference[] = [];
  for (const entry of raw) {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry))
      continue;
    const { task_id, title, worker_thread_id, mention_spans } = entry as Record<
      string,
      unknown
    >;
    if (
      typeof task_id !== "string" ||
      !task_id ||
      task_id.length > 128 ||
      seen.has(task_id)
    )
      continue;
    seen.add(task_id);
    const label = typeof title === "string" ? title : "";
    const spans = readMentionSpans(mention_spans, restore ? body : text, label);
    references.push({
      taskId: task_id,
      title: label,
      ...(typeof worker_thread_id === "string" && worker_thread_id
        ? { workerThreadId: worker_thread_id }
        : {}),
      ...(spans.length ? { mentionSpans: spans } : {}),
    });
    if (references.length === MAX_WORKER_REFERENCES) break;
  }
  return restore
    ? shiftWorkerReferenceSpans(references, text, offset)
    : references;
}

function readMentionSpans(
  raw: unknown,
  text: string | undefined,
  title: string,
) {
  if (!Array.isArray(raw) || !title) return [];
  const spans: WorkerMentionSpan[] = [];
  for (const value of raw) {
    if (typeof value !== "object" || value === null) continue;
    const { start, end } = value as Partial<WorkerMentionSpan>;
    if (
      typeof start === "number" &&
      typeof end === "number" &&
      Number.isSafeInteger(start) &&
      Number.isSafeInteger(end) &&
      start >= 0 &&
      end - start === title.length + 1 &&
      (text === undefined || text.slice(start, end) === `@${title}`)
    ) {
      spans.push({ start, end });
    }
  }
  return spans
    .sort((a, b) => a.start - b.start)
    .filter(
      (span, index) => index === 0 || span.start >= spans[index - 1]!.end,
    );
}

function withMentionSpans(
  { mentionSpans: _spans, ...reference }: WorkerReference,
  mentionSpans: WorkerMentionSpan[],
): WorkerReference {
  return mentionSpans.length ? { ...reference, mentionSpans } : reference;
}

export function shiftWorkerReferenceSpans(
  references: readonly WorkerReference[],
  text: string,
  shift: number,
) {
  return references.map((ref) =>
    withMentionSpans(
      ref,
      (ref.mentionSpans ?? [])
        .map(({ start, end }) => ({ start: start + shift, end: end + shift }))
        .filter(
          ({ start, end }) =>
            start >= 0 && text.slice(start, end) === `@${ref.title}`,
        ),
    ),
  );
}

function overlaps(span: WorkerMentionSpan, other: WorkerMentionSpan) {
  return span.start < other.end && other.start < span.end;
}

const continuesLabel = /^[\p{L}\p{M}\p{N}_-]/u;

function scanMentions(text: string, titles: readonly string[]) {
  const labels = [...new Set(titles)]
    .filter(Boolean)
    .sort((a, b) => b.length - a.length)
    .map((title) => ({ title, label: `@${title}` }));
  const matches = new Map<string, WorkerMentionSpan[]>();
  let cursor = 0;
  for (const match of text.matchAll(/(?:^|[\s（(，,。:：])([*_~`]*)@/gu)) {
    const start = match.index + match[0].length - 1;
    if (start < cursor) continue;
    const closing = [...match[1]!].reverse().join("");
    for (const { title, label } of labels) {
      const end = start + label.length;
      if (!text.startsWith(label, start)) continue;
      if (
        continuesLabel.test(text.slice(end)) &&
        (!closing ||
          !text.startsWith(closing, end) ||
          continuesLabel.test(text.slice(end + closing.length)))
      )
        continue;
      const span = { start, end };
      const existing = matches.get(title);
      if (existing) existing.push(span);
      else matches.set(title, [span]);
      cursor = end;
      break;
    }
  }
  return matches;
}

function groupWorkers(references: readonly WorkerReference[]) {
  const groups = new Map<string, WorkerReference[]>();
  for (const ref of references) {
    const group = groups.get(ref.title);
    if (group) group.push(ref);
    else groups.set(ref.title, [ref]);
  }
  return groups;
}

function unclaimedSpans(spans: WorkerMentionSpan[], refs: WorkerReference[]) {
  return spans.filter((span) =>
    refs.every(
      (ref) => !ref.mentionSpans?.some((claimed) => overlaps(span, claimed)),
    ),
  );
}

type WorkerReferenceEditSnapshot = {
  references: WorkerReference[];
  ambiguous: WorkerReference[];
};

export type WorkerReferenceEdit = WorkerReferenceEditSnapshot & {
  text: string;
  labels: readonly string[];
  detachedTaskIds: Set<string>;
  explicitlyRemovedTaskIds: Set<string>;
  history: Map<string, WorkerReferenceEditSnapshot>;
};

function rememberWorkerReferenceEdit(
  state: WorkerReferenceEdit,
): WorkerReferenceEdit {
  const { text, references, ambiguous } = state;
  const history = new Map(state.history);
  if (!history.has(text) && history.size >= MAX_EDIT_SNAPSHOTS) {
    // Keep the original draft available even after a long editing session.
    const [, oldestEdit] = history.keys();
    if (oldestEdit !== undefined) history.delete(oldestEdit);
  }
  history.set(text, { references, ambiguous });
  return { ...state, history };
}

function otherMentionLabels(additionalKwargs?: Record<string, unknown>) {
  const labels = new Set<string>();
  const skills = additionalKwargs?.skill_references;
  const mentions = additionalKwargs?.extension_mentions;
  if (Array.isArray(skills)) {
    for (const name of skills) {
      if (typeof name === "string") labels.add(name);
    }
  }
  if (Array.isArray(mentions)) {
    for (const mention of mentions) {
      if (typeof mention?.label === "string") labels.add(mention.label);
    }
  }
  return labels;
}

export function startWorkerReferenceEdit(
  text: string,
  original: readonly WorkerReference[],
  additionalKwargs?: Record<string, unknown>,
): WorkerReferenceEdit {
  const valid = original.map((ref) =>
    withMentionSpans(ref, readMentionSpans(ref.mentionSpans, text, ref.title)),
  );
  const spans = valid
    .flatMap((ref) => ref.mentionSpans ?? [])
    .sort((a, b) => a.start - b.start);
  const exclusive = new Set<WorkerMentionSpan>();
  let maxEnd = 0;
  for (const [index, span] of spans.entries()) {
    if (
      span.start >= maxEnd &&
      span.end <= (spans[index + 1]?.start ?? Infinity)
    ) {
      exclusive.add(span);
    }
    maxEnd = Math.max(maxEnd, span.end);
  }
  const known = valid.map((ref) =>
    withMentionSpans(
      ref,
      (ref.mentionSpans ?? []).filter((span) => exclusive.has(span)),
    ),
  );
  const otherLabels = otherMentionLabels(additionalKwargs);
  const labels = original.map((ref) => ref.title);
  // A longer member label must not hide an authored worker from reselection.
  for (const label of otherLabels) {
    const competing = known.filter(
      ({ title }) =>
        title &&
        label.startsWith(title) &&
        !continuesLabel.test(label.slice(title.length)),
    );
    if (competing.length && competing.every((ref) => !ref.mentionSpans))
      labels.push(label);
  }
  const matches = scanMentions(text, labels);
  const references: WorkerReference[] = [];
  const ambiguous: WorkerReference[] = [];
  const detachedTaskIds = new Set<string>();
  for (const [title, group] of groupWorkers(known)) {
    const placed = group.filter((ref) => ref.mentionSpans);
    const unplaced = group.filter((ref) => !ref.mentionSpans);
    const free = unclaimedSpans(matches.get(title) ?? [], known);
    references.push(...placed);
    // A legacy ID alone does not identify which repeated label was selected.
    if (unplaced.length === 1 && free.length === 1 && !otherLabels.has(title)) {
      references.push(withMentionSpans(unplaced[0]!, free));
    } else if (free.length && free.length < unplaced.length) {
      ambiguous.push(...unplaced);
    } else if (!placed.length || free.length) {
      references.push(...unplaced);
      if (!free.length) {
        for (const ref of unplaced) detachedTaskIds.add(ref.taskId);
      }
    }
  }
  return {
    text,
    labels,
    references,
    ambiguous,
    detachedTaskIds,
    explicitlyRemovedTaskIds: new Set(),
    history: new Map([[text, { references, ambiguous }]]),
  };
}

function unchangedEdges(before: string, after: string) {
  const limit = Math.min(before.length, after.length);
  let prefix = 0;
  while (prefix < limit && before[prefix] === after[prefix]) prefix++;
  let suffix = 0;
  while (
    suffix < limit &&
    before[before.length - suffix - 1] === after[after.length - suffix - 1]
  )
    suffix++;
  const isLowSurrogate = (char: number) => char >= 0xdc00 && char <= 0xdfff;
  if (isLowSurrogate(before.charCodeAt(prefix))) prefix--;
  if (isLowSurrogate(before.charCodeAt(before.length - suffix))) suffix--;
  return { prefix, suffix, limit };
}

export function updateWorkerReferenceEdit(
  state: WorkerReferenceEdit,
  text: string,
  original: readonly WorkerReference[],
): WorkerReferenceEdit {
  if (text === state.text) return state;
  if (!original.length) return { ...state, text };
  const previous = state.history.get(text);
  if (previous) {
    const stillSelected = (ref: WorkerReference) =>
      !state.explicitlyRemovedTaskIds.has(ref.taskId);
    return {
      ...state,
      text,
      references: previous.references.filter(stillSelected),
      ambiguous: previous.ambiguous.filter(stillSelected),
    };
  }
  const before = state.text;
  const oldMatches = scanMentions(before, state.labels);
  const matches = scanMentions(text, state.labels);
  const { prefix, suffix, limit } = unchangedEdges(before, text);
  const delta = text.length - before.length;
  const references: WorkerReference[] = [];
  const ambiguous: WorkerReference[] = [];
  const groups = groupWorkers([...state.references, ...state.ambiguous]);
  const placements = [...groups].map(([title, group]) => {
    // Two deletions can yield the same text when the shared ends overlap.
    const previous = oldMatches.get(title) ?? [];
    const multipleMentions = group.length > 1 || previous.length > 1;
    const stablePrefix = multipleMentions
      ? Math.min(prefix, limit - suffix)
      : prefix;
    const stableSuffixStart =
      before.length -
      (multipleMentions ? Math.min(suffix, limit - prefix) : suffix);
    const hasAnchor = (context: string) => /[\p{L}\p{N}]/u.test(context);
    const current = matches.get(title) ?? [];
    const placed: WorkerReference[] = [];
    const missing: WorkerReference[] = [];
    for (const ref of group) {
      const preserved = (ref.mentionSpans ?? []).flatMap(({ start, end }) => {
        let shift: number;
        if (
          end <= stablePrefix &&
          (!multipleMentions ||
            hasAnchor(before.slice(0, start) + before.slice(end, stablePrefix)))
        ) {
          shift = 0;
        } else if (
          start >= stableSuffixStart &&
          (!multipleMentions ||
            hasAnchor(
              before.slice(stableSuffixStart, start) + before.slice(end),
            ))
        ) {
          shift = delta;
        } else {
          return [];
        }
        const next = { start: start + shift, end: end + shift };
        const sameSpan = (span: WorkerMentionSpan) =>
          span.start === next.start && span.end === next.end;
        if (current.some(sameSpan)) return [next];
        // Preserve authored tokens beside unchanged text on either edge.
        if (
          !previous.some((span) => span.start === start && span.end === end) &&
          (start === 0 || before[start - 1] === text[next.start - 1]) &&
          before[end] === text[next.end]
        )
          return [next];
        return [];
      });
      if (preserved.length)
        placed.push(
          withMentionSpans(ref, readMentionSpans(preserved, text, title)),
        );
      else missing.push(withMentionSpans(ref, []));
    }
    return { title, group, previous, current, placed, missing };
  });
  // An authored span may overlap a longer scanned title from another group.
  const claimed = placements.flatMap(({ placed }) => placed);
  for (const {
    title,
    group,
    previous,
    current,
    placed,
    missing,
  } of placements) {
    references.push(...placed);
    const hadSpans = group.some((ref) => ref.mentionSpans);
    const pending = state.ambiguous.some((ref) => ref.title === title);
    const free = unclaimedSpans(current, claimed);
    if (!hadSpans && !previous.length && !pending) {
      references.push(
        ...missing.filter((ref) => state.detachedTaskIds.has(ref.taskId)),
      );
    } else if (free.length && missing.length) {
      const competingMatches = hadSpans
        ? group.length > 1 ||
          free.length > 1 ||
          unclaimedSpans(previous, state.references).length > 0
        : current.length < previous.length;
      if (pending || free.length < missing.length || competingMatches) {
        ambiguous.push(...missing);
      } else if (hadSpans) {
        references.push(withMentionSpans(missing[0]!, free));
      } else {
        references.push(...missing);
      }
    }
  }
  return rememberWorkerReferenceEdit({ ...state, text, references, ambiguous });
}

export function selectableWorkerReferences(
  state: WorkerReferenceEdit,
  original: readonly WorkerReference[],
): {
  reference: WorkerReference;
  span?: WorkerMentionSpan;
  occurrence?: number;
}[] {
  const matches = scanMentions(state.text, state.labels);
  return original.flatMap((reference) => {
    if (state.references.some((ref) => ref.taskId === reference.taskId))
      return [];
    const occurrences = matches.get(reference.title) ?? [];
    const free = unclaimedSpans(occurrences, state.references);
    if (!free.length)
      return state.detachedTaskIds.has(reference.taskId) ? [{ reference }] : [];
    return free.map((span) => ({
      reference,
      span,
      ...(occurrences.length > 1
        ? { occurrence: occurrences.indexOf(span) + 1 }
        : {}),
    }));
  });
}

export function removeEditedWorkerReference(
  state: WorkerReferenceEdit,
  taskId: string,
): WorkerReferenceEdit {
  return {
    ...state,
    references: state.references.filter((ref) => ref.taskId !== taskId),
    explicitlyRemovedTaskIds: new Set([
      ...state.explicitlyRemovedTaskIds,
      taskId,
    ]),
  };
}

export function keepEditedWorkerMentionsAsText(
  state: WorkerReferenceEdit,
): WorkerReferenceEdit {
  return rememberWorkerReferenceEdit({
    ...state,
    ambiguous: [],
    explicitlyRemovedTaskIds: new Set([
      ...state.explicitlyRemovedTaskIds,
      ...state.ambiguous.map((ref) => ref.taskId),
    ]),
  });
}

export function selectEditedWorkerReference(
  state: WorkerReferenceEdit,
  reference: WorkerReference,
  span: WorkerMentionSpan | undefined,
  original: readonly WorkerReference[],
): WorkerReferenceEdit {
  const explicitlyRemovedTaskIds = new Set(state.explicitlyRemovedTaskIds);
  explicitlyRemovedTaskIds.delete(reference.taskId);
  const next = {
    ...state,
    explicitlyRemovedTaskIds,
    references: [
      ...state.references,
      withMentionSpans(reference, span ? [span] : []),
    ],
  };
  const selectable = selectableWorkerReferences(next, original);
  const ambiguous = state.ambiguous.filter((ref) =>
    selectable.some(
      (option) => option.span && option.reference.taskId === ref.taskId,
    ),
  );
  return rememberWorkerReferenceEdit({ ...next, ambiguous });
}

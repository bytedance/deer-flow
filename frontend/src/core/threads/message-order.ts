/**
 * Trusted ordering for the merged chat message view.
 *
 * A normalized identity carries two independent facts, tracked separately:
 *
 * - latest visible content: live copies refresh history copies, but a hidden
 *   checkpoint control message never overwrites a visible user turn;
 * - trusted position: a valid `deerflow_seq` stamped by the current thread's
 *   REST feed or by server-stamped state/live frames. Only positive safe
 *   integers qualify; a missing or invalid value never overwrites a known
 *   one, and several trusted values for one identity converge to the
 *   earliest feed position (mirroring the backend `get_message_seqs`
 *   earliest-seq-wins rule).
 *
 * Ordering uses a skeleton of every identity with a trusted seq, sorted by
 * position, and weaves segments without seq around shared-identity anchors
 * exactly as before: internal segment order is preserved, a segment goes
 * before its next anchor. Live-only positioned entries within the loaded
 * window also anchor trailing segments; rescued prefixes before that window
 * leave new steps at the tail. Conflicting speculative constraints lose to
 * the skeleton. `deerflow_seq` is server-owned display metadata — it is
 * never written back into a checkpoint by the client.
 *
 * This module is pure: no React, no caches, no per-thread state. Callers
 * scope inputs to the current thread, so switching threads, branching, or
 * replaying cannot inherit positions.
 */
import type { Message } from "@langchain/langgraph-sdk";

import { getMessageRunId } from "../messages/run-duration";
import { getToolCalls } from "../messages/tool-calls";
import { indexToolResults } from "../messages/tool-result";
import { hasSubagent, isHiddenFromUIMessage } from "../messages/utils";
import { SKILL_USAGES_KEY } from "../skills/usage";
import { parseSubtaskResult } from "../tasks/subtask-result";

// Thread-global feed position, attached by the backend to history rows and to
// `values` frame messages it has already persisted. Mirrors MESSAGE_SEQ_KEY in
// `deerflow/runtime/events/message_identity.py`.
export const MESSAGE_SEQ_KEY = "deerflow_seq";

// Checkpoint ordering evidence on a locally restored input. A server echo
// with its own seq takes precedence over this fallback.
const RECOVERED_INPUT_SEQ = Symbol("recovered input sequence");
type RecoveredInput = Message & { [RECOVERED_INPUT_SEQ]?: number };

export function withRecoveredInputSeq(message: Message, seq: number): Message {
  const recovered: RecoveredInput = { ...message, [RECOVERED_INPUT_SEQ]: seq };
  return recovered;
}

const INJECTED_USER_MESSAGE_ID_SUFFIX = "__user";

export function messageIdentity(message: Message): string | undefined {
  // Providers can reuse tool_call_id across runs and assistant turns. The
  // journal assigns result ids before persistence so feed/checkpoint copies
  // share one identity. Legacy id-less results must not collapse by call id.
  if (typeof message.id === "string" && message.id.length > 0) {
    // DynamicContextMiddleware replaces the submitted HumanMessage(id=X) with
    // a hidden SystemMessage(id=X) and the real HumanMessage(id=X__user).
    // Treat those human copies as one UI message so a committed render ledger
    // cannot retain X beside the later checkpoint copy X__user.
    const messageId =
      message.type === "human" &&
      message.id.endsWith(INJECTED_USER_MESSAGE_ID_SUFFIX)
        ? message.id.slice(0, -INJECTED_USER_MESSAGE_ID_SUFFIX.length) ||
          message.id
        : message.id;
    return `message:${messageId}`;
  }
  return undefined;
}

/** A seq is trustworthy only as a positive safe integer. */
export function isValidMessageSeq(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
}

/** Thread-global feed position, when the message carries a trustworthy one. */
export function trustedMessageSeq(message: Message): number | undefined {
  const seq = message.additional_kwargs?.[MESSAGE_SEQ_KEY];
  return isValidMessageSeq(seq) ? seq : undefined;
}

export function taskRunId(message: Message): string | undefined {
  const raw = getMessageRunId(message) ?? message.additional_kwargs?.run_id;
  return typeof raw === "string" && raw.length > 0 ? raw : undefined;
}

// If both the pending slot and Steer metadata are missing, only preserve
// the adjacent live task when REST anchors its prompt to the active run.
// This is display evidence only, never a run ID for fetching task steps.
export function isUnmarkedTaskInput(
  activeRunId: string | undefined,
  prompt: Message | undefined,
  dispatch: Message | undefined,
  input: Message | undefined,
): boolean {
  return (
    !!activeRunId &&
    prompt?.type === "human" &&
    getMessageRunId(prompt) === activeRunId &&
    trustedMessageSeq(prompt) !== undefined &&
    dispatch?.type === "ai" &&
    !taskRunId(dispatch) &&
    trustedMessageSeq(dispatch) === undefined &&
    hasSubagent(dispatch) &&
    input?.type === "human" &&
    !input.additional_kwargs?.run_input_id &&
    !taskRunId(input) &&
    trustedMessageSeq(input) === undefined
  );
}

// A checkpoint can retain the pending tool message even after the feed
// publishes a terminal result. History rows carry run IDs on their wrappers.
export function isStaleTaskPlaceholder(
  result: Message,
  candidate: Message,
  resultRunId = taskRunId(result),
  candidateRunId = taskRunId(candidate),
): boolean {
  return (
    candidate.type === "tool" &&
    candidate.additional_kwargs?.subagent_pending === true &&
    result.type === "tool" &&
    result.additional_kwargs?.subagent_pending !== true &&
    !!result.id &&
    result.id === candidate.id &&
    !!result.tool_call_id &&
    result.tool_call_id === candidate.tool_call_id &&
    // Older copies can both lack a run ID. A one-sided ID must not match.
    resultRunId === candidateRunId &&
    parseSubtaskResult("", result.additional_kwargs).status !== "in_progress"
  );
}

/**
 * A page may start with results interleaved with later calls, while only
 * the checkpoint still has the dispatch and its pending slots. Project
 * results into those slots for display without changing the seq ledger.
 */
export function groupCheckpointTaskResults(
  merged: Message[],
  checkpoint: Message[],
): Message[] {
  if (
    !checkpoint.some(
      (m) =>
        m.additional_kwargs?.subagent_pending === true ||
        m.additional_kwargs?.run_input_id,
    )
  ) {
    return merged;
  }
  const byId = new Map(merged.map((m) => [m.id, m]));
  const groups = new Map<Message, Message[]>();
  const moved = new Set<Message>();
  for (const [index, tools] of indexToolResults(checkpoint)) {
    const source = checkpoint[index]!;
    const dispatch = source.id && byId.get(source.id);
    if (
      !dispatch ||
      dispatch.type !== "ai" ||
      trustedMessageSeq(dispatch) !== undefined
    )
      continue;
    let next = index + 1;
    while (checkpoint[next]?.type === "tool") next++;
    const input = checkpoint[next];
    const steer = input?.type === "human" && input.id && byId.get(input.id);
    if (
      !input?.additional_kwargs?.run_input_id &&
      !tools.some((slot) => slot.additional_kwargs?.subagent_pending === true)
    )
      continue;
    const calls = getToolCalls(dispatch);
    const taskIds = new Set(
      calls.filter((call) => call.name === "task").map((call) => call.id),
    );
    if (!taskIds.size) continue;
    const siblings = new Set(
      calls.filter((call) => call.name !== "task").map((call) => call.id),
    );
    const run = taskRunId(dispatch);
    const results = new Set<Message>();
    let hasTask = false;
    for (const slot of tools) {
      if (slot.type !== "tool" || !slot.id) continue;
      const isTask = taskIds.has(slot.tool_call_id);
      if (!isTask && !siblings.has(slot.tool_call_id)) continue;
      const result = byId.get(slot.id);
      if (
        !result ||
        moved.has(result) ||
        result.type !== "tool" ||
        result.tool_call_id !== slot.tool_call_id
      )
        continue;
      if (
        slot.additional_kwargs?.subagent_pending === true &&
        result.additional_kwargs?.subagent_pending !== true &&
        !isStaleTaskPlaceholder(result, slot)
      )
        continue;
      if (taskRunId(slot) && taskRunId(slot) !== taskRunId(result)) continue;
      if (run && run !== taskRunId(result)) continue;
      results.add(result);
      if (isTask) hasTask = true;
      else siblings.delete(slot.tool_call_id);
    }
    if (!hasTask) continue;
    // Steer bounds the group even if a delayed result sorted the dispatch
    // after it. Keep the dispatch in place if a sibling cannot move with it.
    const anchor =
      siblings.size === 0 &&
      steer &&
      steer.type === "human" &&
      !isHiddenFromUIMessage(steer)
        ? steer
        : dispatch;
    groups.set(anchor, [dispatch, ...results]);
    moved.add(dispatch);
    for (const result of results) moved.add(result);
  }
  if (!moved.size) return merged;
  const display: Message[] = [];
  for (const message of merged) {
    const group = groups.get(message);
    if (group) display.push(...group);
    if (!moved.has(message)) display.push(message);
  }
  return display;
}

export function dedupeMessagesByIdentity(messages: Message[]): Message[] {
  const lastIndexByIdentity = new Map<string, number>();
  const lastVisibleIndexByIdentity = new Map<string, number>();
  const rekeyedHumanPosition = new Map<string, number>();

  // This is a UI-display dedupe rule, not a general LangChain message-stream
  // contract. Hidden messages that share an identity with a visible message are
  // treated as control messages for this merged view; hidden messages carrying
  // independent tracing/task semantics should use a distinct id or a custom
  // stream/state channel instead of relying on message dedupe preservation.
  const preservedTurnDurations = new Map<string, number>();
  messages.forEach((message, index) => {
    const identity = messageIdentity(message);
    if (identity) {
      const previousVisible = lastVisibleIndexByIdentity.get(identity);
      const previous = previousVisible ?? lastIndexByIdentity.get(identity);
      if (
        previous !== undefined &&
        isStaleTaskPlaceholder(messages[previous]!, message)
      ) {
        return;
      }
      lastIndexByIdentity.set(identity, index);
      if (!isHiddenFromUIMessage(message)) {
        if (
          message.type === "human" &&
          previousVisible !== undefined &&
          messages[previousVisible]?.type === "human" &&
          messages[previousVisible]?.id !== message.id
        ) {
          // Put the rekeyed echo's content in the existing turn's slot.
          rekeyedHumanPosition.set(
            identity,
            rekeyedHumanPosition.get(identity) ?? previousVisible,
          );
        }
        lastVisibleIndexByIdentity.set(identity, index);
      }
      if (message.additional_kwargs?.turn_duration !== undefined) {
        preservedTurnDurations.set(
          identity,
          message.additional_kwargs.turn_duration as number,
        );
      }
    }
  });

  return messages
    .filter((message, index) => {
      const identity = messageIdentity(message);
      if (!identity) {
        return true;
      }
      const visibleIndex = lastVisibleIndexByIdentity.get(identity);
      if (visibleIndex !== undefined) {
        return (rekeyedHumanPosition.get(identity) ?? visibleIndex) === index;
      }
      return lastIndexByIdentity.get(identity) === index;
    })
    .map((anchor) => {
      const identity = messageIdentity(anchor);
      const visibleIndex = identity
        ? lastVisibleIndexByIdentity.get(identity)
        : undefined;
      const message =
        visibleIndex === undefined ? anchor : messages[visibleIndex]!;
      if (
        identity &&
        preservedTurnDurations.has(identity) &&
        message.additional_kwargs?.turn_duration === undefined
      ) {
        return {
          ...message,
          additional_kwargs: {
            ...message.additional_kwargs,
            turn_duration: preservedTurnDurations.get(identity),
          },
        } as Message;
      }
      return message;
    });
}

/**
 * Insert messages carrying a trusted seq into an already-ordered list at
 * their position. Entries without a trustworthy position are never moved to
 * accommodate an insertion, and an *inserted* message whose seq exceeds every
 * known position keeps the established tail. Shared by mergeMessages'
 * callers that overlay rescued messages onto canonical history, so the seq
 * skeleton always outranks anchor guesses.
 */
export function insertByTrustedSeq(
  base: Message[],
  positioned: Message[],
): Message[] {
  if (positioned.length === 0) {
    return base;
  }
  const sorted = [...positioned].sort(
    (left, right) =>
      (trustedMessageSeq(left) ?? Number.POSITIVE_INFINITY) -
      (trustedMessageSeq(right) ?? Number.POSITIVE_INFINITY),
  );
  const result: Message[] = [];
  let next = 0;
  for (const message of base) {
    const seq = trustedMessageSeq(message);
    if (seq !== undefined) {
      while (
        next < sorted.length &&
        (trustedMessageSeq(sorted[next]!) ?? Number.POSITIVE_INFINITY) < seq
      ) {
        result.push(sorted[next]!);
        next += 1;
      }
    }
    result.push(message);
  }
  while (next < sorted.length) {
    result.push(sorted[next]!);
    next += 1;
  }
  return result;
}

type PositionedMessage = {
  message: Message;
  // Tuple sort key. Seq-positioned entries sit at [seq, 0]; everything else
  // anchors to a positioned neighbour (see mergeMessages). Equal keys fall
  // back to insertion order via the stable sort, which keeps a no-seq
  // segment's internal order without extra key spacing.
  major: number;
  minor: number;
};

/**
 * Merge canonical history, the live checkpoint tail, and optimistic messages
 * into one display list.
 *
 * Steps (design §4.2):
 * 1. Content and position are merged per identity: the freshest visible copy
 *    supplies content, the earliest valid seq supplies the trusted position.
 * 2. Every identity with a trusted seq joins an ascending skeleton — covering
 *    rows before the loaded window, gaps inside it, rows after it, and the
 *    no-shared-identity case alike (this replaces the old canonicalMinSeq
 *    local rule, which could not place a window-internal gap: R4).
 * 3. Live-only messages without a seq keep the existing anchor weaving: a
 *    pending segment goes before its next shared or positioned anchor. A
 *    trailing segment follows its last live-only positioned anchor unless
 *    that anchor predates the loaded window; otherwise it keeps the tail.
 *    Its internal order is untouched.
 * 4. When a speculative anchor and the skeleton disagree, the skeleton wins;
 *    established seq order is never reversed to fit a no-seq segment.
 *
 * Content replacement keeps trusted ordering metadata (R3): a live copy
 * without a seq refreshes the text but inherits the known position, run_id,
 * and turn_duration instead of resetting them.
 *
 * Runs in O(n log n) per structural change: identity lookups are Map/Set and
 * the single sort happens once per merged snapshot, not per token.
 */
export function mergeMessages(
  historyMessages: Message[],
  threadMessages: Message[],
  optimisticMessages: Message[],
): Message[] {
  // Pass 1: per-identity trusted position and the historical metadata worth
  // preserving. The earliest valid seq across copies wins; a hidden control
  // copy only contributes a position when no visible copy carries one, so a
  // re-keyed reminder can never drag the visible user turn to its own row.
  const visibleSeqByIdentity = new Map<string, number>();
  const anySeqByIdentity = new Map<string, number>();
  const recoveredInputSeqByIdentity = new Map<string, number>();
  const savedTurnDurations = new Map<string, number>();
  const savedRunIds = new Map<string, string>();
  const savedSkillUsages = new Map<string, unknown[]>();
  const collectTrustedSeq = (message: Message) => {
    const identity = messageIdentity(message);
    if (!identity) {
      return;
    }
    const recoveredSeq = (message as RecoveredInput)[RECOVERED_INPUT_SEQ];
    if (recoveredSeq !== undefined) {
      const known = recoveredInputSeqByIdentity.get(identity) ?? recoveredSeq;
      recoveredInputSeqByIdentity.set(identity, Math.min(known, recoveredSeq));
    }
    const seq = trustedMessageSeq(message);
    if (seq === undefined) {
      return;
    }
    const known = anySeqByIdentity.get(identity);
    if (known === undefined || seq < known) {
      anySeqByIdentity.set(identity, seq);
    }
    if (!isHiddenFromUIMessage(message)) {
      const knownVisible = visibleSeqByIdentity.get(identity);
      if (knownVisible === undefined || seq < knownVisible) {
        visibleSeqByIdentity.set(identity, seq);
      }
    }
  };
  const trustedSeqOf = (identity: string | undefined) =>
    identity === undefined
      ? undefined
      : (visibleSeqByIdentity.get(identity) ?? anySeqByIdentity.get(identity));
  const positionOf = (identity: string | undefined) =>
    trustedSeqOf(identity) ??
    (identity === undefined
      ? undefined
      : recoveredInputSeqByIdentity.get(identity));
  for (const message of historyMessages) {
    collectTrustedSeq(message);
    const identity = messageIdentity(message);
    const runId = getMessageRunId(message);
    if (identity && runId) {
      savedRunIds.set(identity, runId);
    }
    if (
      identity &&
      Array.isArray(message.additional_kwargs?.[SKILL_USAGES_KEY])
    ) {
      savedSkillUsages.set(
        identity,
        message.additional_kwargs[SKILL_USAGES_KEY],
      );
    }
    if (identity && message.additional_kwargs?.turn_duration !== undefined) {
      savedTurnDurations.set(
        identity,
        message.additional_kwargs.turn_duration as number,
      );
    }
  }
  for (const message of threadMessages) {
    collectTrustedSeq(message);
  }

  const canonical = dedupeMessagesByIdentity(historyMessages);
  const live = dedupeMessagesByIdentity(threadMessages);
  const canonicalByIdentity = new Map(
    canonical.flatMap((message) => {
      const identity = messageIdentity(message);
      return identity ? [[identity, message] as const] : [];
    }),
  );

  // Pass 2: walk the live tail. Shared identities are ordering anchors and
  // may replace the canonical content; live-only messages with a trusted seq
  // join the skeleton; the rest accumulate into no-seq segments woven before
  // their next shared anchor.
  const replacementByIdentity = new Map<string, Message>();
  const beforeAnchor = new Map<string, Message[]>();
  const skeletonLive: Message[] = [];
  let pending: Message[] = [];
  let trailingAnchorSeq: number | undefined;
  for (const message of live) {
    const identity = messageIdentity(message);
    const canonicalMessage = identity
      ? canonicalByIdentity.get(identity)
      : undefined;
    if (identity && canonicalMessage) {
      if (pending.length > 0) {
        beforeAnchor.set(identity, [
          ...(beforeAnchor.get(identity) ?? []),
          ...pending,
        ]);
      }
      pending = [];
      trailingAnchorSeq = undefined;
      // A hidden checkpoint control message must not replace a visible
      // canonical user turn that happens to reuse its identity. Keep stale
      // task placeholders as ordering anchors only.
      if (
        (!isHiddenFromUIMessage(message) ||
          isHiddenFromUIMessage(canonicalMessage)) &&
        !isStaleTaskPlaceholder(canonicalMessage, message)
      ) {
        replacementByIdentity.set(identity, message);
      }
      continue;
    }
    const position = positionOf(identity);
    if (identity && position !== undefined) {
      // A positioned live-only result also anchors its preceding steps.
      beforeAnchor.set(identity, pending);
      pending = [];
      skeletonLive.push(message);
      trailingAnchorSeq = position;
      continue;
    }
    pending.push(message);
  }
  // Only a live-only positioned anchor can pull trailing steps into a gap.
  // After a shared anchor, preserve canonical source order before the tail.
  const trailingPending = pending;

  // Pass 3: position canonical entries. A canonical entry without a trusted
  // seq stays in its established position relative to the previous
  // seq-positioned entry (or at the front when none exists yet).
  const entries: PositionedMessage[] = [];
  let minorCounter = 0;
  let previousCanonicalSeq = 0;
  let firstCanonicalSeq = Number.POSITIVE_INFINITY;
  for (const message of canonical) {
    const identity = messageIdentity(message);
    const seq = positionOf(identity);
    let major: number;
    let minor: number;
    if (seq !== undefined) {
      major = seq;
      minor = 0;
      previousCanonicalSeq = seq;
      firstCanonicalSeq = Math.min(firstCanonicalSeq, seq);
    } else {
      major = previousCanonicalSeq;
      minor = ++minorCounter;
    }
    if (identity) {
      // A no-seq segment known to precede this anchor sorts immediately
      // before it; stable sort keeps the segment's internal order.
      const segment = beforeAnchor.get(identity);
      if (segment) {
        for (const segmentMessage of segment) {
          entries.push({
            message: segmentMessage,
            major,
            minor: minor - 0.5,
          });
        }
      }
    }
    const replacement = identity
      ? replacementByIdentity.get(identity)
      : undefined;
    entries.push({ message: replacement ?? message, major, minor });
  }
  for (const message of skeletonLive) {
    const seq = positionOf(messageIdentity(message));
    if (seq !== undefined) {
      for (const segmentMessage of beforeAnchor.get(
        messageIdentity(message)!,
      ) ?? []) {
        entries.push({ message: segmentMessage, major: seq, minor: -0.5 });
      }
      entries.push({ message, major: seq, minor: 0 });
    }
  }
  // A rescued early input may precede an unloaded history gap while its
  // followers belong to the new run (#4666). Keep those followers at the
  // tail; within the loaded window, keep trailing steps beside their result.
  const trailingMajor =
    trailingAnchorSeq !== undefined && trailingAnchorSeq >= firstCanonicalSeq
      ? trailingAnchorSeq
      : Number.POSITIVE_INFINITY;
  for (const message of trailingPending) {
    entries.push({ message, major: trailingMajor, minor: 0.5 });
  }
  for (const message of optimisticMessages) {
    entries.push({
      message,
      major: Number.POSITIVE_INFINITY,
      minor: ++minorCounter,
    });
  }

  const ordered = entries
    .slice()
    .sort((left, right) => left.major - right.major || left.minor - right.minor)
    .map((entry) => entry.message);

  const merged = dedupeMessagesByIdentity(ordered);

  // Pass 4: re-attach trusted ordering metadata that content replacement
  // dropped. A missing or invalid seq never overwrites the known position;
  // other additional_kwargs, run_id, and turn_duration of the winning content
  // copy ride along untouched.
  return merged.map((message) => {
    const identity = messageIdentity(message);
    if (!identity) {
      return message;
    }
    const trustedSeq = trustedSeqOf(identity);
    const recoveredSeq = recoveredInputSeqByIdentity.get(identity);
    const positionedMessage =
      trustedSeq === undefined &&
      recoveredSeq !== undefined &&
      (message as RecoveredInput)[RECOVERED_INPUT_SEQ] !== recoveredSeq
        ? withRecoveredInputSeq(message, recoveredSeq)
        : message;
    const shouldRestoreSeq =
      trustedSeq !== undefined && trustedMessageSeq(message) !== trustedSeq;
    // A pending task carries its own run in additional_kwargs. Do not
    // overwrite that association with a historical run on the next merge.
    const runIdToRestore =
      message.type === "tool" &&
      message.additional_kwargs?.subagent_pending === true
        ? (taskRunId(message) ?? savedRunIds.get(identity))
        : savedRunIds.get(identity);
    const shouldRestoreRunId =
      runIdToRestore !== undefined && !getMessageRunId(message);
    const shouldRestoreTurnDuration =
      savedTurnDurations.has(identity) &&
      message.additional_kwargs?.turn_duration === undefined;
    const shouldRestoreSkillUsages =
      savedSkillUsages.has(identity) &&
      message.additional_kwargs?.[SKILL_USAGES_KEY] === undefined;
    if (
      !shouldRestoreSeq &&
      !shouldRestoreRunId &&
      !shouldRestoreTurnDuration &&
      !shouldRestoreSkillUsages
    ) {
      return positionedMessage;
    }
    return {
      ...positionedMessage,
      ...(shouldRestoreRunId ? { run_id: runIdToRestore } : {}),
      additional_kwargs: {
        ...message.additional_kwargs,
        ...(shouldRestoreSeq ? { [MESSAGE_SEQ_KEY]: trustedSeq } : {}),
        ...(shouldRestoreTurnDuration
          ? { turn_duration: savedTurnDurations.get(identity) }
          : {}),
        ...(shouldRestoreSkillUsages
          ? { [SKILL_USAGES_KEY]: savedSkillUsages.get(identity) }
          : {}),
      },
    } as Message;
  });
}

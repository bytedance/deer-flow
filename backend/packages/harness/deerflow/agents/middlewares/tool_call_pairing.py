"""AI/tool pairing rules for the model request and the summary source.

Two readers must agree on which ``ToolMessage`` answers which tool call: the
request repair in ``DanglingToolCallMiddleware``, which keeps strict providers
from rejecting a replay, and the summarizer, which renders a slice of history as
text and would otherwise read a bare call or an unattributed result as a
conversation that never happened that way.

The request path currently keeps its own inline copy of the pairing primitives
in ``dangling_tool_call_middleware.py``, so in production only the summarization
middleware imports this module. Any change to the shared ID, tool-name or
absent-id rules must be mirrored in both files, or the request reader and the
summary reader will disagree on the same history.

``pair_tool_call_history`` returns the repaired transcript. The summarization
middleware renders it into the source text it hands to the summary model; the
request path applies the same rules through its own copy. Neither path writes
the repair back to the checkpoint: state keeps the results exactly as the tools
produced them.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from dataclasses import dataclass

from langchain_core.messages import ToolMessage

logger = logging.getLogger(__name__)

# Workaround for issue #2894: malformed write_file calls can carry huge Markdown
# payloads in invalid tool-call args. Keep recovery error details short so the
# synthetic ToolMessage does not echo large or malformed content back to the model.
_MAX_RECOVERY_ERROR_DETAIL_LEN = 500
_UNKNOWN_TOOL_NAME = "unknown_tool"
_EMPTY_TOOL_NAME_ERROR = "Tool call could not be executed because its name was missing or empty."
_SYNTHETIC_TOOL_CALL_ID_PREFIX = "deerflow_synthetic_tool_call_"

# Middleware producers spell an absent provider ID differently: "" is the canonical
# spelling, but ``str(tool_call.get("id", ""))`` yields "None" once the key is present
# with a null value. The artifact/deferred/knowledge middlewares fall back to
# "missing_tool_call_id", the sandbox audit middleware to "missing_id", and the
# read-before-write and harness-guard middlewares to "missing-tool-call-id" and
# "missing-id". They all answer the same call, so pairing treats them alike.
_ABSENT_TOOL_CALL_ID_SPELLINGS = frozenset({"None", "missing_id", "missing_tool_call_id", "missing-id", "missing-tool-call-id"})


def _canonical_tool_call_id(tool_call_id: object) -> object:
    """Return one value for every spelling middleware uses for "this call had no ID"."""
    return "" if _absent_tool_call_id(tool_call_id) else tool_call_id


def _absent_tool_call_id(tool_call_id: object) -> bool:
    """Whether an ID is missing in any spelling: null, blank, or a producer sentinel."""
    if not _valid_tool_call_id(tool_call_id):
        return True
    return isinstance(tool_call_id, str) and tool_call_id in _ABSENT_TOOL_CALL_ID_SPELLINGS


def _same_tool_call_id(left: object, right: object) -> bool:
    return _canonical_tool_call_id(left) == _canonical_tool_call_id(right)


def _valid_tool_name(name: object) -> bool:
    return isinstance(name, str) and bool(name.strip())


def _valid_tool_call_id(tool_call_id: object) -> bool:
    return isinstance(tool_call_id, str) and bool(tool_call_id.strip())


def _tool_call_name(tool_call: dict) -> object:
    """Return a call's declared name, mirroring message_tool_calls' raw-payload fallback."""
    name = tool_call.get("name")
    if _valid_tool_name(name):
        return name
    function = tool_call.get("function")
    return function.get("name") if isinstance(function, dict) else name


def _names_can_pair(call_name: object, result_name: object) -> bool:
    """Whether a result's name contradicts a call's name.

    Either side may legitimately be missing (the empty-name sibling recovery exists
    for exactly that), and a missing name cannot contradict anything — only two
    usable names that differ rule the pairing out.
    """
    if not _valid_tool_name(call_name) or not _valid_tool_name(result_name):
        return True
    return call_name.strip() == result_name.strip()


def _relabel_tool_call_ids(tool_calls: list, msg_index: int, source: str) -> tuple[list, list[dict], bool]:
    """Replace malformed ids in one tool-call list with stable synthetic ids.

    The id is derived from the call's position so both the pairing pass and the
    model-bound message agree on it without threading state between them.

    Returns the rewritten list, one ``{original, synthetic, name, executable}`` claim
    entry per relabelled call, and whether anything changed. The executable flag
    breaks ties between equally strong name matches.
    """
    relabeled: list = []
    assigned: list[dict] = []
    changed = False
    for position, tool_call in enumerate(tool_calls):
        if not isinstance(tool_call, dict) or _valid_tool_call_id(tool_call.get("id")):
            relabeled.append(tool_call)
            continue
        synthetic = f"{_SYNTHETIC_TOOL_CALL_ID_PREFIX}{msg_index}_{source}_{position}"
        relabeled.append({**tool_call, "id": synthetic})
        changed = True
        assigned.append(
            {
                "original": tool_call.get("id"),
                "synthetic": synthetic,
                "name": _tool_call_name(tool_call),
                "executable": source != "invalid",
            }
        )
    return relabeled, assigned, changed


def _turn_malformed_result_count(messages: list, start: int) -> int:
    """Count the unpaired results issued by the turn opened at ``start``."""
    count = 0
    for msg in messages[start + 1 :]:
        if getattr(msg, "type", None) == "ai":
            break
        if isinstance(msg, ToolMessage) and _absent_tool_call_id(msg.tool_call_id):
            count += 1
    return count


def _claim_synthetic_id(open_calls: list[dict], result: ToolMessage, positional: bool) -> str | None:
    """Consume the open malformed call that ``result`` answers, returning its new id.

    Malformed originals are all equally empty, so they cannot identify their own
    result; ``open_calls`` is already scoped to the issuing turn. Within that turn the
    result's name narrows the candidates. An exact name match takes precedence
    over candidates with missing names. Within the same name-match priority,
    executable calls take precedence so an invalid same-name sibling cannot
    steal or block their result (#7821). A persisted ToolMessage can still pair
    with an invalid call (#2894). Among the remaining candidates:

    * one compatible call — its name, or being the turn's only call, identifies it;
    * several compatible calls — position identifies them, but only while ``positional``
      holds, i.e. every open call in the turn has a result. Identical parallel calls
      (two ``bash``) are distinguishable by nothing else, and order here is a
      construction guarantee rather than an assumption about the provider: LangGraph's
      ``ToolNode`` builds the results with ``asyncio.gather`` / ``executor.map`` over
      ``tool_calls``, both of which yield in input order however the tools interleave.
      A *missing* result means a call was interrupted — this middleware's own trigger —
      so the surviving results can no longer be trusted to line up with the calls.

    Returning ``None`` leaves the result malformed for the orphan pass to drop, which is
    what an unattributable result gets today — better than inventing a pairing.
    """
    candidates = [position for position, entry in enumerate(open_calls) if _same_tool_call_id(entry["original"], result.tool_call_id) and _names_can_pair(entry["name"], result.name)]
    if not candidates:
        return None

    if _valid_tool_name(result.name):
        exact_matches = [position for position in candidates if _valid_tool_name(open_calls[position]["name"])]
        candidates = exact_matches or candidates

    executable_matches = [position for position in candidates if open_calls[position]["executable"]]
    candidates = executable_matches or candidates
    if len(candidates) > 1 and not positional:
        return None
    return open_calls.pop(candidates[0])["synthetic"]


def _normalize_tool_name(name: object) -> str:
    return name.strip() if _valid_tool_name(name) else _UNKNOWN_TOOL_NAME


def _has_invalid_tool_name(name: object) -> bool:
    return not _valid_tool_name(name)


def _parse_json_object(value: object) -> dict | None:
    """Parse a JSON-object string, returning None for other inputs."""
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _normalize_tool_arguments(arguments: object) -> str:
    """Return a JSON-object string safe for OpenAI-compatible replay."""
    if isinstance(arguments, dict):
        try:
            return json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return "{}"
    return arguments if _parse_json_object(arguments) is not None else "{}"


def _synthetic_tool_message_content(tool_call: dict, *, include_invalid_tool_details: bool = True) -> str:
    """Return the model-facing explanation for a call that has no stored result."""
    if tool_call.get("invalid_tool_name"):
        return f"[{_EMPTY_TOOL_NAME_ERROR} Use one of the available tool names when retrying.]"
    if tool_call.get("invalid"):
        if not include_invalid_tool_details:
            return "[Tool call could not be executed because its arguments were invalid.]"
        name = tool_call.get("name")
        error = tool_call.get("error")
        error_text = error[:_MAX_RECOVERY_ERROR_DETAIL_LEN] if isinstance(error, str) and error else ""
        # Workaround for issue #2894: malformed write_file calls can carry huge Markdown
        # payloads in invalid tool-call args. Keep recovery guidance actionable without
        # echoing large or malformed content back to the model.
        if name == "write_file":
            details = f" Parser error: {error_text}" if error_text else ""
            return (
                "[write_file failed before execution: the tool-call arguments were not valid JSON, "
                "so no file was written. This often happens when the model tries to write a very "
                "large Markdown file in a single tool call, especially when `content` contains "
                "unescaped quotes, inline JSON, backslashes, or code fences. Do not retry the same "
                "large `write_file` payload for this artifact; provide the report/content directly "
                "as normal assistant text in your next response. If a file write is still needed "
                f"later, split the file into smaller sections instead of one large payload.{details}]"
            )
        if error_text:
            return f"[Tool call could not be executed because its arguments were invalid: {error_text}]"
        return "[Tool call could not be executed because its arguments were invalid.]"
    return "[Tool call was interrupted and did not return a result.]"


def message_tool_calls(msg) -> list[dict]:
    """Return normalized tool calls from structured fields or raw provider payloads.

    LangChain stores malformed provider function calls in ``invalid_tool_calls``.
    They do not execute, but provider adapters may still serialize enough of
    the call id/name back into the next request that strict OpenAI-compatible
    validators expect a matching ToolMessage. Treat them as dangling calls so
    the next model request stays well-formed and the model sees a recoverable
    tool error instead of another provider 400.
    """
    normalized: list[dict] = []

    tool_calls = getattr(msg, "tool_calls", None) or []
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            logger.debug("Skipping malformed non-dict tool_call in AIMessage: %r", tool_call)
            continue
        original_name = tool_call.get("name")
        normalized_call = dict(tool_call)
        normalized_call["name"] = _normalize_tool_name(original_name)
        if _has_invalid_tool_name(original_name):
            normalized_call["invalid_tool_name"] = True
        normalized.append(normalized_call)

    raw_tool_calls = (getattr(msg, "additional_kwargs", None) or {}).get("tool_calls") or []
    # The raw payload is a fallback serialization of the same calls: the
    # OpenAI serializer reaches for it only once BOTH structured views are
    # empty (mirrors the gating in _normalize_tool_call_ids).  Collecting
    # it while invalid_tool_calls is non-empty would count the same call
    # twice and emit two ToolMessages for one id — the exact duplicate-id
    # shape strict providers reject.
    if not tool_calls and not getattr(msg, "invalid_tool_calls", None):
        for raw_tc in raw_tool_calls:
            if not isinstance(raw_tc, dict):
                continue

            function = raw_tc.get("function")
            name = raw_tc.get("name")
            if not name and isinstance(function, dict):
                name = function.get("name")

            args = raw_tc.get("args", {})
            if not args and isinstance(function, dict):
                parsed_args = _parse_json_object(function.get("arguments"))
                args = parsed_args if parsed_args is not None else {}

            normalized_call = {
                "id": raw_tc.get("id"),
                "name": _normalize_tool_name(name),
                "args": args if isinstance(args, dict) else {},
            }
            if _has_invalid_tool_name(name):
                normalized_call["invalid_tool_name"] = True
            normalized.append(normalized_call)

    for invalid_tc in getattr(msg, "invalid_tool_calls", None) or []:
        if not isinstance(invalid_tc, dict):
            continue
        original_name = invalid_tc.get("name")
        normalized_call = {
            "id": invalid_tc.get("id"),
            "name": _normalize_tool_name(original_name),
            "args": {},
            "invalid": True,
            "error": invalid_tc.get("error"),
        }
        if _has_invalid_tool_name(original_name):
            normalized_call["invalid_tool_name"] = True
        normalized.append(normalized_call)

    return normalized


def sanitize_ai_message_tool_calls(msg):
    """Return an AIMessage with model-bound tool calls safe to serialize."""
    if getattr(msg, "type", None) != "ai":
        return msg

    changed = False
    update: dict = {}

    tool_calls = getattr(msg, "tool_calls", None)
    if tool_calls:
        structured_changed = False
        sanitized_tool_calls = []
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                sanitized_tool_calls.append(tool_call)
                continue
            name = tool_call.get("name")
            sanitized = dict(tool_call)
            normalized_name = _normalize_tool_name(name)
            if sanitized.get("name") != normalized_name:
                sanitized["name"] = normalized_name
                structured_changed = True
            sanitized_tool_calls.append(sanitized)
        if structured_changed:
            update["tool_calls"] = sanitized_tool_calls
            changed = True

    invalid_tool_calls = getattr(msg, "invalid_tool_calls", None)
    if invalid_tool_calls:
        invalid_changed = False
        sanitized_invalid_tool_calls = []
        for invalid_tool_call in invalid_tool_calls:
            if not isinstance(invalid_tool_call, dict):
                sanitized_invalid_tool_calls.append(invalid_tool_call)
                continue
            sanitized = dict(invalid_tool_call)
            normalized_name = _normalize_tool_name(sanitized.get("name"))
            normalized_arguments = _normalize_tool_arguments(sanitized.get("args"))
            if sanitized.get("name") != normalized_name:
                sanitized["name"] = normalized_name
                invalid_changed = True
            if sanitized.get("args") != normalized_arguments:
                sanitized["args"] = normalized_arguments
                invalid_changed = True
            sanitized_invalid_tool_calls.append(sanitized)
        if invalid_changed:
            update["invalid_tool_calls"] = sanitized_invalid_tool_calls
            changed = True

    additional_kwargs = dict(getattr(msg, "additional_kwargs", None) or {})
    raw_tool_calls = additional_kwargs.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        raw_changed = False
        sanitized_raw_tool_calls = []
        for raw_tool_call in raw_tool_calls:
            if not isinstance(raw_tool_call, dict):
                sanitized_raw_tool_calls.append(raw_tool_call)
                continue

            sanitized_raw = dict(raw_tool_call)
            function = sanitized_raw.get("function")
            if isinstance(function, dict):
                sanitized_function = dict(function)
                normalized_name = _normalize_tool_name(sanitized_function.get("name"))
                normalized_arguments = _normalize_tool_arguments(sanitized_function.get("arguments"))
                if sanitized_function.get("name") != normalized_name:
                    sanitized_function["name"] = normalized_name
                    raw_changed = True
                if sanitized_function.get("arguments") != normalized_arguments:
                    sanitized_function["arguments"] = normalized_arguments
                    raw_changed = True
                if sanitized_function != function:
                    sanitized_raw["function"] = sanitized_function
            else:
                normalized_name = _normalize_tool_name(sanitized_raw.get("name"))
                if sanitized_raw.get("name") != normalized_name:
                    sanitized_raw["name"] = normalized_name
                    raw_changed = True
            sanitized_raw_tool_calls.append(sanitized_raw)

        if raw_changed:
            additional_kwargs["tool_calls"] = sanitized_raw_tool_calls
            update["additional_kwargs"] = additional_kwargs
            changed = True

    if not changed:
        return msg
    return msg.model_copy(update=update)


def _normalize_tool_call_ids(messages: list) -> list:
    """Return messages with malformed tool-call ids replaced by synthetic ids.

    A provider that omits a tool-call id parses into a well-formed ``tool_calls``
    entry with an empty/``None`` id. Such an id can never enter the pairing set
    below, so the call's own result is dropped as an orphan and no placeholder
    replaces it — the request then reaches the provider with an empty id and the
    tool result gone. Normalizing ids up front lets the pairing and placeholder
    logic treat the call like any other, mirroring the empty-name recovery.
    """
    rewritten: dict[int, object] = {}
    # Malformed calls from the most recent AIMessage that are still unanswered.
    # Walking in document order and resetting here is what scopes a result to the
    # turn that issued it: a result never answers a call from an earlier turn, so
    # an earlier dangling call must not consume a later turn's result.
    open_calls: list[dict] = []
    # Whether this turn's results line up 1:1 with its malformed calls, which is what
    # lets position break a tie between otherwise indistinguishable siblings.
    positional = False

    for index, msg in enumerate(messages):
        if getattr(msg, "type", None) == "ai":
            update: dict = {}
            assigned: list[dict] = []
            structured = getattr(msg, "tool_calls", None) or []
            additional_kwargs = getattr(msg, "additional_kwargs", None) or {}
            raw_tool_calls = additional_kwargs.get("tool_calls")

            invalid = getattr(msg, "invalid_tool_calls", None) or []
            sources: list[tuple[str, list, str]] = [
                ("call", structured, "tool_calls"),
                ("invalid", invalid, "invalid_tool_calls"),
            ]
            # The raw payload is a fallback view of the same calls, so relabel it only when
            # it is the view actually serialized: the OpenAI serializer reaches for it only
            # once *both* structured views are empty. Minting an id for a shadowed raw view
            # would owe a placeholder to a call the provider never sees, putting an orphan
            # tool result on the wire.
            if not structured and not invalid and isinstance(raw_tool_calls, list):
                sources.append(("raw", raw_tool_calls, "additional_kwargs"))

            for source, tool_calls, field in sources:
                relabeled, source_assigned, changed = _relabel_tool_call_ids(tool_calls, index, source)
                assigned.extend(source_assigned)
                if not changed:
                    continue
                update[field] = {**additional_kwargs, "tool_calls": relabeled} if field == "additional_kwargs" else relabeled

            open_calls = assigned
            positional = _turn_malformed_result_count(messages, index) == len(assigned)
            if update:
                rewritten[index] = msg.model_copy(update=update)
            continue

        # Re-point an already-paired result at its call's new id so the pairing
        # below keeps it instead of dropping it as an orphan. Results carrying a
        # producer sentinel are still unpaired — the sentinel is not the call's id.
        if not isinstance(msg, ToolMessage) or not _absent_tool_call_id(msg.tool_call_id):
            continue
        synthetic = _claim_synthetic_id(open_calls, msg, positional)
        if synthetic is not None:
            rewritten[index] = msg.model_copy(update={"tool_call_id": synthetic})

    if not rewritten:
        return messages
    return [rewritten.get(index, msg) for index, msg in enumerate(messages)]


def _latest_compatible_issuer(
    declarations: list[tuple[int, object]] | None,
    result_name: object,
) -> int | None:
    """Return the latest turn whose call name can answer ``result_name``.

    A reused id can name different tools in different turns. A named result can
    only answer a call that declared that name, so an exact name match beats a
    later call whose name is unknown (an empty name was never executed). When
    the names cannot decide, a missing name on either side cannot contradict,
    and the latest declaration keeps the result.
    """
    if not declarations:
        return None
    if _valid_tool_name(result_name):
        wanted = result_name.strip()
        for index, call_name in reversed(declarations):
            if _valid_tool_name(call_name) and call_name.strip() == wanted:
                return index
    for index, call_name in reversed(declarations):
        if _names_can_pair(call_name, result_name):
            return index
    return None


def _claim_result_from_owning_turn(
    queue: deque[tuple[int | None, ToolMessage]] | None,
    owner: int,
) -> ToolMessage | None:
    """Return the earliest result whose issuing turn is ``owner``, leaving others queued."""
    if not queue:
        return None
    for entry in queue:
        if entry[0] == owner:
            queue.remove(entry)
            return entry[1]
    return None


@dataclass
class _IssuedCall:
    """One tool call while results are assigned: where it was issued and the tool it names."""

    index: int
    position: int
    name: object
    answered: bool = False


def _result_tool_name(msg: ToolMessage) -> str | None:
    """Return the tool name a result reports, or None when it names no tool."""
    name = getattr(msg, "name", None)
    return name.strip() if _valid_tool_name(name) else None


def _assign_reused_id_results(calls: list[_IssuedCall], stored: list[tuple[int, str | None]]) -> list[tuple[int, _IssuedCall]]:
    """Return (result index, call) pairs for the calls and stored results that share one id.

    A result answers a call issued before it. A result that names its tool
    goes to the most recent turn that issued the id under that name; when that
    turn's calls with the name are all answered, it is a duplicate and answers
    nothing, so it can never fill an interrupted call from an earlier turn. A
    call that named no tool takes the name of the result it accepts, so a
    duplicate of that result is recognized too. A named result that no earlier
    call can own answers the most recent earlier call that named no tool, and
    otherwise waits for the first later call with its name, or one that named
    no tool. Named results are placed first, so a result without a name cannot
    take a slot a named one needs; each then fills the most recent turn that
    still has an unanswered call. Calls of one turn are answered in the order
    they were issued.
    """
    owners: list[tuple[int, _IssuedCall]] = []

    def claim(result_index: int, call: _IssuedCall, result_name: str | None) -> None:
        call.answered = True
        if call.name is None:
            call.name = result_name
        owners.append((result_index, call))

    def first_in_latest_turn(candidates: list[_IssuedCall]) -> _IssuedCall | None:
        if not candidates:
            return None
        turn = max(call.index for call in candidates)
        return next(call for call in candidates if call.index == turn)

    waiting: list[tuple[int, str]] = []
    for result_index, result_name in stored:
        if result_name is None:
            continue
        earlier = [call for call in calls if call.index < result_index]
        named = [call for call in earlier if call.name == result_name]
        if named:
            turn = max(call.index for call in named)
            call = next((call for call in named if call.index == turn and not call.answered), None)
            if call is not None:
                claim(result_index, call, result_name)
            continue  # Otherwise a duplicate of that turn's answered call.
        call = first_in_latest_turn([call for call in earlier if call.name is None and not call.answered])
        if call is not None:
            claim(result_index, call, result_name)
        else:
            waiting.append((result_index, result_name))

    for result_index, result_name in waiting:
        later = [call for call in calls if call.index > result_index and not call.answered]
        call = next((call for call in later if call.name == result_name), None) or next((call for call in later if call.name is None), None)
        if call is not None:
            claim(result_index, call, result_name)

    for result_index, result_name in stored:
        if result_name is not None:
            continue
        call = first_in_latest_turn([call for call in calls if call.index < result_index and not call.answered])
        if call is None:
            call = next((call for call in calls if call.index > result_index and not call.answered), None)
        if call is not None:
            claim(result_index, call, None)
    return owners


def _assign_request_result_owners(
    declarations: list[tuple[int, object]],
    results: list[tuple[int, ToolMessage]],
) -> list[int | None]:
    """Assign each request-path result to the call that issued it.

    Providers can number every response's calls from ``call_0``. A result
    answers the most recent turn that issued the id under its tool name, so an
    interrupted call never takes the next turn's output. This is the rule the
    request repair applies before serializing messages to the provider.
    """
    if not declarations:
        return [None] * len(results)
    calls = [_IssuedCall(index, position, name) for position, (index, name) in enumerate(declarations)]
    stored = [(index, _result_tool_name(msg)) for index, msg in results]
    pairs = _assign_reused_id_results(calls, stored)
    position_by_index = {index: position for position, (index, _) in enumerate(results)}
    owners: list[int | None] = [None] * len(results)
    for result_index, call in pairs:
        owners[position_by_index[result_index]] = call.index
    return owners


def _assign_result_owners(
    declarations: list[tuple[int, object]],
    results: list[tuple[int, ToolMessage]],
) -> list[int | None]:
    """Assign each stored result to a declaring turn for the summary projection.

    A result can only answer a declaration that already exists in history, so
    eligibility considers only earlier turns. A name that selects exactly one
    unclaimed declaration is locked when that lock preserves the maximum number
    of pairable results: one unnamed sibling must not turn the whole id into FIFO
    and displace an unambiguous match, but a later name must not steal the only
    declaration an earlier result can use. A completed group then closes at a
    declaration boundary when it also preserves that maximum: when every
    remaining declaration before the next declaration has exactly one remaining
    result, that prefix is complete and pairs in storage order. An interrupted
    call leaves its boundary short, so an appended turn cannot reopen or swap an
    earlier pair. Otherwise the remaining results take a maximum compatible
    assignment, trying named results first and preferring exact names and the
    latest declaration. Claims are made per result, so one declaration cannot
    take two outputs.
    """
    if not declarations:
        return [None] * len(results)

    owners: list[int | None] = [None] * len(results)
    claimed: set[int] = set()
    candidates: dict[int, list[tuple[int, int]]] = {}
    for position, (result_index, result) in enumerate(results):
        wanted = result.name.strip() if _valid_tool_name(result.name) else None
        matches = [
            (declaration_position, declaration_index, wanted is not None and _valid_tool_name(call_name) and call_name.strip() == wanted)
            for declaration_position, (declaration_index, call_name) in enumerate(declarations)
            if declaration_index < result_index and _names_can_pair(call_name, result.name)
        ]
        candidates[position] = [(declaration_position, declaration_index) for declaration_position, declaration_index, exact in sorted(matches, key=lambda item: (not item[2], -item[1], item[0]))]

    def maximum_matching_size(pending: list[int], extra_claimed: set[int] | None = None) -> int:
        blocked = claimed | (extra_claimed or set())
        matched: dict[int, int] = {}

        def augment(position: int, seen: set[int]) -> bool:
            for declaration_position, declaration_index in candidates[position]:
                if declaration_position in blocked or declaration_position in seen:
                    continue
                seen.add(declaration_position)
                previous_position = matched.get(declaration_position)
                if previous_position is None or augment(previous_position, seen):
                    matched[declaration_position] = position
                    return True
            return False

        for position in pending:
            augment(position, set())
        return len(matched)

    def can_claim(pairs: list[tuple[int, int]]) -> bool:
        target = maximum_matching_size([position for position in range(len(results)) if owners[position] is None])
        pair_claimed = {declaration_position for declaration_position, _ in pairs}
        pair_owned = {position for _, position in pairs}
        remaining = [position for position in range(len(results)) if owners[position] is None and position not in pair_owned]
        return maximum_matching_size(remaining, pair_claimed) + len(pairs) == target

    def lock_unique_names() -> bool:
        """Lock exact-name matches that keep the maximum number of outputs."""
        locked = False
        for position, (result_index, result) in enumerate(results):
            if owners[position] is not None or not _valid_tool_name(result.name):
                continue
            wanted = result.name.strip()
            matches = [
                declaration_position
                for declaration_position, (declaration_index, call_name) in enumerate(declarations)
                if declaration_index < result_index and declaration_position not in claimed and _valid_tool_name(call_name) and call_name.strip() == wanted
            ]
            if len(matches) != 1 or not can_claim([(matches[0], position)]):
                continue
            owners[position] = declarations[matches[0]][0]
            claimed.add(matches[0])
            locked = True
        return locked

    def close_completed_prefix() -> bool:
        """Pair the earliest complete prefix that keeps the maximum number of outputs."""
        remaining = [(declaration_position, declaration_index, call_name) for declaration_position, (declaration_index, call_name) in enumerate(declarations) if declaration_position not in claimed]
        pending_results = [(position, results[position][0], results[position][1]) for position in range(len(results)) if owners[position] is None]
        for length in range(1, len(remaining) + 1):
            boundary = remaining[length][1] if length < len(remaining) else None
            stored = sum(1 for _, result_index, _ in pending_results if boundary is None or result_index < boundary)
            if stored != length:
                continue
            pairs = list(zip(remaining[:length], pending_results[:length], strict=True))
            if not all(declaration_index < result_index and _names_can_pair(call_name, result.name) for (_, declaration_index, call_name), (_, result_index, result) in pairs):
                continue
            claim = [(declaration_position, position) for (declaration_position, _, _), (position, _, _) in pairs]
            if not can_claim(claim):
                continue
            for declaration_position, position in claim:
                owners[position] = declarations[declaration_position][0]
                claimed.add(declaration_position)
            return True
        return False

    # A closed prefix can leave a later same-name result with only one remaining
    # candidate, so the lock and close passes must repeat until neither claims
    # anything. The fallback runs only on what is still ambiguous.
    while lock_unique_names() or close_completed_prefix():
        pass

    # Fallback works on the declarations left after unique locks and completed
    # prefixes. Named results go first because an unnamed result can pair with
    # any remaining call and would otherwise take a slot a named result needs.
    # A compatibility check keeps the assignment maximal: when one result has
    # several choices, it takes the earliest exact-name candidate that still
    # lets every other assignable result keep a distinct declaration. Among
    # feasible candidates, exact names and the latest declaration win.
    available = [(position, index, name) for position, (index, name) in enumerate(declarations) if position not in claimed]
    fallback = sorted(
        (position for position in range(len(results)) if owners[position] is None),
        key=lambda position: (_result_tool_name(results[position][1]) is None, position),
    )
    for position in fallback:
        result_index, result = results[position]
        wanted = result.name.strip() if _valid_tool_name(result.name) else None
        matches = [
            (declaration_position, declaration_index, wanted is not None and _valid_tool_name(call_name) and call_name.strip() == wanted)
            for declaration_position, declaration_index, call_name in available
            if declaration_index < result_index and _names_can_pair(call_name, result.name)
        ]
        candidates[position] = [(declaration_position, declaration_index) for declaration_position, declaration_index, exact in sorted(matches, key=lambda item: (not item[2], -item[1], item[0]))]

    target = maximum_matching_size(fallback)
    fixed: dict[int, int] = {}
    used: set[int] = set()
    for position in fallback:
        remaining = [other for other in fallback if other != position and other not in fixed]
        for declaration_position, declaration_index in candidates[position]:
            if declaration_position in used:
                continue
            if len(fixed) + 1 + maximum_matching_size(remaining, used | {declaration_position}) != target:
                continue
            fixed[position] = declaration_position
            used.add(declaration_position)
            claimed.add(declaration_position)
            owners[position] = declaration_index
            break
    return owners


def tool_call_result_spans(messages: list) -> list[tuple[int, int]]:
    """Return (issuer, result) index spans for stored results that answer a call.

    The same normalization and owner assignment as ``pair_tool_call_history``
    decide which turn each result answers, so a caller that cuts the transcript
    at an arbitrary index can keep a call and its stored result on the same
    side. That holds when a provider reuses one id across turns: the unique-id
    case is only the simplest shape of the problem.
    """
    normalized = _normalize_tool_call_ids(messages)
    declarations_by_id: dict[str, list[tuple[int, object]]] = defaultdict(list)
    results_by_id: dict[str, list[tuple[int, ToolMessage]]] = defaultdict(list)
    for index, msg in enumerate(normalized):
        if getattr(msg, "type", None) == "ai":
            for tool_call in message_tool_calls(msg):
                tc_id = tool_call.get("id")
                if tc_id:
                    declared_name = None if tool_call.get("invalid_tool_name") else tool_call.get("name")
                    declarations_by_id[tc_id].append((index, declared_name))
            continue
        if isinstance(msg, ToolMessage):
            results_by_id[msg.tool_call_id].append((index, msg))

    spans: list[tuple[int, int]] = []
    for tc_id, results in results_by_id.items():
        owners = _assign_result_owners(declarations_by_id.get(tc_id) or [], results)
        for owner, (result_index, _) in zip(owners, results, strict=True):
            if owner is not None:
                spans.append((owner, result_index))
    return spans


def pair_tool_call_history(messages: list, *, cross_turn_reuse: bool = True, include_invalid_tool_details: bool = True) -> tuple[list, int, int]:
    """Return messages repaired into one request-shaped AI/tool transcript.

    Results are emitted directly after the AIMessage that issued their call, in
    call order. A call without a stored result gets a synthetic error
    ToolMessage in that slot, so a provider (or the summarizer) reads an
    interrupted call instead of a hang. A ToolMessage whose call is not part of
    this history is dropped: with its issuer gone it can only be attributed to
    the wrong request.

    Providers can number every response's calls from ``call_0``, so one id can
    name a call in several turns. ``cross_turn_reuse=True`` mirrors the request
    path's per-call ownership rule: a result answers the most recent turn that
    issued the id under its tool name, so an interrupted call never takes the
    next turn's output. The request path applies that rule through its inline
    copy in ``DanglingToolCallMiddleware``; this mode keeps the rule available
    for probes and parity checks. ``cross_turn_reuse=False`` is the summary
    projection: named matches lock first, a completed group closes at a
    declaration boundary, and only the remaining results fall back to the
    latest compatible turn. The summary path uses that ordering because moving
    a reused id's output under an earlier interrupted call would misattribute
    it in the summary text.

    The input list and its messages are not modified; changed messages are
    copies. Returns the repaired list, the number of placeholders injected and
    the number of orphan results dropped.
    """
    normalized = _normalize_tool_call_ids(messages)

    # Track which AI turn issued each stored result: the latest AI message
    # before it that declared the same tool-call id. A result can arrive after
    # a later AI turn (call_1 -> user message -> call_2 -> result_1 ->
    # result_2) while still naming exactly one issuing turn. A reused id names
    # several turns; when those turns call different tools, the result's name
    # decides. When the names cannot decide, storage order settles a complete
    # group and the latest declaring turn keeps any other result. Both modes
    # claim results through those owners: the summary mode uses that ordering,
    # while the request mode mirrors the request path's ownership rule.
    declarations_by_id: dict[str, list[tuple[int, object]]] = defaultdict(list)
    results_by_id: dict[str, list[tuple[int, ToolMessage]]] = defaultdict(list)
    for index, msg in enumerate(normalized):
        if getattr(msg, "type", None) == "ai":
            for tool_call in message_tool_calls(msg):
                tc_id = tool_call.get("id")
                if tc_id:
                    declared_name = None if tool_call.get("invalid_tool_name") else tool_call.get("name")
                    declarations_by_id[tc_id].append((index, declared_name))
            continue
        if isinstance(msg, ToolMessage):
            results_by_id[msg.tool_call_id].append((index, msg))

    tool_messages_by_id: dict[str, deque[tuple[int | None, ToolMessage]]] = defaultdict(deque)
    assign_owners = _assign_request_result_owners if cross_turn_reuse else _assign_result_owners
    for tc_id, results in results_by_id.items():
        owners = assign_owners(declarations_by_id.get(tc_id) or [], results)
        tool_messages_by_id[tc_id].extend(zip(owners, (msg for _, msg in results), strict=True))

    tool_call_ids: set[str] = set()
    for msg in normalized:
        if getattr(msg, "type", None) != "ai":
            continue
        for tc in message_tool_calls(msg):
            tc_id = tc.get("id")
            if tc_id:
                tool_call_ids.add(tc_id)

    patched: list = []
    patch_count = 0
    drop_count = 0
    for index, msg in enumerate(normalized):
        if isinstance(msg, ToolMessage):
            if msg.tool_call_id in tool_call_ids:
                continue  # Re-emitted after its AIMessage
            # Orphan: ToolMessage whose originating AIMessage tool_call is not
            # part of this history (e.g. removed by an earlier compaction or
            # branching). Make the projection drop it instead of letting it
            # attach to the nearest tool call without a result.
            drop_count += 1
            continue

        patched.append(sanitize_ai_message_tool_calls(msg))
        if getattr(msg, "type", None) != "ai":
            continue

        # Intentionally inspect the original message so empty names can be
        # classified before the sanitized message replaces them.
        for tc in message_tool_calls(msg):
            tc_id = tc.get("id")
            if not tc_id:
                continue

            tool_msg_queue = tool_messages_by_id.get(tc_id)
            existing_tool_msg = _claim_result_from_owning_turn(tool_msg_queue, index)
            if existing_tool_msg is not None:
                if tc.get("invalid_tool_name") and _has_invalid_tool_name(existing_tool_msg.name):
                    existing_tool_msg = existing_tool_msg.model_copy(update={"name": tc["name"]})
                patched.append(existing_tool_msg)
            else:
                patched.append(
                    ToolMessage(
                        content=_synthetic_tool_message_content(tc, include_invalid_tool_details=include_invalid_tool_details),
                        tool_call_id=tc_id,
                        name=tc.get("name", "unknown"),
                        status="error",
                    )
                )
                patch_count += 1

    # Some queued results can remain unclaimed even though their issuer is in
    # this history (for example, two results for a reused id whose names cannot
    # tell them apart, or extra results after every call is answered). Emitting
    # them would require inventing an issuer, so count them as dropped instead
    # of skipping them silently in the loop above.
    for tc_id, queue in tool_messages_by_id.items():
        if tc_id in tool_call_ids:
            drop_count += len(queue)

    return patched, patch_count, drop_count

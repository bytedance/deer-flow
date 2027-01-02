from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from deerflow.agents.human_input import read_human_input_response

ORIGINAL_USER_CONTENT_KEY = "original_user_content"
_UPLOAD_PREAMBLE = re.compile(r"<(current_uploads|uploaded_files)>[\s\S]*?</\1>\s*")
SUMMARY_MESSAGE_NAME = "summary"
SUBAGENT_RESULT_MESSAGE_NAME = "subagent-result"


def find_tool_dispatch_message_id(state: object, tool_call_id: str) -> str | None:
    """Find the issuing message in the tool invocation's state snapshot."""
    if not tool_call_id:
        return None
    messages = state.get("messages") if isinstance(state, Mapping) else getattr(state, "messages", None)
    for message in reversed(messages or ()):
        if isinstance(message, AIMessage) and any(isinstance(call, dict) and call.get("id") == tool_call_id for call in message.tool_calls or ()):
            return message.id if isinstance(message.id, str) and message.id else None
    return None


#: Names of transient HumanMessages a middleware appends to one model request
#: (progress, loop, budget, final-turn and delegation-limit hints). They never enter graph state, so helpers
#: that also inspect request copies must not mistake them for caller input.
PROGRESS_HINT_MESSAGE_NAME = "progress_hint"
LOOP_WARNING_MESSAGE_NAME = "loop_warning"
BUDGET_WARNING_MESSAGE_NAME = "budget_warning"
FINAL_TURN_MESSAGE_NAME = "final_turn_notice"
SUBAGENT_LIMIT_MESSAGE_NAME = "subagent_limit_notice"
SYNTHETIC_HINT_MESSAGE_NAMES = frozenset(
    {
        PROGRESS_HINT_MESSAGE_NAME,
        LOOP_WARNING_MESSAGE_NAME,
        BUDGET_WARNING_MESSAGE_NAME,
        FINAL_TURN_MESSAGE_NAME,
        SUBAGENT_LIMIT_MESSAGE_NAME,
    }
)

#: Server-owned mark the Gateway stamps on an untrusted caller's message when it
#: carries a framework marker (``hide_from_ui``, a ``summary`` name) that would
#: otherwise make the input guardrail skip it.  The marker keeps doing its
#: presentation job — those messages stay hidden from the transcript — while this
#: tells :func:`requires_input_sanitization` the content still came from outside
#: the trust boundary.  Stripping the marker instead would unhide three
#: legitimate frontend senders (quoted context, sidecar context, agent save).
UNTRUSTED_INPUT_KEY = "untrusted_input"

#: Server-owned mark on history copied in from someone else's conversation; the
#: value names the source (``"share"``).  The model still sees the copied turns,
#: but memory capture skips them: the importer did not say them, and extraction
#: would otherwise record the other person's statements as the importer's facts.
IMPORTED_HISTORY_KEY = "deerflow_imported_history"

#: Server-owned thread-state channel set on a thread whose history was copied
#: from someone else's conversation; the value names the source (``"share"``).
#: It lives in state rather than thread metadata so that every checkpoint, a
#: compacted head and a branch carry it: compaction removes the copied messages
#: and their marks, and memory capture must still know the thread is a copy.
IMPORTED_HISTORY_CHANNEL = "imported_history"

#: :data:`IMPORTED_HISTORY_CHANNEL` value for a copy whose copied turns could
#: not be told apart from the owner's: the history the import wrote is no longer
#: readable. Memory capture skips such a thread rather than guess.
IMPORTED_HISTORY_UNRESOLVED = "unresolved"


def without_imported_history(messages: list[Any]) -> list[Any]:
    """Drop messages carrying :data:`IMPORTED_HISTORY_KEY`; any truthy value counts."""
    kept = []
    for message in messages:
        kwargs = getattr(message, "additional_kwargs", None)
        if isinstance(kwargs, Mapping) and kwargs.get(IMPORTED_HISTORY_KEY):
            continue
        kept.append(message)
    return kept


#: Mark on queued memory copies, never on graph state: the conversation they
#: come from continues history copied from someone else. An assistant reply can
#: restate that person's details, so extraction must not read them as the user's.
FOLLOWS_IMPORTED_HISTORY_KEY = "deerflow_follows_imported_history"

#: Provider wire-replay metadata key attached by ``PatchedChatOpenAI``; kept in
#: checkpoints for model replay but stripped from copies handed to memory.
OPENAI_TOOL_SIGNATURES_KEY = "__deerflow_openai_tool_signatures__"
REPLAY_ONLY_ADDITIONAL_KWARGS_KEYS = frozenset({OPENAI_TOOL_SIGNATURES_KEY})


def strip_replay_only_metadata(message: Any) -> Any:
    """Return a message copy with provider replay-only ``additional_kwargs`` keys removed."""
    kwargs = getattr(message, "additional_kwargs", None)
    if not isinstance(kwargs, Mapping) or not any(key in kwargs for key in REPLAY_ONLY_ADDITIONAL_KWARGS_KEYS):
        return message
    cleaned = {key: value for key, value in kwargs.items() if key not in REPLAY_ONLY_ADDITIONAL_KWARGS_KEYS}
    return message.model_copy(update={"additional_kwargs": cleaned})


def own_messages_for_memory(messages: list[Any], imported_history: object = None) -> list[Any]:
    """Drop imported history and mark the remaining copies when the thread is a copy.

    *imported_history* is the thread's :data:`IMPORTED_HISTORY_CHANNEL` value.
    The thread also counts as a copy when a message carries the import mark,
    which covers state written before the channel existed. Nothing is
    returned for :data:`IMPORTED_HISTORY_UNRESOLVED`.
    """
    if imported_history == IMPORTED_HISTORY_UNRESOLVED:
        return []
    own = [strip_replay_only_metadata(message) for message in without_imported_history(messages)]
    is_copy = len(own) != len(messages) or bool(imported_history)
    if not is_copy:
        return own
    return [message.model_copy(update={"additional_kwargs": {**message.additional_kwargs, FOLLOWS_IMPORTED_HISTORY_KEY: True}}) for message in own]


#: Suffix ``DynamicContextMiddleware``'s ID-swap gives the real user message; the
#: reminder SystemMessage takes the original id so ``add_messages`` can replace it
#: in place.  It lives here rather than beside the middleware because the message
#: identity rule in ``deerflow.runtime.events.message_identity`` needs it too, and
#: importing the middleware from there closes a cycle
#: (middleware -> deerflow.runtime -> worker -> events -> middleware).
INJECTED_USER_MESSAGE_ID_SUFFIX = "__user"


def strip_injected_user_message_id_suffix(message_id: str | None) -> str | None:
    """Return the id *message_id* had before the reminder ID-swap.

    Replaying a persisted user turn must feed the graph the id the client
    originally sent: a ``{id}__user`` message is skipped as an injection target,
    so replaying one into a state that has no reminder yet silently drops the
    date and memory block for that turn.
    """

    if isinstance(message_id, str) and message_id.endswith(INJECTED_USER_MESSAGE_ID_SUFFIX):
        return message_id[: -len(INJECTED_USER_MESSAGE_ID_SUFFIX)] or message_id
    return message_id


def _content_block_text(block: Any) -> str | None:
    if isinstance(block, str):
        return block
    if isinstance(block, Mapping) and isinstance(text := block.get("text"), str):
        return text
    return None


def message_content_to_text(content: Any) -> str:
    """Extract text from LangChain message content shapes."""
    if content is None:
        # ``str(None)`` is the truthy literal ``"None"``, so a content-less message
        # would survive every downstream ``text if text else ...`` fallback and be
        # reported as a real answer.
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(text for block in content if (text := _content_block_text(block)))
    return str(content)


def message_to_text(message: Any, *, text_attribute_fallback: bool = False) -> str:
    """Extract display text from a whole message (``BaseMessage`` or dict-shaped).

    Reads ``content`` from either an attribute (``BaseMessage``) or a mapping key
    (``run_events`` rows are dicts), then walks the mixed ``content`` shapes:
    plain string; a list of string / ``{"text": ...}`` / nested ``{"content": ...}``
    blocks joined without a separator; or a mapping with a ``text``/``content`` key.
    Set ``text_attribute_fallback=True`` to fall back to ``message.text`` when
    content yields nothing (matches ``RunJournal._message_text``).

    Unlike :func:`message_content_to_text` (which takes raw ``content`` and joins
    list blocks with newlines), this keeps the no-separator join and the broader
    shape handling that several call sites had each reimplemented.
    """
    content = message.get("content") if isinstance(message, Mapping) else getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                else:
                    nested = block.get("content")
                    if isinstance(nested, str):
                        parts.append(nested)
        return "".join(parts)
    if isinstance(content, Mapping):
        for key in ("text", "content"):
            value = content.get(key)
            if isinstance(value, str):
                return value
    if text_attribute_fallback:
        text = getattr(message, "text", None)
        if isinstance(text, str):
            return text
    return ""


def prompt_block_text(block: Any) -> str | None:
    """Read user prompt text, excluding attachments such as text-plain documents."""
    if isinstance(block, Mapping) and block.get("type") not in (None, "text", "input_text"):
        return None
    return _content_block_text(block)


def get_original_user_content_text(content: Any, additional_kwargs: Mapping[str, Any] | None = None) -> str:
    """Return pre-middleware user text when available, otherwise content text."""
    original_content = (additional_kwargs or {}).get(ORIGINAL_USER_CONTENT_KEY)
    if isinstance(original_content, str):
        return original_content
    if isinstance(content, list):
        return "\n".join(text for block in content if (text := prompt_block_text(block)))
    return message_content_to_text(content)


class FramedUserText(str):
    """Request-local framing provenance and original text for the run journal.

    Serializing the string drops its original value and its framing provenance.
    Callers cannot establish either by supplying text that resembles a frame.
    """

    def __new__(cls, value: str, original: str):
        instance = super().__new__(cls, value)
        instance.original = original
        return instance

    def __getnewargs__(self) -> tuple[str, str]:
        return str(self), self.original


def split_upload_preamble(content: str | list, original: str | None) -> tuple[str | list, str | list]:
    """Split off an upload preamble confirmed by the saved original text."""
    if isinstance(original, str):
        if isinstance(content, str):
            prefix = content.removesuffix(original)
            if content.endswith(original) and (match := _UPLOAD_PREAMBLE.match(prefix)) and match.end() == len(prefix):
                return prefix, original
        elif content:
            first = prompt_block_text(content[0])
            if first and (match := _UPLOAD_PREAMBLE.match(first)) and match.end() == len(first):
                remainder = content[1:]
                raw = [_unframe_user_block(block) for block in remainder]
                if original in (get_original_user_content_text(raw), message_content_to_text(raw)):
                    return content[:1], remainder
    return ("" if isinstance(content, str) else []), content


def _unframe_user_block(block: Any) -> Any:
    if isinstance(block, FramedUserText):
        return block.original
    if isinstance(block, Mapping) and isinstance(text := block.get("text"), FramedUserText):
        return {**block, "text": text.original}
    return block


def resolve_original_user_content(content: Any, original: Any) -> tuple[Any, str]:
    """Resolve raw message blocks and the editable prompt for history and replay."""
    if not isinstance(original, str):
        return content, get_original_user_content_text(content)
    if isinstance(content, (str, list)):
        _, content = split_upload_preamble(content, original)
    if isinstance(content, list) and original == message_content_to_text(content):
        # Legacy upload markers included plaintext document bodies.
        return content, get_original_user_content_text(content)
    return content, original


def replace_content_blocks_text(blocks: list, text: str) -> list:
    """Replace all text at its first position and retain non-text blocks in order."""
    result = []
    replaced = False
    for block in blocks:
        if prompt_block_text(block) is None:
            result.append(block)
        elif not replaced:
            result.append(text if isinstance(block, str) else {**block, "type": "text", "text": text})
            replaced = True
    if not replaced:
        result.insert(0, {"type": "text", "text": text})
    return result


def restore_original_human_message(message: HumanMessage) -> HumanMessage:
    """Build the UI-facing copy of a model-sanitized human message.

    Input middleware intentionally keeps the original user text in
    ``additional_kwargs`` while replacing the model-facing text with transport
    wrappers and other context.  Run-event history must persist the original
    text without mutating the message that is actually sent to the model.

    Request-local frames retain each block's original text. Older checkpoints
    can have a flattened prompt, and use the saved text to restore it.
    """
    original_content = message.additional_kwargs.get(ORIGINAL_USER_CONTENT_KEY)
    if not isinstance(original_content, str):
        return message

    additional_kwargs = dict(message.additional_kwargs)
    additional_kwargs.pop(ORIGINAL_USER_CONTENT_KEY, None)

    content = message.content
    if isinstance(content, list):
        content = [_unframe_user_block(block) for block in content]
        content, original_content = resolve_original_user_content(content, original_content)
        if get_original_user_content_text(content) != original_content:
            content = replace_content_blocks_text(content, original_content)
        restored_content = [{**block, "type": "text"} if isinstance(block, Mapping) and prompt_block_text(block) is not None else block for block in content]
    else:
        restored_content = original_content

    return message.model_copy(
        update={
            # Pydantic deep-copies the original model for ``deep=True``, but
            # applies values supplied through ``update`` without copying them.
            # Keep the persisted/UI copy fully isolated from the model-facing
            # message, including nested image/file blocks and metadata.
            "content": deepcopy(restored_content),
            "additional_kwargs": deepcopy(additional_kwargs),
        },
        deep=True,
    )


def is_synthetic_hint_metadata(additional_kwargs: Mapping[str, Any] | None, name: Any) -> bool:
    """Return whether metadata/name identify a transient framework hint.

    A caller-supplied message may carry one of these names; the Gateway marks
    such content with :data:`UNTRUSTED_INPUT_KEY` (or sanitization frames it
    with :data:`ORIGINAL_USER_CONTENT_KEY`), and that is caller input, not a
    framework hint. Truthiness matches the other untrusted-input readers so a
    persisted truthy mark cannot disagree with the guardrail.
    """
    if not isinstance(name, str) or name not in SYNTHETIC_HINT_MESSAGE_NAMES:
        return False
    if isinstance(additional_kwargs, Mapping):
        if additional_kwargs.get(UNTRUSTED_INPUT_KEY):
            return False
        if isinstance(additional_kwargs.get(ORIGINAL_USER_CONTENT_KEY), str):
            return False
    return True


def is_synthetic_hint_message(message: object) -> bool:
    """Return whether *message* is a transient framework hint for one model call."""
    if not isinstance(message, HumanMessage):
        return False
    return is_synthetic_hint_metadata(getattr(message, "additional_kwargs", None), getattr(message, "name", None))


def is_real_user_message(message: object) -> bool:
    """Return whether ``message`` is a real user-authored HumanMessage.

    Middleware-injected hidden HumanMessages, transient synthetic hints and
    summarization markers should not drive user-intent features such as
    slash-skill activation or MCP routing.
    """
    if not isinstance(message, HumanMessage):
        return False
    if message.name == SUMMARY_MESSAGE_NAME or is_synthetic_hint_message(message):
        return False
    if message.additional_kwargs.get("hide_from_ui") and read_human_input_response(message.additional_kwargs) is None:
        return False
    return True

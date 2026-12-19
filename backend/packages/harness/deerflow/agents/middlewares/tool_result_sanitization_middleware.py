"""Neutralize prompt-injection control tokens in untrusted tool results.

DeerFlow already treats the genuine user message as untrusted and neutralizes
framework/injection tags in it (see ``InputSanitizationMiddleware``). Remote
content that the agent *fetches* — web page bodies and search snippets returned
by ``web_fetch`` / ``web_search`` / ``image_search``, the target site's
response-status text surfaced by ``web_capture``, and the page text and
element names returned by the ``browser_*`` tools — is equally untrusted, yet
it entered the model context verbatim. A page the attacker controls could embed
a forged ``<system-reminder>`` block (or a ``--- END USER INPUT ---`` marker) and
have it reach the model as authoritative framework context.

This middleware narrows that gap by applying the *same* structural
neutralization (``neutralize_untrusted_tags``) to the results of the first-party
network tools, so a fetched ``<system-reminder>`` is escaped to
``&lt;system-reminder&gt;`` exactly like it would be in direct user input. It
deliberately targets only the remote-content tools: local tool output (bash,
file reads) is left untouched so legitimate code/log content is never mangled.

Scope: the built-in network tools are matched by name
(``_REMOTE_CONTENT_TOOL_NAMES``), and MCP-sourced tools are matched by their
``deerflow_mcp`` metadata tag (third-party remote code, untrusted by default).
Local tool output (bash, file reads) is left untouched so legitimate code/log
content is never mangled.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace as dc_replace
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.middlewares.tool_transform_meta import append_tool_transform
from deerflow.tools.mcp_metadata import is_mcp_tool

logger = logging.getLogger(__name__)

# Tool names whose results are attacker-influenceable remote content. The
# first-party search/fetch providers all normalize to ``web_fetch`` /
# ``web_search`` / ``image_search`` (see community/*/tools.py), so the set stays
# provider-agnostic. ``web_capture`` (Browserless screenshot) additionally
# surfaces the target site's response-status text (``X-Response-Status``, a
# free-form reason phrase controlled by whatever server is being captured) into
# its result message, so it is untrusted remote content too and belongs here.
# The agentic browser tools return text the visited page controls: every
# page-state result carries the page URL, title and interactive element names,
# and ``browser_get_text`` returns the visible text. ``browser_screenshot`` and
# ``browser_close`` return only fixed DeerFlow text, so they are not listed.
# The gate is name-based for the first-party web tools; MCP-sourced tools are
# covered by their ``deerflow_mcp`` metadata tag instead (every MCP server is
# third-party remote code, so its results are untrusted regardless of what the
# tool is named). A name heuristic for MCP tools (matching fetch/search/crawl
# substrings) is intentionally avoided because it would also mangle legitimate
# *local* tool output (e.g. a ``file_search`` result).
_REMOTE_CONTENT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "web_fetch",
        "web_search",
        "image_search",
        "web_capture",
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_back",
        "browser_get_text",
    }
)


def _neutralize_json_text(value: str | bytes | bytearray, neutralize: Callable[[str], str]) -> str | bytes | bytearray:
    if isinstance(value, str):
        return neutralize(value)
    # The str() fallback exposes ASCII tags in binary data. Round-trip every
    # other byte without assuming the payload is valid encoded text.
    text = value.decode("ascii", errors="surrogateescape")
    cleaned = neutralize(text)
    if cleaned == text:
        return value
    data = cleaned.encode("ascii", errors="surrogateescape")
    return bytearray(data) if isinstance(value, bytearray) else data


def _has_untrusted_json_text(
    value: object,
    neutralize: Callable[[str], str],
) -> bool:
    """Check both keys and values, including containers used as keys."""
    seen: set[int] = set()
    stack: list[object] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, (str, bytes, bytearray)):
            if _neutralize_json_text(current, neutralize) != current:
                return True
        elif isinstance(current, (list, tuple, set, frozenset, dict)):
            obj_id = id(current)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            stack.extend(current)
            if isinstance(current, dict):
                stack.extend(current.values())
    return False


def _disambiguate_sanitized_key(base_key: object, used_keys: set[object]) -> str:
    """Return a unique string key derived from *base_key* not present in *used_keys*."""
    suffix = 2
    candidate = f"{base_key} ({suffix})"
    while candidate in used_keys:
        suffix += 1
        candidate = f"{base_key} ({suffix})"
    return candidate


def _clone_neutralized_json(
    value: object,
    neutralize: Callable[[str], str],
) -> object:
    """Clone a structured payload iteratively, neutralizing text in keys and values."""
    memo: dict[int, object] = {}
    root_box: list[object] = [None]
    # Defer list/dict children until enclosing tuples are finalized in memo.
    # Sets can be built bottom-up like tuples because members must be hashable.
    deferred_mutables: list[tuple[object, Any, Any]] = [(value, root_box, 0)]
    # Stack frames are either:
    # - (None, node, container, slot): visit *node* and write clone to container[slot]
    # - (factory, obj_id, placeholder, container, slot): finalize a tuple or set
    stack: list[tuple[Any, ...]] = []

    while stack or deferred_mutables:
        if not stack:
            node, container, slot = deferred_mutables.pop()
            stack.append((None, node, container, slot))

        frame = stack.pop()
        if frame[0] is not None:
            factory, obj_id, placeholder, container, slot = frame
            rebuilt = factory(placeholder)
            memo[obj_id] = rebuilt
            container[slot] = rebuilt
            continue

        _, current, container, slot = frame
        if isinstance(current, (str, bytes, bytearray)):
            container[slot] = _neutralize_json_text(current, neutralize)
        elif isinstance(current, list):
            obj_id = id(current)
            if obj_id in memo:
                container[slot] = memo[obj_id]
                continue
            rebuilt_list: list[object] = [None] * len(current)
            memo[obj_id] = rebuilt_list
            container[slot] = rebuilt_list
            for idx in range(len(current) - 1, -1, -1):
                deferred_mutables.append((current[idx], rebuilt_list, idx))
        elif isinstance(current, (tuple, set, frozenset)):
            obj_id = id(current)
            if obj_id in memo:
                container[slot] = memo[obj_id]
                continue
            placeholder: list[object] = [None] * len(current)
            if isinstance(current, tuple):
                factory = tuple
            elif isinstance(current, frozenset):
                factory = frozenset
            else:
                factory = set
            stack.append((factory, obj_id, placeholder, container, slot))
            for idx, item in enumerate(current):
                stack.append((None, item, placeholder, idx))
        elif isinstance(current, dict):
            obj_id = id(current)
            if obj_id in memo:
                container[slot] = memo[obj_id]
                continue
            rebuilt_dict: dict[object, object] = {}
            memo[obj_id] = rebuilt_dict
            container[slot] = rebuilt_dict
            # Reserve unchanged keys first so a rewritten key colliding with an
            # existing clean key never displaces or silently overwrites it.
            used_keys: set[object] = set()
            key_pairs: list[tuple[bool, object, object]] = []
            for key, item in current.items():
                # Built-in keys cannot contain mutable containers, so a key's
                # iterative traversal never re-enters this dict branch.
                new_key, changed = _neutralize_json_value(key, neutralize)
                if not changed:
                    used_keys.add(key)
                key_pairs.append((changed, new_key, item))
            final_entries: list[tuple[object, object]] = []
            for changed, new_key, item in key_pairs:
                if changed:
                    if new_key in used_keys:
                        new_key = _disambiguate_sanitized_key(new_key, used_keys)
                    used_keys.add(new_key)
                rebuilt_dict[new_key] = None
                final_entries.append((new_key, item))
            for final_key, item in reversed(final_entries):
                deferred_mutables.append((item, rebuilt_dict, final_key))
        else:
            container[slot] = current

    return root_box[0]


def _neutralize_json_value(
    value: object,
    neutralize: Callable[[str], str],
) -> tuple[object, bool]:
    """Handle JSON and Python built-ins exposed by downstream str() fallback.

    Traverse dict keys and values, lists, tuples, sets and frozensets. Inspect
    strings and ASCII control tokens in bytes/bytearray. Other objects are
    opaque: do not invoke arbitrary string conversions to inspect them.
    """
    if isinstance(value, (str, bytes, bytearray)):
        cleaned = _neutralize_json_text(value, neutralize)
        return cleaned, cleaned != value
    if not _has_untrusted_json_text(value, neutralize):
        return value, False
    return _clone_neutralized_json(value, neutralize), True


def _neutralize_content_checked(content: object) -> tuple[object, bool]:
    """Return ``(neutralized_content, changed)`` while preserving content shape.

    Handles the shapes a ToolMessage content can take:

    * plain ``str`` (what every built-in web tool returns today);
    * a list of content blocks — bare ``str`` elements, any dict block carrying
      a string ``"text"`` field (matching ``ToolOutputBudgetMiddleware`` and
      ``PiiRedactionMiddleware``), and structured ``"json"`` payloads as described
      in ``_neutralize_json_value``. Media and other non-text blocks pass through
      untouched.
    """
    # Imported lazily so this module can be loaded even when a test stubs the
    # input-sanitization module, and to mirror the codebase's deferred-import style.
    from deerflow.agents.middlewares.input_sanitization_middleware import neutralize_untrusted_tags

    if isinstance(content, str):
        neutralized = neutralize_untrusted_tags(content)
        return neutralized, neutralized != content
    if isinstance(content, list):
        rebuilt: list[object] = []
        changed = False
        for block in content:
            if isinstance(block, str):
                neutralized = neutralize_untrusted_tags(block)
                changed = changed or neutralized != block
                rebuilt.append(neutralized)
            elif isinstance(block, dict):
                updated_block = block
                block_changed = False
                if isinstance(block.get("text"), str):
                    neutralized_text = neutralize_untrusted_tags(block["text"])
                    if neutralized_text != block["text"]:
                        updated_block = {**updated_block, "text": neutralized_text}
                        block_changed = True
                if "json" in block:
                    neutralized_json, json_changed = _neutralize_json_value(block["json"], neutralize_untrusted_tags)
                    if json_changed:
                        updated_block = {**updated_block, "json": neutralized_json}
                        block_changed = True
                changed = changed or block_changed
                rebuilt.append(updated_block)
            else:
                rebuilt.append(block)
        return (rebuilt, True) if changed else (content, False)
    return content, False


def _neutralize_content(content: object) -> object:
    """Return *content* with untrusted tags neutralized, preserving its shape."""
    return _neutralize_content_checked(content)[0]


def _sanitize_tool_message(message: ToolMessage) -> ToolMessage:
    """Return a copy of *message* with its content neutralized, or the original."""
    new_content, changed = _neutralize_content_checked(message.content)
    if not changed:
        return message
    new_kwargs = dict(message.additional_kwargs or {})
    append_tool_transform(new_kwargs, "sanitized", by="ToolResultSanitizationMiddleware")
    return message.model_copy(update={"content": new_content, "additional_kwargs": new_kwargs})


def _sanitize_result(result: ToolMessage | Command) -> ToolMessage | Command:
    """Neutralize a tool-call result (``ToolMessage`` or ``Command``)."""
    if isinstance(result, ToolMessage):
        return _sanitize_tool_message(result)
    update = getattr(result, "update", None)
    if isinstance(update, dict):
        messages = update.get("messages")
        if isinstance(messages, list) and any(isinstance(m, ToolMessage) for m in messages):
            new_messages = [_sanitize_tool_message(m) if isinstance(m, ToolMessage) else m for m in messages]
            if any(new is not old for new, old in zip(new_messages, messages, strict=True)):
                return dc_replace(result, update={**update, "messages": new_messages})
    return result


class ToolResultSanitizationMiddleware(AgentMiddleware[AgentState]):
    """Escape injection/framework tags in remote tool results before the model sees them.

    Results of the first-party network tools (``web_fetch`` / ``web_search`` /
    ``image_search`` / ``web_capture``) and of the browser tools that return
    page content are rewritten; every other tool's output is returned
    unchanged. Mirrors the user-input guardrail so untrusted remote content and
    untrusted user input receive the same structural neutralization.

    Scope: the built-in web tools are covered by name (``_REMOTE_CONTENT_TOOL_NAMES``),
    and every MCP-sourced tool is covered via its ``deerflow_mcp`` metadata tag —
    an MCP server is third-party remote code, so its results are untrusted by
    default. Neutralization only touches structural control tokens, so benign MCP
    content passes through unchanged.
    """

    def _should_sanitize(self, request: ToolCallRequest) -> bool:
        if request.tool_call.get("name") in _REMOTE_CONTENT_TOOL_NAMES:
            return True
        return is_mcp_tool(getattr(request, "tool", None))

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        result = handler(request)
        if not self._should_sanitize(request):
            return result
        return _sanitize_result(result)

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        result = await handler(request)
        if not self._should_sanitize(request):
            return result
        return _sanitize_result(result)

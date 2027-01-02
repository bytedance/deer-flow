"""Enforce ``tool-policy: strict`` for explicitly slash-activated skills."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.middlewares.skill_activation_middleware import SkillActivationMiddleware, activated_skill_names, recorded_strict_tool_scope
from deerflow.skills.tool_policy import STRICT_POLICY_HOST_TOOL_NAMES, StrictToolScope

logger = logging.getLogger(__name__)

_TOOL_SEARCH_NAME = "tool_search"


class SkillToolPolicyMiddleware(AgentMiddleware[AgentState]):
    """Limit a turn to the tools its strict skills list.

    Skills are advisory by default and pass through untouched. For a strict
    skill the same scope applies at three points: the schemas offered to the
    model, the schemas ``tool_search`` returns and promotes, and dispatch, which
    also covers a call the model invents or a user edits during approval.

    Register it inside ``SkillActivationMiddleware``, whose activation record it
    reads, and outside ``DeferredToolFilterMiddleware``, so that an out-of-scope
    MCP call is refused here and not answered with "call tool_search first".
    """

    def __init__(self, activation: SkillActivationMiddleware) -> None:
        super().__init__()
        self._activation = activation

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "scope": "slash_activated_strict_skills",
            "host_tools": sorted(STRICT_POLICY_HOST_TOOL_NAMES),
        }

    @staticmethod
    def _recorded_scope(request: ModelRequest | ToolCallRequest) -> tuple[bool, StrictToolScope | None]:
        return recorded_strict_tool_scope(getattr(getattr(request, "runtime", None), "context", None))

    @staticmethod
    def _unrecorded_names(request: ModelRequest | ToolCallRequest) -> list[str]:
        state = getattr(request, "state", None)
        messages = state.get("messages") if isinstance(state, Mapping) else getattr(state, "messages", None)
        return activated_skill_names(list(messages or []))

    def _scope(self, request: ModelRequest | ToolCallRequest) -> StrictToolScope | None:
        recorded, scope = self._recorded_scope(request)
        if recorded:
            return scope
        names = self._unrecorded_names(request)
        return self._activation.load_strict_tool_scope(names) if names else None

    async def _ascope(self, request: ModelRequest | ToolCallRequest) -> StrictToolScope | None:
        recorded, scope = self._recorded_scope(request)
        if recorded:
            return scope
        names = self._unrecorded_names(request)
        return await asyncio.to_thread(self._activation.load_strict_tool_scope, names) if names else None

    @staticmethod
    def _filter_tools(request: ModelRequest, scope: StrictToolScope | None) -> ModelRequest:
        if scope is None:
            return request
        # Provider-native tools are plain dicts and run without a ToolNode
        # dispatch, so an unnamed one is dropped too.
        tools = [tool for tool in request.tools if scope.permits(tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", None))]
        return request.override(tools=tools)

    @staticmethod
    def _refusal(request: ToolCallRequest, scope: StrictToolScope | None) -> ToolMessage | None:
        name = str(request.tool_call.get("name") or "")
        if scope is None or scope.permits(name):
            return None
        logger.info("Strict tool policy of skill(s) %s refused tool %s", ", ".join(scope.skill_names), name)
        return ToolMessage(
            content=json.dumps(
                {
                    "error": f"Tool '{name}' is outside the strict tool policy of the active skill. It was not executed. Continue with an allowed tool, or tell the user what the skill cannot do.",
                    "code": "skill_policy.tool_not_allowed",
                    "skills": list(scope.skill_names),
                    "allowed_tools": sorted(scope.allowed_tools),
                },
                ensure_ascii=False,
            ),
            tool_call_id=str(request.tool_call.get("id") or "missing_tool_call_id"),
            name=name,
            status="error",
        )

    @staticmethod
    def _filter_search_result(request: ToolCallRequest, result: ToolMessage | Command, scope: StrictToolScope | None) -> ToolMessage | Command:
        """Drop out-of-scope schemas and promotions from a ``tool_search`` result."""
        if scope is None or request.tool_call.get("name") != _TOOL_SEARCH_NAME:
            return result
        update = result.update if isinstance(result, Command) else None
        promoted = update.get("promoted") if isinstance(update, dict) else None
        names = promoted.get("names") if isinstance(promoted, dict) else None
        if not names:
            # Nothing matched, or the search returned an error: no schema to hide.
            return result
        kept = [name for name in names if scope.permits(name)]
        if len(kept) == len(names):
            return result

        def narrow(message: ToolMessage) -> ToolMessage:
            schemas = json.loads(message.content)
            visible = [schema for schema in schemas if schema["name"] in kept]
            # Ranked searches are capped before this filter, so point the model
            # at exact selection instead of another ranked query.
            if visible:
                content = json.dumps(visible, indent=2, ensure_ascii=False)
            else:
                listed = ", ".join(sorted(scope.allowed_tools)) or "(none)"
                content = f"No matching tool is allowed by the active skill. Its allowed tools are: {listed}. Use select: with one of these names."
            return message.model_copy(update={"content": content})

        return replace(result, update={**update, "promoted": {**promoted, "names": kept}, "messages": [narrow(message) for message in update["messages"]]})

    @override
    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        return handler(self._filter_tools(request, self._scope(request)))

    @override
    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        return await handler(self._filter_tools(request, await self._ascope(request)))

    @override
    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command]) -> ToolMessage | Command:
        scope = self._scope(request)
        refusal = self._refusal(request, scope)
        return refusal if refusal is not None else self._filter_search_result(request, handler(request), scope)

    @override
    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]) -> ToolMessage | Command:
        scope = await self._ascope(request)
        refusal = self._refusal(request, scope)
        return refusal if refusal is not None else self._filter_search_result(request, await handler(request), scope)

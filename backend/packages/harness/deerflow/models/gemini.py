"""Native generateContent compatibility for Gemini."""

from collections.abc import Sequence
from typing import Any

from google.genai.types import Content, FunctionDeclaration, Tool
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_google_genai import ChatGoogleGenerativeAI

from deerflow.sandbox.tools import str_replace_tool


def _str_replace_declaration() -> Tool:
    # The provider's OpenAPI Schema conversion drops the argument alternatives.
    return Tool(
        function_declarations=[
            FunctionDeclaration(
                name=str_replace_tool.name,
                description=str_replace_tool.description,
                parameters_json_schema=str_replace_tool.tool_call_schema.model_json_schema(),
            ),
        ],
    )


def _is_str_replace_tool(tool: Any) -> bool:
    if tool is str_replace_tool:
        return True
    if not isinstance(tool, dict):
        return False
    function = tool.get("function")
    name = tool.get("name")
    if not isinstance(name, str) and isinstance(function, dict):
        name = function.get("name")
    return name == str_replace_tool.name


def _native_tool(tool: Any) -> Any:
    if _is_str_replace_tool(tool):
        return _str_replace_declaration()
    # Gemini's OpenAPI conversion drops nullable on fields inside array items.
    if getattr(tool, "name", None) == "anysearch_batch_search":
        tool = convert_to_openai_tool(tool)
    if isinstance(tool, dict):
        function = tool.get("function", tool)
        if isinstance(function, dict) and function.get("name") == "anysearch_batch_search" and "parameters" in function:
            return Tool(function_declarations=[FunctionDeclaration(name=function["name"], description=function.get("description"), parameters_json_schema=function["parameters"])])
    return tool


def _restore_tool_call_ids(messages: list[BaseMessage], contents: list[Content]) -> None:
    # LangChain emits one model Content per AIMessage. It groups the matching
    # ToolMessages into the following user Content, in tool-result arrival order.
    model_turns = ((index, content) for index, content in enumerate(contents) if content.role == "model")
    ai_messages = (message for message in messages if isinstance(message, AIMessage))
    result_order: dict[str, int] = {}
    for message in messages:
        if isinstance(message, ToolMessage):
            # LangChain consumes only the first result for each ID.
            result_order.setdefault(message.tool_call_id, len(result_order))
    for message, (index, content) in zip(ai_messages, model_turns, strict=True):
        if not message.tool_calls:
            continue
        calls = (part.function_call for part in content.parts or [] if part.function_call is not None)
        for call, tool_call in zip(calls, message.tool_calls, strict=True):
            call.id = tool_call["id"]

        result_names = {call["id"]: call["name"] for call in message.tool_calls if call["id"] in result_order}
        if result_names:
            responses = (part.function_response for part in contents[index + 1].parts or [] if part.function_response is not None)
            for response, call_id in zip(responses, sorted(result_names, key=result_order.__getitem__), strict=True):
                response.id = call_id
                response.name = result_names[call_id]


class GeminiChatModel(ChatGoogleGenerativeAI):
    def bind_tools(self, tools: Sequence[Any], tool_config=None, *, tool_choice=None, **kwargs: Any):
        # A native Google tool triggers LangChain's fallback for the entire
        # list. Keep custom declarations out of that lossy conversion.
        native = []
        other_tools = []
        for tool in tools:
            declaration = _native_tool(tool)
            if declaration is tool:
                other_tools.append(tool)
            else:
                native.append(declaration)
        binding = super().bind_tools(other_tools, tool_config, tool_choice=tool_choice, **kwargs)
        if not native:
            return binding
        return binding.bind(tools=[*binding.kwargs["tools"], *native])

    def _format_tools(self, tools=None, functions=None):
        if tools:
            tools = [_native_tool(tool) for tool in tools]
        return super()._format_tools(tools, functions)


class Gemini38FlashChatModel(GeminiChatModel):
    def _prepare_request(self, messages: list[BaseMessage], **kwargs: Any) -> dict[str, Any]:
        request = super()._prepare_request(messages, **kwargs)
        config = request["config"]
        config.candidate_count = config.temperature = config.top_p = config.top_k = None
        _restore_tool_call_ids(messages, request["contents"])
        return request

"""Native generateContent compatibility for Gemini 3.8 Flash."""

from typing import Any

from google.genai.types import Content
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_google_genai import ChatGoogleGenerativeAI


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


class Gemini38FlashChatModel(ChatGoogleGenerativeAI):
    def _prepare_request(self, messages: list[BaseMessage], **kwargs: Any) -> dict[str, Any]:
        request = super()._prepare_request(messages, **kwargs)
        config = request["config"]
        config.candidate_count = config.temperature = config.top_p = config.top_k = None
        _restore_tool_call_ids(messages, request["contents"])
        return request

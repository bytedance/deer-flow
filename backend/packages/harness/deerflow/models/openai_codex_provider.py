"""Custom OpenAI Codex provider using ChatGPT Codex Responses API.

Uses Codex CLI OAuth tokens with chatgpt.com/backend-api/codex/responses endpoint.
This is the same endpoint that the Codex CLI uses internally.

Supports:
- Auto-load credentials from ~/.codex/auth.json
- Responses API format (not Chat Completions)
- Tool calling
- Streaming (required by the endpoint)
- Retry with exponential backoff
"""

import asyncio
import json
import logging
import time
from typing import Any

import httpx
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deerflow.models.credential_loader import CodexCliCredential, load_codex_cli_credential
from deerflow.utils.file_io import await_drained
from deerflow.utils.retry_after import retry_after_hint_ms

logger = logging.getLogger(__name__)

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"


def _is_valid_call_id(call_id: Any) -> bool:
    """Check call/result correlation IDs without rewriting non-blank values."""
    return isinstance(call_id, str) and bool(call_id.strip())


def _convert_image_block(block: Any) -> dict[str, Any] | None:
    """Return an inline image block as a Responses ``input_image`` part, or None for anything else."""
    if not isinstance(block, dict) or block.get("type") not in ("image", "image_url", "input_image"):
        return None
    detail = block.get("detail")
    if block["type"] == "image":
        # Standard blocks hold base64 data or a URL; Anthropic blocks nest the data in ``source``.
        source = block.get("source")
        if isinstance(source, dict):
            data, mime_type = source.get("data"), source.get("media_type")
        else:
            data, mime_type = block.get("base64") or block.get("data"), block.get("mime_type")
        url = f"data:{mime_type};base64,{data}" if isinstance(data, str) and isinstance(mime_type, str) and mime_type else block.get("url")
    else:
        url = block.get("image_url")
        if isinstance(url, dict):
            url, detail = url.get("url"), url.get("detail")
    # Only inline data is sent as an image. The Codex client no longer sends remote
    # image URLs, and a rejected one in the thread history would fail every later turn.
    if not isinstance(url, str) or not url.lower().startswith("data:") or not url.partition(",")[2].strip():
        return None
    part = {"type": "input_image", "image_url": url}
    if detail in ("auto", "low", "high", "original"):
        part["detail"] = detail
    return part


def _retry_after_ms(error: Exception) -> int | None:
    """Read a bounded retry hint from the error's response headers, if there is one."""
    return retry_after_hint_ms(error, now=time.time())


def _calc_backoff_ms(attempt: int, error: Exception | None = None) -> int:
    """Prefer the server's retry hint, falling back to the local exponential schedule."""
    if error is not None:
        hint_ms = _retry_after_ms(error)
        if hint_ms is not None:
            return hint_ms
    return 2000 * (1 << (attempt - 1))


def _convert_tool_choice(tool_choice: str | dict | bool | None) -> str | dict | None:
    """Normalize LangChain function selection to the Responses API format."""
    if tool_choice is None or tool_choice is False:
        return None
    if tool_choice is True or tool_choice == "any":
        return "required"
    if isinstance(tool_choice, str) and tool_choice:
        if tool_choice in ("auto", "none", "required"):
            return tool_choice
        return {"type": "function", "name": tool_choice}
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        function = tool_choice.get("function", tool_choice)
        if isinstance(function, dict) and isinstance(function.get("name"), str) and function["name"]:
            return {"type": "function", "name": function["name"]}
    raise ValueError("tool_choice must be auto, none, required, any, a function name/selection, a boolean, or None")


def _validate_tool_choice(tool_choice: str | dict | None, tools: list[dict]) -> None:
    """Check forced choices against the function tools that will be sent."""
    if tool_choice == "required" and not tools:
        raise ValueError("tool_choice='required' needs at least one function tool")
    if isinstance(tool_choice, dict) and not any(tool["name"] == tool_choice["name"] for tool in tools):
        raise ValueError("tool_choice must select a function present in tools")


def _build_usage_metadata(oai_usage: dict) -> dict:
    """Convert Codex/Responses API usage dict to LangChain usage_metadata format.

    Maps OpenAI Responses API token usage fields to the dict structure that
    LangChain AIMessage.usage_metadata expects. This avoids depending on
    langchain_openai private helpers like ``_create_usage_metadata_responses``.
    """
    input_tokens = oai_usage.get("input_tokens", 0)
    output_tokens = oai_usage.get("output_tokens", 0)
    total_tokens = oai_usage.get("total_tokens", input_tokens + output_tokens)
    metadata: dict = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }
    input_details = oai_usage.get("input_tokens_details") or {}
    output_details = oai_usage.get("output_tokens_details") or {}
    cache_read = input_details.get("cached_tokens")
    if cache_read is not None:
        metadata["input_token_details"] = {"cache_read": cache_read}
    reasoning = output_details.get("reasoning_tokens")
    if reasoning is not None:
        metadata["output_token_details"] = {"reasoning": reasoning}
    return metadata


MAX_RETRIES = 3


class _CodexResponseCollector:
    """Shared terminal-event and output recovery semantics for both transports."""

    def __init__(self) -> None:
        self.completed_response: dict | None = None
        self.output_items: dict[int, dict[str, Any]] = {}

    def feed(self, data: dict[str, Any]) -> bool:
        """Return True at completion, before requesting another transport read."""
        event_type = data.get("type")
        if event_type == "response.output_item.done":
            output_index = data.get("output_index")
            output_item = data.get("item")
            if isinstance(output_index, int) and isinstance(output_item, dict):
                self.output_items[output_index] = output_item
        elif event_type == "response.completed":
            self.completed_response = data["response"]
            return True
        elif event_type in ("response.failed", "response.incomplete", "error"):
            response = data.get("response") or {}
            if event_type == "error":
                details = data.get("error") or data
            elif not isinstance(response, dict):
                details = response
            elif event_type == "response.failed":
                details = response.get("error") or {}
            else:
                details = response.get("incomplete_details") or {}
            if not isinstance(details, dict):
                details = {"message": str(details)}
            code = details.get("code")
            reason = details.get("message") or details.get("reason") or "No details provided"
            code_suffix = f" ({code})" if code else ""
            raise RuntimeError(f"Codex API {event_type}{code_suffix}: {reason}")
        return False

    def finish(self) -> dict:
        if not self.completed_response:
            raise RuntimeError("Codex API stream ended without response.completed event")
        completed = self.completed_response
        # The completed response can omit content already emitted as done items.
        if self.output_items:
            response_output = completed.get("output")
            merged = list(response_output) if isinstance(response_output, list) else []
            max_index = max(max(self.output_items), len(merged) - 1)
            if len(merged) <= max_index:
                merged.extend([None] * (max_index + 1 - len(merged)))
            for index, item in self.output_items.items():
                if not isinstance(merged[index], dict):
                    merged[index] = item
            completed = dict(completed)
            completed["output"] = [item for item in merged if isinstance(item, dict)]
        return completed


class CodexChatModel(BaseChatModel):
    """LangChain chat model using ChatGPT Codex Responses API.

    Config example:
        - name: gpt-5.4
          use: deerflow.models.openai_codex_provider:CodexChatModel
          model: gpt-5.4
          reasoning_effort: medium
    """

    model: str = "gpt-5.4"
    reasoning_effort: str = "medium"
    retry_max_attempts: int = MAX_RETRIES
    _access_token: str = ""
    _account_id: str = ""

    model_config = {"arbitrary_types_allowed": True}

    @classmethod
    def is_lc_serializable(cls) -> bool:
        return True

    @property
    def _llm_type(self) -> str:
        return "codex-responses"

    def _validate_retry_config(self) -> None:
        if self.retry_max_attempts < 1:
            raise ValueError("retry_max_attempts must be >= 1")

    def model_post_init(self, __context: Any) -> None:
        """Auto-load Codex CLI credentials."""
        from deerflow.models.request_admission import RequestAdmission

        self._validate_retry_config()
        if isinstance(self.rate_limiter, RequestAdmission):
            # Wrapper retries bypass BaseChatModel's admission hook. Leave
            # paced retries to the LLM middleware.
            if self.retry_max_attempts != 1:
                logger.warning("Request admission enabled; ignoring configured retry_max_attempts=%d; provider retries are handled by middleware", self.retry_max_attempts)
            self.retry_max_attempts = 1

        cred = self._load_codex_auth()
        if cred:
            self._access_token = cred.access_token
            self._account_id = cred.account_id
            logger.info(f"Using Codex CLI credential (account: {self._account_id[:8]}...)")
        else:
            raise ValueError("Codex CLI credential not found. Expected ~/.codex/auth.json or CODEX_AUTH_PATH.")

        super().model_post_init(__context)

    def _load_codex_auth(self) -> CodexCliCredential | None:
        """Load access_token and account_id from Codex CLI auth."""
        return load_codex_cli_credential()

    @classmethod
    def _normalize_content(cls, content: Any) -> str:
        """Flatten LangChain content blocks into plain text for Codex."""
        if isinstance(content, str):
            return content

        if isinstance(content, list):
            parts = [cls._normalize_content(item) for item in content]
            return "\n".join(part for part in parts if part)

        if isinstance(content, dict):
            for key in ("text", "output"):
                value = content.get(key)
                if isinstance(value, str):
                    return value
            nested_content = content.get("content")
            if nested_content is not None:
                return cls._normalize_content(nested_content)
            try:
                return json.dumps(content, ensure_ascii=False)
            except TypeError:
                return str(content)

        try:
            return json.dumps(content, ensure_ascii=False)
        except TypeError:
            return str(content)

    @classmethod
    def _convert_input_content(cls, content: Any) -> str | list[dict[str, Any]]:
        """Convert user or tool-result content, keeping inline images as image parts.

        Content without inline images stays a plain string.
        """
        if not isinstance(content, list):
            return cls._normalize_content(content)
        images = [_convert_image_block(block) for block in content]
        if not any(images):
            return cls._normalize_content(content)
        parts: list[dict[str, Any]] = []
        for block, image in zip(content, images):
            if image is not None:
                parts.append(image)
            elif text := cls._normalize_content(block):
                parts.append({"type": "input_text", "text": text})
        return parts

    def _convert_messages(self, messages: list[BaseMessage]) -> tuple[str, list[dict]]:
        """Convert LangChain messages to Responses API format.

        Returns (instructions, input_items).
        """
        instructions_parts: list[str] = []
        input_items = []

        for msg in messages:
            if isinstance(msg, SystemMessage):
                content = self._normalize_content(msg.content)
                if content:
                    instructions_parts.append(content)
            elif isinstance(msg, HumanMessage):
                input_items.append({"role": "user", "content": self._convert_input_content(msg.content)})
            elif isinstance(msg, AIMessage):
                if msg.content:
                    content = self._normalize_content(msg.content)
                    input_items.append({"role": "assistant", "content": content})
                # Malformed calls are parked on ``invalid_tool_calls``, but
                # DanglingToolCallMiddleware answers them with a placeholder ToolMessage;
                # Responses rejects that function_call_output unless its function_call
                # item is in the request too.
                #
                # A function_call item needs both a name and a call_id, and every
                # InvalidToolCall field is nullable, so a call missing either is dropped
                # rather than serialized as a schema-invalid item. Dropping one cannot
                # orphan a placeholder ToolMessage: the middleware mints a synthetic id
                # and a fallback name for exactly these calls before serialization, so a
                # call still missing them here has no placeholder to pair with.
                for tc in [*msg.tool_calls, *(msg.invalid_tool_calls or [])]:
                    name = tc.get("name")
                    call_id = tc.get("id")
                    if not (isinstance(name, str) and name):
                        continue
                    if not _is_valid_call_id(call_id):
                        continue
                    args = tc.get("args")
                    input_items.append(
                        {
                            "type": "function_call",
                            "name": name,
                            "arguments": json.dumps(args) if isinstance(args, dict) else (args or "{}"),
                            "call_id": call_id,
                        }
                    )
            elif isinstance(msg, ToolMessage):
                # A blank ID cannot identify the call this result answers.
                if not _is_valid_call_id(msg.tool_call_id):
                    content = self._normalize_content(msg.content)
                    logger.warning("Dropping tool result with blank call_id (content %d chars)", len(content))
                    continue
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": msg.tool_call_id,
                        "output": self._convert_input_content(msg.content),
                    }
                )

        instructions = "\n\n".join(instructions_parts) or "You are a helpful assistant."

        return instructions, input_items

    def _convert_tools(self, tools: list[dict]) -> list[dict]:
        """Convert LangChain tool format to Responses API format."""
        responses_tools = []
        for tool in tools:
            if tool.get("type") == "function" and "function" in tool:
                fn = tool["function"]
            elif "name" in tool:
                fn = tool
            else:
                continue
            converted = {
                "type": "function",
                "name": fn["name"],
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {}),
            }
            # Omitting strict is not equivalent to the caller's explicit False.
            if fn.get("strict") is not None:
                converted["strict"] = fn["strict"]
            responses_tools.append(converted)
        return responses_tools

    def _prepare_request(self, messages: list[BaseMessage], tools: list[dict] | None, tool_choice: str | dict | bool | None) -> tuple[dict, dict]:
        """Build the same validated request for synchronous and async callers."""
        instructions, input_items = self._convert_messages(messages)

        payload = {
            "model": self.model,
            "instructions": instructions,
            "input": input_items,
            "store": False,
            "stream": True,
            "reasoning": {"effort": self.reasoning_effort, "summary": "detailed"} if self.reasoning_effort != "none" else {"effort": "none"},
        }

        converted_tools = self._convert_tools(tools or [])
        converted_choice = _convert_tool_choice(tool_choice)
        _validate_tool_choice(converted_choice, converted_tools)
        if converted_tools:
            payload["tools"] = converted_tools
        if converted_choice is not None:
            payload["tool_choice"] = converted_choice

        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "ChatGPT-Account-ID": self._account_id,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "originator": "codex_cli_rs",
        }
        return headers, payload

    def _call_codex_api(self, messages: list[BaseMessage], tools: list[dict] | None = None, tool_choice: str | dict | bool | None = None) -> dict:
        """Call the Codex Responses API and return the completed response."""
        headers, payload = self._prepare_request(messages, tools, tool_choice)

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return self._stream_response(headers, payload)
            except httpx.HTTPStatusError as e:
                last_error = e
                if e.response.status_code in (429, 500, 529):
                    if attempt >= self.retry_max_attempts:
                        raise
                    wait_ms = _calc_backoff_ms(attempt, e)
                    logger.warning(f"Codex API error {e.response.status_code}, retrying {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                    time.sleep(wait_ms / 1000)
                else:
                    raise
            except Exception:
                raise

        raise last_error

    async def _acall_codex_api(self, messages: list[BaseMessage], tools: list[dict] | None = None, tool_choice: str | dict | bool | None = None) -> dict:
        """Own the HTTP operation in the caller task, including retry waits."""
        headers, payload = self._prepare_request(messages, tools, tool_choice)
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return await self._astream_response(headers, payload)
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in (429, 500, 529) or attempt >= self.retry_max_attempts:
                    raise
                wait_ms = _calc_backoff_ms(attempt, error)
                logger.warning(f"Codex API error {error.response.status_code}, retrying {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                await asyncio.sleep(wait_ms / 1000)
        raise RuntimeError("Codex API retry attempts exhausted")

    def _stream_response(self, headers: dict, payload: dict) -> dict:
        """Stream SSE from Codex API and collect the final response."""
        collector = _CodexResponseCollector()
        with httpx.Client(timeout=300) as client:
            with client.stream("POST", f"{CODEX_BASE_URL}/responses", headers=headers, json=payload) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    data = self._parse_sse_data_line(line)
                    if data and collector.feed(data):
                        break
        return collector.finish()

    async def _astream_response(self, headers: dict, payload: dict) -> dict:
        """Consume SSE asynchronously so cancellation closes the owned stream."""
        # Loading the default TLS trust store performs filesystem I/O. Do it
        # before constructing a client: cancellation here owns no HTTP handles.
        verify = await asyncio.to_thread(httpx.create_ssl_context)
        collector = _CodexResponseCollector()
        client = httpx.AsyncClient(timeout=300, verify=verify)
        try:
            async with client.stream("POST", f"{CODEX_BASE_URL}/responses", headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    data = self._parse_sse_data_line(line)
                    if data and collector.feed(data):
                        break
        finally:
            await await_drained(client.aclose())
        return collector.finish()

    @staticmethod
    def _parse_sse_data_line(line: str) -> dict[str, Any] | None:
        """Parse a data line from the SSE stream, skipping terminal markers."""
        if not line.startswith("data:"):
            return None

        raw_data = line[5:].strip()
        if not raw_data or raw_data == "[DONE]":
            return None

        try:
            data = json.loads(raw_data)
        except json.JSONDecodeError:
            logger.debug(f"Skipping non-JSON Codex SSE frame: {raw_data}")
            return None

        return data if isinstance(data, dict) else None

    def _parse_tool_call_arguments(self, output_item: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Parse function-call arguments, surfacing malformed payloads safely."""
        raw_arguments = output_item.get("arguments", "{}")
        if isinstance(raw_arguments, dict):
            return raw_arguments, None

        normalized_arguments = raw_arguments or "{}"
        try:
            parsed_arguments = json.loads(normalized_arguments)
        except (TypeError, json.JSONDecodeError) as exc:
            return None, {
                "type": "invalid_tool_call",
                "name": output_item.get("name"),
                "args": str(raw_arguments),
                "id": output_item.get("call_id"),
                "error": f"Failed to parse tool arguments: {exc}",
            }

        if not isinstance(parsed_arguments, dict):
            return None, {
                "type": "invalid_tool_call",
                "name": output_item.get("name"),
                "args": str(raw_arguments),
                "id": output_item.get("call_id"),
                "error": "Tool arguments must decode to a JSON object.",
            }

        return parsed_arguments, None

    def _parse_response(self, response: dict) -> ChatResult:
        """Parse Codex Responses API response into LangChain ChatResult."""
        content = ""
        tool_calls = []
        invalid_tool_calls = []
        reasoning_content = ""
        refusal_parts = []

        for output_item in response.get("output", []):
            if output_item.get("type") == "reasoning":
                # Extract reasoning summary text
                for summary_item in output_item.get("summary", []):
                    if isinstance(summary_item, dict) and summary_item.get("type") == "summary_text":
                        reasoning_content += summary_item.get("text", "")
                    elif isinstance(summary_item, str):
                        reasoning_content += summary_item
            elif output_item.get("type") == "message":
                for part in output_item.get("content", []):
                    if part.get("type") == "output_text":
                        content += part.get("text", "")
                    elif part.get("type") == "refusal":
                        refusal = part.get("refusal")
                        if isinstance(refusal, str) and refusal.strip():
                            # A completed refusal is visible response text, not an
                            # empty completion for the error middleware to retry.
                            content += refusal
                            refusal_parts.append(refusal)
            elif output_item.get("type") == "function_call":
                parsed_arguments, invalid_tool_call = self._parse_tool_call_arguments(output_item)
                if invalid_tool_call:
                    invalid_tool_calls.append(invalid_tool_call)
                    continue

                tool_calls.append(
                    {
                        "name": output_item["name"],
                        "args": parsed_arguments or {},
                        "id": output_item.get("call_id", ""),
                        "type": "tool_call",
                    }
                )

        usage = response.get("usage") or {}
        usage_metadata = _build_usage_metadata(usage) if usage else None
        additional_kwargs = {}
        if reasoning_content:
            additional_kwargs["reasoning_content"] = reasoning_content
        if refusal_parts:
            additional_kwargs["refusal"] = "".join(refusal_parts)

        response_metadata = {
            "model": response.get("model", self.model),
            "usage": usage,
        }
        if refusal_parts:
            response_metadata["finish_reason"] = "refusal"

        message = AIMessage(
            content=content,
            tool_calls=tool_calls if tool_calls else [],
            invalid_tool_calls=invalid_tool_calls,
            additional_kwargs=additional_kwargs,
            usage_metadata=usage_metadata,
            response_metadata=response_metadata,
        )

        return ChatResult(
            generations=[ChatGeneration(message=message)],
            llm_output={
                "token_usage": {
                    "prompt_tokens": usage.get("input_tokens", 0),
                    "completion_tokens": usage.get("output_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                },
                "model_name": response.get("model", self.model),
            },
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Generate a response using Codex Responses API."""
        tools = kwargs.get("tools", None)
        response = self._call_codex_api(messages, tools=tools, tool_choice=kwargs.get("tool_choice"))
        return self._parse_response(response)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Generate without leaving synchronous HTTP work in an executor."""
        response = await self._acall_codex_api(messages, tools=kwargs.get("tools"), tool_choice=kwargs.get("tool_choice"))
        return self._parse_response(response)

    def bind_tools(self, tools: list, *, tool_choice: str | dict | bool | None = None, **kwargs: Any) -> Any:
        """Bind function tools and their selection policy."""
        from langchain_core.runnables import RunnableBinding
        from langchain_core.tools import BaseTool
        from langchain_core.utils.function_calling import convert_to_openai_function

        converted_choice = _convert_tool_choice(tool_choice)
        formatted_tools = []
        for tool in tools:
            if isinstance(tool, BaseTool):
                try:
                    fn = convert_to_openai_function(tool)
                    formatted_tools.extend(self._convert_tools([fn]))
                except Exception:
                    formatted_tools.append(
                        {
                            "type": "function",
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": {"type": "object", "properties": {}},
                        }
                    )
            elif isinstance(tool, dict):
                if "function" in tool:
                    formatted_tools.extend(self._convert_tools([{"type": "function", "function": tool["function"]}]))
                else:
                    formatted_tools.append(tool)

        _validate_tool_choice(converted_choice, self._convert_tools(formatted_tools))
        return RunnableBinding(bound=self, kwargs={"tools": formatted_tools, "tool_choice": converted_choice}, **kwargs)

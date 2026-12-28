"""Custom Claude provider with OAuth Bearer auth, prompt caching, and smart thinking.

Supports two authentication modes:
  1. Standard API key (x-api-key header) — default ChatAnthropic behavior
  2. Claude Code OAuth token (Authorization: Bearer header)
     - Detected by sk-ant-oat prefix
     - Requires anthropic-beta: oauth-2025-04-20,claude-code-20250219
     - Requires billing header in system prompt for all OAuth requests

Auto-loads credentials from explicit runtime handoff:
  - $ANTHROPIC_API_KEY environment variable
  - $CLAUDE_CODE_OAUTH_TOKEN or $ANTHROPIC_AUTH_TOKEN
  - $CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR
  - $CLAUDE_CODE_CREDENTIALS_PATH
  - ~/.claude/.credentials.json
"""

import hashlib
import json
import logging
import os
import re
import socket
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import anthropic
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from pydantic import PrivateAttr

from deerflow.models.credential_loader import OAUTH_ANTHROPIC_BETAS
from deerflow.utils.retry_after import retry_after_hint_ms

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
THINKING_BUDGET_RATIO = 0.8
MIN_THINKING_BUDGET_TOKENS = 1024
INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"
# Manual interleaving is supported by Sonnet 4/4.5/4.6 and Opus 4/4.1/4.5,
# including the 4-0 aliases and dated model IDs. Haiku 4.5 and Opus 4.6
# accept the beta header but do not interleave in manual thinking mode.
_MANUAL_INTERLEAVED_MODEL = re.compile(r"claude-(?:sonnet-4(?:-[056])?|opus-4(?:-[015])?)(?:-\d{8})?")

# Billing header required by Anthropic API for OAuth token access.
# Must be the first system prompt block. Format mirrors Claude Code CLI.
# Override with ANTHROPIC_BILLING_HEADER env var if the hardcoded version drifts.
_DEFAULT_BILLING_HEADER = "x-anthropic-billing-header: cc_version=2.1.85.351; cc_entrypoint=cli; cch=6c6d5;"
OAUTH_BILLING_HEADER = os.environ.get("ANTHROPIC_BILLING_HEADER", _DEFAULT_BILLING_HEADER)
_UNSUPPORTED_ANTHROPIC_TOP_LEVEL_SCHEMA_KEYS = ("oneOf", "anyOf", "allOf", "not")


def _sanitize_anthropic_tool(tool: Any) -> Any:
    """Strip root-level schema combinators rejected by Anthropic's Messages API.

    Anthropic rejects ``tools[].input_schema`` objects containing top-level
    ``oneOf`` / ``anyOf`` / ``allOf`` / ``not`` (HTTP 400), while still
    accepting those combinators inside nested property schemas. Copies are
    returned so caller-owned tool dicts and Pydantic schemas remain untouched.
    """
    if not isinstance(tool, Mapping):
        return tool
    input_schema = tool.get("input_schema")
    if not isinstance(input_schema, Mapping):
        return tool
    if input_schema.get("type") != "object" and "properties" not in input_schema:
        return tool
    if not any(key in input_schema for key in _UNSUPPORTED_ANTHROPIC_TOP_LEVEL_SCHEMA_KEYS):
        return tool
    cleaned_schema = {key: value for key, value in input_schema.items() if key not in _UNSUPPORTED_ANTHROPIC_TOP_LEVEL_SCHEMA_KEYS}
    return {**tool, "input_schema": cleaned_schema}


def _sanitize_anthropic_tools(tools: Sequence[Any]) -> list[Any]:
    changed = not isinstance(tools, list)
    sanitized: list[Any] = []
    for tool in tools:
        cleaned = _sanitize_anthropic_tool(tool)
        if cleaned is not tool:
            changed = True
        sanitized.append(cleaned)
    return sanitized if changed else tools


class GuardedChatAnthropic(ChatAnthropic):
    """ChatAnthropic wrapper that normalizes root-level tool input schemas."""

    def bind_tools(
        self,
        tools: Sequence[Mapping[str, Any] | type | Callable | BaseTool],
        *,
        tool_choice: dict[str, str] | str | None = None,
        parallel_tool_calls: bool | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        binding = super().bind_tools(
            tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            strict=strict,
            **kwargs,
        )
        bound_tools = binding.kwargs.get("tools")
        if isinstance(bound_tools, (list, tuple)):
            sanitized = _sanitize_anthropic_tools(bound_tools)
            if sanitized is not bound_tools:
                return binding.bind(tools=sanitized)
        return binding

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        tools = payload.get("tools")
        if isinstance(tools, (list, tuple)):
            payload["tools"] = _sanitize_anthropic_tools(tools)
        return payload


class ClaudeChatModel(GuardedChatAnthropic):
    """ChatAnthropic with OAuth Bearer auth, prompt caching, and smart thinking.

    Config example:
        - name: claude-sonnet-4.6
          use: deerflow.models.claude_provider:ClaudeChatModel
          model: claude-sonnet-4-6
          max_tokens: 16384
          enable_prompt_caching: true
    """

    # Custom fields
    enable_prompt_caching: bool = True
    prompt_cache_size: int = 3
    auto_thinking_budget: bool = True
    retry_max_attempts: int = MAX_RETRIES
    # False pins the model to its configured api_key: an empty or placeholder key is an
    # error instead of falling back to Claude Code CLI credentials (managed profiles).
    allow_cli_credentials: bool = True
    _is_oauth: bool = PrivateAttr(default=False)
    _oauth_access_token: str = PrivateAttr(default="")

    model_config = {"arbitrary_types_allowed": True}

    def _validate_retry_config(self) -> None:
        if self.retry_max_attempts < 1:
            raise ValueError("retry_max_attempts must be >= 1")

    def model_post_init(self, __context: Any) -> None:
        """Auto-load credentials and configure OAuth if needed."""
        from pydantic import SecretStr

        from deerflow.models.credential_loader import (
            is_oauth_token,
            load_claude_code_credential,
        )
        from deerflow.models.request_admission import RequestAdmission

        self._validate_retry_config()
        if isinstance(self.rate_limiter, RequestAdmission):
            # These wrapper retries, like SDK retries, bypass BaseChatModel's
            # admission hook. Leave paced retries to the LLM middleware.
            if self.retry_max_attempts != 1:
                logger.warning("Request admission enabled; ignoring configured retry_max_attempts=%d; provider retries are handled by middleware", self.retry_max_attempts)
            self.retry_max_attempts = 1

        # Extract actual key value (SecretStr.str() returns '**********')
        current_key = ""
        if self.anthropic_api_key:
            if hasattr(self.anthropic_api_key, "get_secret_value"):
                current_key = self.anthropic_api_key.get_secret_value()
            else:
                current_key = str(self.anthropic_api_key)

        # Try the explicit Claude Code OAuth handoff sources if no valid key.
        if not current_key or current_key in ("your-anthropic-api-key",):
            if not self.allow_cli_credentials:
                raise ValueError("An Anthropic API key is required; Claude Code CLI credentials are not used for this model")
            cred = load_claude_code_credential()
            if cred:
                current_key = cred.access_token
                logger.warning(f"No usable Anthropic API key configured; using Claude Code CLI credential (source: {cred.source}), prompt caching is disabled")
            else:
                logger.warning("No Anthropic API key or explicit Claude Code OAuth credential found.")

        # Detect OAuth token and configure Bearer auth
        if is_oauth_token(current_key):
            self._is_oauth = True
            self._oauth_access_token = current_key
            # Set the token as api_key temporarily (will be swapped to auth_token on client)
            self.anthropic_api_key = SecretStr(current_key)
            # Add required beta headers for OAuth
            self.default_headers = {
                **(self.default_headers or {}),
                "anthropic-beta": OAUTH_ANTHROPIC_BETAS,
            }
            # OAuth tokens have a limit of 4 cache_control blocks — disable prompt caching
            self.enable_prompt_caching = False
            logger.info("OAuth token detected — will use Authorization: Bearer header")
        else:
            if current_key:
                self.anthropic_api_key = SecretStr(current_key)

        # Ensure api_key is SecretStr
        if isinstance(self.anthropic_api_key, str):
            self.anthropic_api_key = SecretStr(self.anthropic_api_key)

        super().model_post_init(__context)

        # Patch clients immediately after creation for OAuth Bearer auth.
        # This must happen after super() because clients are lazily created.
        if self._is_oauth:
            self._patch_client_oauth(self._client)
            self._patch_client_oauth(self._async_client)

    def _patch_client_oauth(self, client: Any) -> None:
        """Swap api_key → auth_token on an Anthropic SDK client for OAuth Bearer auth."""
        if hasattr(client, "api_key") and hasattr(client, "auth_token"):
            client.api_key = None
            client.auth_token = self._oauth_access_token

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        """Override to inject prompt caching, thinking budget, and OAuth billing."""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)

        if self._is_oauth:
            self._apply_oauth_billing(payload)
            self._apply_oauth_betas(payload)

        if self.enable_prompt_caching:
            self._apply_prompt_caching(payload)
        else:
            # Checkpoints written before breakpoints were placed on copies can
            # carry markers on old blocks; a thread with more than four of them
            # must not stay broken just because caching was switched off.
            self._strip_cache_control(payload)

        if self.auto_thinking_budget:
            self._apply_thinking_budget(payload)

        return payload

    def _apply_oauth_billing(self, payload: dict) -> None:
        """Inject the billing header block required for all OAuth requests.

        The billing block is always placed first in the system list, removing any
        existing occurrence to avoid duplication or out-of-order positioning.
        """
        billing_block = {"type": "text", "text": OAUTH_BILLING_HEADER}

        system = payload.get("system")
        if isinstance(system, list):
            # Remove any existing billing blocks, then insert a single one at index 0.
            filtered = [b for b in system if not (isinstance(b, dict) and OAUTH_BILLING_HEADER in b.get("text", ""))]
            payload["system"] = [billing_block] + filtered
        elif isinstance(system, str):
            if OAUTH_BILLING_HEADER in system:
                payload["system"] = [billing_block]
            else:
                payload["system"] = [billing_block, {"type": "text", "text": system}]
        else:
            payload["system"] = [billing_block]

        # Add metadata.user_id required by the API for OAuth billing validation
        if not isinstance(payload.get("metadata"), dict):
            payload["metadata"] = {}
        if "user_id" not in payload["metadata"]:
            # Generate a stable device_id from the machine's hostname
            hostname = socket.gethostname()
            device_id = hashlib.sha256(f"deerflow-{hostname}".encode()).hexdigest()
            session_id = str(uuid.uuid4())
            payload["metadata"]["user_id"] = json.dumps(
                {
                    "device_id": device_id,
                    "account_uuid": "deerflow",
                    "session_id": session_id,
                }
            )

    @staticmethod
    def _apply_oauth_betas(payload: dict) -> None:
        """Keep the OAuth betas in a request that sends its own ``betas``.

        ``model_post_init`` puts the OAuth betas in the client's default
        ``anthropic-beta`` header, but the SDK sends a request's ``betas`` as
        that header instead of the default. A request carries ``betas`` when
        they are configured or passed per call, and langchain-anthropic adds
        them for server tools, MCP servers and task budgets. Without
        ``oauth-2025-04-20`` Anthropic rejects the Bearer token, so the OAuth
        betas go first in any such list, including an empty one. Requests
        without ``betas`` or a beta header keep the default header.

        An ``anthropic-beta`` in the request's ``extra_headers`` replaces both
        the default and the ``betas`` header, so it gets the same merge.

        The list and the headers are rebuilt rather than changed in place: the
        payload's ``betas`` can be ``self.betas`` itself, and its
        ``extra_headers`` can be the dict in ``self.model_kwargs``.
        """
        oauth_betas = OAUTH_ANTHROPIC_BETAS.split(",")

        def with_oauth_betas(betas: Any) -> list:
            return [*oauth_betas, *(beta for beta in betas if beta not in oauth_betas)]

        betas = payload.get("betas")
        if betas is not None:
            payload["betas"] = with_oauth_betas(betas)

        extra_headers = payload.get("extra_headers")
        if isinstance(extra_headers, dict):
            headers = dict(extra_headers)
            for key, value in extra_headers.items():
                if key.lower() == "anthropic-beta" and isinstance(value, str):
                    headers[key] = ",".join(with_oauth_betas(beta.strip() for beta in value.split(",") if beta.strip()))
            payload["extra_headers"] = headers

    def _apply_prompt_caching(self, payload: dict) -> None:
        """Apply ephemeral cache_control to system, recent messages, and last tool definition.

        Uses a budget of MAX_CACHE_BREAKPOINTS (4) breakpoints — the hard limit
        enforced by both the Anthropic API and AWS Bedrock.  Breakpoints are
        placed on the *last* eligible blocks because later breakpoints cover a
        larger prefix and yield better cache hit rates.

        Thinking and redacted-thinking blocks cannot carry cache_control.
        Preserve them in the cached prefix, but exclude them as breakpoints.

        The budget covers the whole request, so markers already present are
        dropped first.  Checkpoints written before breakpoints were placed on
        copies can still carry markers on old blocks, and those would otherwise
        push every later request of the thread past the limit.  A marked block
        is always a copy; ``_strip_cache_control`` explains why.

        The system prompt is expected to be fully static (no per-user memory or
        current date).  Dynamic context is injected per-turn via
        DynamicContextMiddleware as a <system-reminder> in the first HumanMessage.
        """
        MAX_CACHE_BREAKPOINTS = 4

        # Must run first: stripping leaves every list and message dict below
        # owned by this payload, which is what makes replacing a candidate
        # slot (and writing msg["content"]) safe for any payload.
        self._strip_cache_control(payload)

        # Collect candidate slots (list, index) in document order:
        #   1. system text blocks
        #   2. content blocks of the last prompt_cache_size messages
        #   3. the last tool definition
        candidates: list[tuple[list, int]] = []

        # 1. System blocks
        system = payload.get("system")
        if system and isinstance(system, list):
            for index, block in enumerate(system):
                if isinstance(block, dict) and block.get("type") == "text":
                    candidates.append((system, index))
        elif system and isinstance(system, str):
            payload["system"] = [{"type": "text", "text": system}]
            candidates.append((payload["system"], 0))

        # 2. Recent message blocks
        messages = payload.get("messages", [])
        cache_start = max(0, len(messages) - self.prompt_cache_size)
        for i in range(cache_start, len(messages)):
            msg = messages[i]
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for index, block in enumerate(content):
                    if isinstance(block, dict) and block.get("type") not in ("thinking", "redacted_thinking"):
                        candidates.append((content, index))
            elif isinstance(content, str) and content:
                msg["content"] = [{"type": "text", "text": content}]
                candidates.append((msg["content"], 0))

        # 3. Last tool definition
        tools = payload.get("tools", [])
        if tools and isinstance(tools[-1], dict):
            candidates.append((tools, len(tools) - 1))

        # Apply cache_control only to the last MAX_CACHE_BREAKPOINTS candidates
        # to stay within the API limit.
        for container, index in candidates[-MAX_CACHE_BREAKPOINTS:]:
            container[index] = {**container[index], "cache_control": {"type": "ephemeral"}}

    def _uses_manual_interleaved_thinking(self, payload: dict) -> bool:
        """Resolve the beta header with the Anthropic SDK's request precedence."""
        if not payload.get("tools") or not _MANUAL_INTERLEAVED_MODEL.fullmatch(payload.get("model", self.model)):
            return False

        headers = dict(self.default_headers or {})
        betas = payload.get("betas")
        if isinstance(betas, (list, tuple)):
            headers["anthropic-beta"] = ",".join(str(beta) for beta in betas)
        headers.update(payload.get("extra_headers") or {})
        return any(INTERLEAVED_THINKING_BETA in (beta.strip() for beta in value.split(",")) for key, value in headers.items() if key.lower() == "anthropic-beta" and isinstance(value, str))

    def _apply_thinking_budget(self, payload: dict) -> None:
        """Validate manual thinking and allocate an unset budget (80% of max_tokens)."""
        thinking = payload.get("thinking")
        if not thinking or not isinstance(thinking, dict):
            return
        if thinking.get("type") != "enabled":
            return
        interleaved = self._uses_manual_interleaved_thinking(payload)
        max_tokens = payload.get("max_tokens", 8192)
        minimum_max_tokens = 0 if interleaved else MIN_THINKING_BUDGET_TOKENS
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= minimum_max_tokens:
            raise ValueError(f"Claude extended thinking requires integer max_tokens > {minimum_max_tokens}; got {max_tokens}")

        budget_tokens = thinking.get("budget_tokens")
        if budget_tokens is not None:
            if not isinstance(budget_tokens, int) or isinstance(budget_tokens, bool) or budget_tokens < MIN_THINKING_BUDGET_TOKENS or (not interleaved and budget_tokens >= max_tokens):
                upper_bound = "" if interleaved else f" and strictly less than max_tokens ({max_tokens})"
                raise ValueError(f"Claude extended thinking requires budget_tokens to be an integer at least {MIN_THINKING_BUDGET_TOKENS}{upper_bound}; got {budget_tokens}")
            return

        payload["thinking"] = {
            **thinking,
            "budget_tokens": max(
                MIN_THINKING_BUDGET_TOKENS,
                int(max_tokens * THINKING_BUDGET_RATIO),
            ),
        }

    @staticmethod
    def _strip_cache_control(payload: dict) -> None:
        """Remove cache_control markers without writing into the payload's objects.

        Every request is stripped: prompt caching strips before placing its own
        breakpoints, a request without caching is stripped in
        ``_get_request_payload``, and OAuth requests again before they reach
        Anthropic.

        The payload shares objects with the caller.  langchain-anthropic passes
        Claude-native blocks (an image or document with a ``source``, a search
        result) and list-form system blocks through by reference, and a reused
        tool binding passes its own tool dicts.  Changing them in place changes
        the thread's messages, and a marker written there is checkpointed with
        them.  So a block that carries a marker is copied without it, and the
        system, message, content and tool lists and every message dict are
        replaced with copies.  langchain-anthropic already builds fresh message
        dicts and content lists, so those copies are defensive; they are what
        lets ``_apply_prompt_caching`` write into them for any payload.
        """

        def without_markers(items: list) -> list:
            return [{key: value for key, value in item.items() if key != "cache_control"} if isinstance(item, dict) and "cache_control" in item else item for item in items]

        system = payload.get("system")
        if isinstance(system, list):
            payload["system"] = without_markers(system)

        messages = payload.get("messages")
        if isinstance(messages, list):
            copied: list = []
            for message in messages:
                if isinstance(message, dict):
                    message = {key: value for key, value in message.items() if key != "cache_control"}
                    if isinstance(message.get("content"), list):
                        message["content"] = without_markers(message["content"])
                copied.append(message)
            payload["messages"] = copied

        tools = payload.get("tools")
        if isinstance(tools, list):
            payload["tools"] = without_markers(tools)

    def _create(self, payload: dict) -> Any:
        if self._is_oauth:
            self._strip_cache_control(payload)
        return super()._create(payload)

    async def _acreate(self, payload: dict) -> Any:
        if self._is_oauth:
            self._strip_cache_control(payload)
        return await super()._acreate(payload)

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> Any:
        """Override with OAuth patching and retry logic."""
        if self._is_oauth:
            self._patch_client_oauth(self._client)

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return super()._generate(messages, stop=stop, **kwargs)
            except anthropic.RateLimitError as e:
                last_error = e
                if attempt >= self.retry_max_attempts:
                    raise
                wait_ms = self._calc_backoff_ms(attempt, e)
                logger.warning(f"Rate limited, retrying attempt {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                time.sleep(wait_ms / 1000)
            except anthropic.InternalServerError as e:
                last_error = e
                if attempt >= self.retry_max_attempts:
                    raise
                wait_ms = self._calc_backoff_ms(attempt, e)
                logger.warning(f"Server error, retrying attempt {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                time.sleep(wait_ms / 1000)
        raise last_error

    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> Any:
        """Async override with OAuth patching and retry logic."""
        import asyncio

        if self._is_oauth:
            self._patch_client_oauth(self._async_client)

        last_error = None
        for attempt in range(1, self.retry_max_attempts + 1):
            try:
                return await super()._agenerate(messages, stop=stop, **kwargs)
            except anthropic.RateLimitError as e:
                last_error = e
                if attempt >= self.retry_max_attempts:
                    raise
                wait_ms = self._calc_backoff_ms(attempt, e)
                logger.warning(f"Rate limited, retrying attempt {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                await asyncio.sleep(wait_ms / 1000)
            except anthropic.InternalServerError as e:
                last_error = e
                if attempt >= self.retry_max_attempts:
                    raise
                wait_ms = self._calc_backoff_ms(attempt, e)
                logger.warning(f"Server error, retrying attempt {attempt}/{self.retry_max_attempts} after {wait_ms}ms")
                await asyncio.sleep(wait_ms / 1000)
        raise last_error

    @staticmethod
    def _calc_backoff_ms(attempt: int, error: Exception) -> int:
        """Prefer the server's retry hint, falling back to the local buffered schedule."""
        hint_ms = retry_after_hint_ms(error, now=time.time())
        if hint_ms is not None:
            return hint_ms

        backoff_ms = 2000 * (1 << (attempt - 1))
        jitter_ms = int(backoff_ms * 0.2)
        return backoff_ms + jitter_ms

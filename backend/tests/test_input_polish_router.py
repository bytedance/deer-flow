import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from app.gateway.routers import input_polish
from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.utils import oneshot_llm


def _config(
    *,
    enabled: bool = True,
    max_chars: int = 4000,
    model_name: str | None = None,
):
    return SimpleNamespace(
        input_polish=SimpleNamespace(
            enabled=enabled,
            max_chars=max_chars,
            model_name=model_name,
        ),
    )


def test_clean_rewritten_text_removes_think_and_fence():
    text = "<think>reasoning</think>\n```text\nrewrite this\n```"
    assert input_polish._clean_rewritten_text(text) == "rewrite this"


def test_clean_rewritten_text_keeps_literal_think_tag():
    # A polished draft may legitimately mention the <think> tag. The cleaner
    # must not truncate at the dangling open tag (which would drop the rest of
    # the rewrite and can surface as a spurious 503).
    text = "Explain what the <think> tag does in reasoning models."
    assert input_polish._clean_rewritten_text(text) == "Explain what the <think> tag does in reasoning models."


def test_polish_input_uses_config_model_and_preserves_response(monkeypatch):
    request = input_polish.InputPolishRequest(
        text="/web-dev 做一个页面",
        locale="zh-CN",
        thread_id="thread-1",
    )
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(return_value=MagicMock(content="/web-dev 请设计并实现一个视觉精致的页面。"))

    create_chat_model = MagicMock(return_value=fake_model)
    monkeypatch.setattr(oneshot_llm, "create_chat_model", create_chat_model)
    config = _config(model_name="polish-model")

    result = asyncio.run(
        input_polish.polish_input.__wrapped__(
            request,
            request=None,
            config=config,
        ),
    )

    assert result.rewritten_text == "/web-dev 请设计并实现一个视觉精致的页面。"
    assert result.changed is True
    create_chat_model.assert_called_once_with(
        name="polish-model",
        thinking_enabled=False,
        app_config=config,
    )
    fake_model.ainvoke.assert_awaited_once()
    assert fake_model.ainvoke.await_args.kwargs["config"]["run_name"] == "input_polish"


def test_polish_input_uses_default_model_when_config_model_is_missing(monkeypatch):
    request = input_polish.InputPolishRequest(text="make this clearer")
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(return_value=MagicMock(content="Make this clearer."))

    create_chat_model = MagicMock(return_value=fake_model)
    monkeypatch.setattr(oneshot_llm, "create_chat_model", create_chat_model)

    result = asyncio.run(
        input_polish.polish_input.__wrapped__(
            request,
            request=None,
            config=_config(model_name=None),
        ),
    )

    assert result.rewritten_text == "Make this clearer."
    create_chat_model.assert_called_once()
    assert create_chat_model.call_args.kwargs["name"] is None


def test_polish_input_preserves_unicode_separators_in_fenced_json():
    draft = json.dumps({"text": "first\u0085second\u2028third\u2029last"}, ensure_ascii=False)
    content = f"```json\n{draft}\n```"
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-polish",
                "object": "chat.completion",
                "created": 0,
                "model": "offline-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            },
        )

    async def polish():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            config = AppConfig(
                models=[
                    ModelConfig(
                        name="offline-model",
                        use="langchain_openai:ChatOpenAI",
                        model="offline-model",
                        base_url="https://model.invalid/v1",
                        api_key="test-key",
                        http_async_client=client,
                        use_responses_api=False,
                    )
                ],
                sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            )
            return await input_polish.polish_input.__wrapped__(input_polish.InputPolishRequest(text=draft), request=None, config=config)

    result = asyncio.run(polish())

    assert len(requests) == 1
    assert requests[0]["model"] == "offline-model"
    assert draft in requests[0]["messages"][-1]["content"]
    assert result.rewritten_text == draft
    assert json.loads(result.rewritten_text) == json.loads(draft)
    assert result.changed is False


def test_polish_input_returns_404_when_disabled(monkeypatch):
    request = input_polish.InputPolishRequest(text="hello")
    fake_model = MagicMock()
    monkeypatch.setattr(oneshot_llm, "create_chat_model", fake_model)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                request,
                request=None,
                config=_config(enabled=False),
            ),
        )

    assert exc_info.value.status_code == 404
    fake_model.assert_not_called()


def test_polish_input_rejects_empty_or_too_long_input(monkeypatch):
    fake_model = MagicMock()
    monkeypatch.setattr(oneshot_llm, "create_chat_model", fake_model)

    with pytest.raises(HTTPException) as empty_exc:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                input_polish.InputPolishRequest(text="  "),
                request=None,
                config=_config(),
            ),
        )
    assert empty_exc.value.status_code == 400

    with pytest.raises(HTTPException) as long_exc:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                input_polish.InputPolishRequest(text="hello"),
                request=None,
                config=_config(max_chars=4),
            ),
        )
    assert long_exc.value.status_code == 400
    fake_model.assert_not_called()


def test_polish_input_returns_503_on_model_error(monkeypatch):
    request = input_polish.InputPolishRequest(text="hello")
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(oneshot_llm, "create_chat_model", MagicMock(return_value=fake_model))

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                request,
                request=None,
                config=_config(),
            ),
        )

    assert exc_info.value.status_code == 503


def test_polish_input_rejects_whitespace_only_draft(monkeypatch):
    # A padded draft that is empty after normalization is rejected as empty,
    # matching the normalized view used for the model input.
    fake_model = MagicMock()
    monkeypatch.setattr(oneshot_llm, "create_chat_model", fake_model)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                input_polish.InputPolishRequest(text="   \n\t  "),
                request=None,
                config=_config(),
            ),
        )

    assert exc_info.value.status_code == 400
    fake_model.assert_not_called()


def test_polish_input_validates_and_sends_normalized_text(monkeypatch):
    # The length boundary and the model input must agree on one normalized view:
    # a draft whose raw length exceeds max_chars only due to padding is accepted
    # (strip fits), and the model receives the stripped text, not the padding.
    raw_draft = "   summarize report   "  # 22 chars raw, 16 chars stripped
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(return_value=MagicMock(content="Please summarize the report clearly."))
    monkeypatch.setattr(oneshot_llm, "create_chat_model", MagicMock(return_value=fake_model))

    result = asyncio.run(
        input_polish.polish_input.__wrapped__(
            input_polish.InputPolishRequest(text=raw_draft),
            request=None,
            config=_config(max_chars=len(raw_draft.strip())),
        ),
    )

    assert result.rewritten_text == "Please summarize the report clearly."
    messages = fake_model.ainvoke.await_args.args[0]
    human_content = messages[-1].content
    assert "summarize report" in human_content
    assert "   summarize report   " not in human_content


@pytest.mark.parametrize("block_type", [[], {}])
def test_polish_input_ignores_invalid_block_types(monkeypatch, block_type: object) -> None:
    response = AIMessage(
        content=[
            {"type": block_type, "text": "ignored"},
            {"type": "text", "text": "Please summarize the report."},
        ],
    )
    model = FakeMessagesListChatModel(responses=[response])
    monkeypatch.setattr(oneshot_llm, "create_chat_model", lambda **kwargs: model)

    result = asyncio.run(
        input_polish.polish_input.__wrapped__(
            input_polish.InputPolishRequest(text="summarize report"),
            request=None,
            config=_config(),
        ),
    )

    assert result.rewritten_text == "Please summarize the report."
    assert result.changed is True


@pytest.mark.parametrize(
    "response_metadata",
    [
        {"finish_reason": "length"},
        {"stop_reason": "max_tokens"},
        {"finish_reason": "MAX_TOKENS"},
        {"done_reason": "length"},
    ],
)
def test_polish_input_returns_503_when_response_is_length_capped(
    monkeypatch,
    response_metadata: dict[str, str],
) -> None:
    response = AIMessage(content="Partial cut-off rewrite", response_metadata=response_metadata)
    model = FakeMessagesListChatModel(responses=[response])
    monkeypatch.setattr(oneshot_llm, "create_chat_model", lambda **kwargs: model)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            input_polish.polish_input.__wrapped__(
                input_polish.InputPolishRequest(text="Please rewrite this draft completely."),
                request=None,
                config=_config(),
            ),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Failed to polish input"


def test_polish_input_rejects_length_capped_http_response() -> None:
    def respond(_request):
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-polish-truncated",
                "object": "chat.completion",
                "created": 0,
                "model": "offline-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Cut-off rewrite"},
                        "finish_reason": "length",
                    }
                ],
            },
        )

    async def polish():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            config = AppConfig(
                models=[
                    ModelConfig(
                        name="offline-model",
                        use="langchain_openai:ChatOpenAI",
                        model="offline-model",
                        base_url="https://model.invalid/v1",
                        api_key="test-key",
                        http_async_client=client,
                        use_responses_api=False,
                    )
                ],
                sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            )
            return await input_polish.polish_input.__wrapped__(
                input_polish.InputPolishRequest(text="Please polish this long draft."),
                request=None,
                config=config,
            )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(polish())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Failed to polish input"

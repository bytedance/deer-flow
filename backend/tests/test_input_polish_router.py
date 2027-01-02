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


@pytest.fixture(autouse=True)
def _bypass_route_model_auth_for_unit_tests(request, monkeypatch):
    # Direct __wrapped__ unit tests pass request=None to focus on text cleaning
    # and validation; TestInputPolishModelAuthorization exercises real HTTP auth.
    if request.cls is TestInputPolishModelAuthorization:
        return
    monkeypatch.setattr(input_polish, "get_current_user_from_request", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(input_polish, "authorize_model_use", lambda *_args, **_kwargs: None)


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


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_clean_rewritten_text_removes_think_and_fence(fence: str):
    text = f"<think>reasoning</think>\n{fence}text\nrewrite this\n{fence}"
    assert input_polish._clean_rewritten_text(text) == "rewrite this"


def test_clean_rewritten_text_preserves_inner_and_multiple_code_blocks():
    nested = "~~~markdown\nRewrite this:\n```python\nprint(1)\n```\n~~~"
    assert input_polish._clean_rewritten_text(nested) == "Rewrite this:\n```python\nprint(1)\n```"

    multi_block = "```python\nx = 1\n```\n\nand\n\n```python\nx = 2\n```"
    assert input_polish._clean_rewritten_text(multi_block) == multi_block


@pytest.mark.parametrize(
    "content, expected",
    [
        ("~~~markdown\n    x=1\n    y=2\n~~~", "    x=1\n    y=2"),
        ("    ~~~text\nexample\n~~~", "~~~text\nexample\n~~~"),
        ("~~~text\nexample\n~~~\u2028", "~~~text\nexample\n~~~"),
    ],
)
def test_polish_input_preserves_fence_whitespace(monkeypatch, content, expected):
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(return_value=MagicMock(content=content))
    monkeypatch.setattr(oneshot_llm, "create_chat_model", MagicMock(return_value=fake_model))
    result = asyncio.run(input_polish.polish_input.__wrapped__(input_polish.InputPolishRequest(text="rewrite"), request=None, config=_config()))
    assert result.rewritten_text == expected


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


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_polish_input_preserves_unicode_separators_in_fenced_json(fence: str):
    draft = json.dumps({"text": "first\u0085second\u2028third\u2029last"}, ensure_ascii=False)
    content = f"{fence}json\n{draft}\n{fence}"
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


def test_is_length_capped_ignores_raising_detector(monkeypatch):
    raising_calls: list[str | None] = []
    length_calls: list[str | None] = []

    class RaisingDetector:
        name = "raising"

        def detect(self, message):
            raising_calls.append(message.response_metadata.get("finish_reason"))
            raise RuntimeError("unexpected response_metadata shape")

    class LengthDetector:
        name = "length"

        def detect(self, message):
            finish_reason = message.response_metadata.get("finish_reason")
            length_calls.append(finish_reason)
            return object() if finish_reason == "length" else None

    monkeypatch.setattr(input_polish, "_LENGTH_DETECTORS", (RaisingDetector(), LengthDetector()))

    assert input_polish._is_length_capped(AIMessage(content="done", response_metadata={"finish_reason": "stop"})) is False
    assert input_polish._is_length_capped(AIMessage(content="truncated", response_metadata={"finish_reason": "length"})) is True
    assert raising_calls == ["stop", "length"]
    assert length_calls == ["stop", "length"]


class TestInputPolishModelAuthorization:
    """POST /api/input-polish must enforce the shared model:use authorization policy."""

    @pytest.fixture
    def route_env(self, monkeypatch):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient

        from app.gateway import authz
        from app.gateway.deps import get_config
        from app.gateway.routers import models
        from deerflow.authz.rbac import RbacAuthorizationProvider
        from deerflow.config.authorization_config import AuthorizationConfig

        user = SimpleNamespace(id="user-123", system_role="user", oauth_provider=None, oauth_id=None)
        config = AppConfig(
            models=[ModelConfig(name=name, model=name, use="langchain_openai:ChatOpenAI") for name in ["restricted", "allowed"]],
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            authorization=AuthorizationConfig(enabled=True, fail_closed=True),
        )
        provider = RbacAuthorizationProvider(roles={"user": {"models": {"allow": ["allowed"]}}})
        monkeypatch.setattr(authz, "_get_route_authorization_config", lambda: config.authorization)
        monkeypatch.setattr(authz, "_get_cached_route_provider", lambda _config: provider)
        monkeypatch.setattr(models, "get_optional_user_from_request", AsyncMock(return_value=user))

        invoked: list[str] = []
        fake_model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content="Please summarize the report clearly.")))

        def create_model(**kwargs):
            invoked.append(kwargs["name"] if kwargs["name"] is not None else config.models[0].name)
            return fake_model

        monkeypatch.setattr(oneshot_llm, "create_chat_model", create_model)

        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request: Request, call_next):
            request.state.user = user
            request.state.auth_source = "session"
            request.state.auth = authz.AuthContext(user, ["runs:create"])
            return await call_next(request)

        app.dependency_overrides[get_config] = lambda: config
        app.include_router(models.router)
        app.include_router(input_polish.router)
        with TestClient(app) as client:
            yield SimpleNamespace(client=client, config=config, provider=provider, invoked=invoked, model=fake_model)

    @pytest.mark.parametrize("configured_model", [None, "restricted"])
    def test_denied_default_and_configured_models_return_403_without_invoking_llm(self, route_env, configured_model):
        route_env.config.input_polish.model_name = configured_model
        assert route_env.client.get("/api/models/restricted").status_code == 403

        response = route_env.client.post("/api/input-polish", json={"text": "make this clearer"})

        assert response.status_code == 403
        assert route_env.invoked == []
        route_env.model.ainvoke.assert_not_awaited()

    @pytest.mark.parametrize("configured_model", [None, "allowed"])
    def test_allowed_default_and_configured_models_polish_successfully(self, route_env, configured_model):
        if configured_model is None:
            route_env.config.models.reverse()
        route_env.config.input_polish.model_name = configured_model

        response = route_env.client.post("/api/input-polish", json={"text": "make this clearer"})

        assert response.status_code == 200
        assert response.json()["rewritten_text"] == "Please summarize the report clearly."
        assert route_env.invoked == ["allowed"]
        route_env.model.ainvoke.assert_awaited_once()

    def test_disabled_authorization_preserves_existing_behavior(self, route_env):
        route_env.config.authorization.enabled = False

        response = route_env.client.post("/api/input-polish", json={"text": "make this clearer"})

        assert response.status_code == 200
        assert route_env.invoked == ["restricted"]

    @pytest.mark.parametrize("fail_closed", [False, True])
    def test_provider_failure_honors_fail_closed_policy(self, route_env, monkeypatch, fail_closed):
        route_env.config.authorization.fail_closed = fail_closed
        route_env.config.input_polish.model_name = "allowed"

        def broken(*_args, **_kwargs):
            raise RuntimeError("provider unavailable")

        monkeypatch.setattr(route_env.provider, "authorize", broken)

        response = route_env.client.post("/api/input-polish", json={"text": "make this clearer"})

        assert response.status_code == (403 if fail_closed else 200)
        assert route_env.invoked == ([] if fail_closed else ["allowed"])

    def test_explicit_deny_is_not_bypassed_when_fail_open(self, route_env):
        route_env.config.authorization.fail_closed = False

        response = route_env.client.post("/api/input-polish", json={"text": "make this clearer"})

        assert response.status_code == 403
        assert route_env.invoked == []

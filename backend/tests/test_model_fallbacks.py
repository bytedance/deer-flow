"""Assembly-time model fallback resolution and configuration validation."""

from __future__ import annotations

from typing import Any

import pytest

from deerflow.authz.provider import AuthzDecision
from deerflow.config.app_config import AppConfig
from deerflow.config.authorization_config import AuthorizationConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models import fallbacks as fallbacks_module
from deerflow.models.fallbacks import ModelFallback, resolve_model_fallbacks


def _model(name: str, *, fallbacks: list[str] | None = None) -> ModelConfig:
    return ModelConfig(
        name=name,
        use="langchain_openai:ChatOpenAI",
        model=name,
        fallbacks=fallbacks or [],
    )


def _app_config(*models: ModelConfig, authorization: AuthorizationConfig | None = None) -> AppConfig:
    return AppConfig(
        models=list(models),
        sandbox=SandboxConfig(use="test"),
        authorization=authorization or AuthorizationConfig(),
    )


@pytest.fixture()
def built_models(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture ``create_chat_model`` calls instead of constructing providers."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_create(name: str, **kwargs: Any) -> Any:
        calls.append((name, kwargs))
        return object()

    monkeypatch.setattr(fallbacks_module, "create_chat_model", fake_create)
    return calls


class _Provider:
    def __init__(self, *, allow: set[str] | None = None, raises: bool = False) -> None:
        self.allow = allow
        self.raises = raises
        self.checked: list[str] = []

    def authorize(self, request: Any) -> AuthzDecision:
        self.checked.append(request.target)
        if self.raises:
            raise RuntimeError("policy service unavailable")
        return AuthzDecision(allow=request.target in (self.allow or set()))


def test_resolves_declared_order_and_skips_unknown_names(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    config = _app_config(
        _model("primary", fallbacks=["backup-b", "missing", "backup-a"]),
        _model("backup-a"),
        _model("backup-b"),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config, thinking_enabled=True, reasoning_effort="high")

    assert [fallback.name for fallback in resolved] == ["backup-b", "backup-a"]
    assert [name for name, _ in built_models] == ["backup-b", "backup-a"]
    for _, kwargs in built_models:
        assert kwargs["thinking_enabled"] is True
        assert kwargs["reasoning_effort"] == "high"
        assert kwargs["attach_tracing"] is False
        assert kwargs["app_config"] is config


def test_fallback_carries_the_profiles_vision_capability(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    config = _app_config(
        _model("primary", fallbacks=["backup-vision", "backup-text"]),
        ModelConfig(name="backup-vision", use="langchain_openai:ChatOpenAI", model="backup-vision", supports_vision=True),
        _model("backup-text"),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config)

    assert [fallback.supports_vision for fallback in resolved] == [True, False]


def test_no_declared_fallbacks_returns_empty_and_builds_nothing(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    config = _app_config(_model("primary"))

    assert resolve_model_fallbacks("primary", app_config=config) == ()
    assert built_models == []


def test_authorization_filters_fallbacks_per_entry(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    provider = _Provider(allow={"backup-b"})
    config = _app_config(
        _model("primary", fallbacks=["backup-a", "backup-b"]),
        _model("backup-a"),
        _model("backup-b"),
        authorization=AuthorizationConfig(enabled=True),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config, authorization_provider=provider)

    assert [fallback.name for fallback in resolved] == ["backup-b"]
    assert provider.checked == ["backup-a", "backup-b"]


def test_authorization_provider_error_fails_closed_for_that_entry(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    config = _app_config(
        _model("primary", fallbacks=["backup-a"]),
        _model("backup-a"),
        authorization=AuthorizationConfig(enabled=True),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config, authorization_provider=_Provider(raises=True))

    assert resolved == ()
    assert built_models == []


def test_authorization_enabled_without_resolvable_provider_uses_no_fallback(
    built_models: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _app_config(
        _model("primary", fallbacks=["backup-a"]),
        _model("backup-a"),
        authorization=AuthorizationConfig(enabled=True),
    )
    monkeypatch.setattr(fallbacks_module, "resolve_authorization_provider", lambda _config: None)

    assert resolve_model_fallbacks("primary", app_config=config) == ()
    assert built_models == []


def test_unconstructable_fallback_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []

    def fake_create(name: str, **kwargs: Any) -> Any:
        built.append(name)
        if name == "backup-a":
            raise ValueError("provider cannot honor this reasoning request")
        return object()

    monkeypatch.setattr(fallbacks_module, "create_chat_model", fake_create)
    config = _app_config(
        _model("primary", fallbacks=["backup-a", "backup-b"]),
        _model("backup-a"),
        _model("backup-b"),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config)

    assert [fallback.name for fallback in resolved] == ["backup-b"]
    assert built == ["backup-a", "backup-b"]


def test_entries_carry_their_budget_and_a_redacted_policy(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    config = _app_config(
        _model("primary", fallbacks=["backup-a"]),
        ModelConfig(
            name="backup-a",
            use="langchain_openai:ChatOpenAI",
            model="gpt-mini",
            context_window=32000,
            max_tokens=2048,
            api_key="sk-secret-value",
            temperature=0.2,
        ),
    )

    resolved = resolve_model_fallbacks("primary", app_config=config)

    (fallback,) = resolved
    assert fallback.context_window == 32000
    assert fallback.output_cap == 2048
    assert fallback.policy["provider"] == "langchain_openai:ChatOpenAI"
    assert fallback.policy["model"] == "gpt-mini"
    assert isinstance(fallback.policy["settings_hash"], str)
    assert "sk-secret-value" not in repr(fallback.policy)


def test_output_cap_is_the_one_that_the_built_backup_asks_for() -> None:
    backup = ModelConfig(name="backup-a", use="langchain_openai:ChatOpenAI", model="gpt-mini", max_tokens="2048", api_key="offline-placeholder")

    (fallback,) = resolve_model_fallbacks("primary", app_config=_app_config(_model("primary", fallbacks=["backup-a"]), backup))

    assert fallback.output_cap == 2048


def test_policy_hash_follows_a_backup_setting_change(built_models: list[tuple[str, dict[str, Any]]]) -> None:
    def settings_hash(temperature: float) -> str:
        config = _app_config(
            _model("primary", fallbacks=["backup-a"]),
            ModelConfig(name="backup-a", use="langchain_openai:ChatOpenAI", model="gpt-mini", temperature=temperature),
        )
        return resolve_model_fallbacks("primary", app_config=config)[0].policy["settings_hash"]

    assert settings_hash(0.1) != settings_hash(0.2)


def test_middleware_builder_carries_the_resolved_chain() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_lead_runtime_middlewares

    fallback = ModelFallback(name="backup-a", model=object())
    middlewares = build_lead_runtime_middlewares(
        app_config=_app_config(_model("primary", fallbacks=["backup-a"]), _model("backup-a")),
        model_fallbacks=(fallback,),
        primary_model_name="primary",
    )

    errors = next(middleware for middleware in middlewares if isinstance(middleware, LLMErrorHandlingMiddleware))
    assert errors.fallback_models == (fallback,)
    assert errors.primary_model_name == "primary"


@pytest.mark.parametrize(
    "fallbacks",
    [
        ["primary"],
        ["backup", "backup"],
        [""],
        ["  "],
    ],
)
def test_model_config_rejects_local_fallback_mistakes(fallbacks: list[str]) -> None:
    with pytest.raises(ValueError):
        ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", fallbacks=fallbacks)


def test_subagent_builder_names_the_primary_and_carries_the_chain() -> None:
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares

    fallback = ModelFallback(name="backup-a", model=object())
    middlewares = build_subagent_runtime_middlewares(
        app_config=_app_config(_model("primary", fallbacks=["backup-a"]), _model("backup-a")),
        model_name="primary",
        model_fallbacks=(fallback,),
    )

    errors = next(middleware for middleware in middlewares if isinstance(middleware, LLMErrorHandlingMiddleware))
    assert errors.fallback_models == (fallback,)
    assert errors.primary_model_name == "primary"

"""Unit tests for the Setup Wizard (scripts/wizard/).

Run from repo root:
    cd backend && uv run pytest tests/test_setup_wizard.py -v
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from wizard import ui as wizard_ui
from wizard.providers import LLM_PROVIDERS, SEARCH_PROVIDERS, WEB_FETCH_PROVIDERS, LLMProvider, with_thinking_support
from wizard.steps import channels as channels_step
from wizard.steps import llm as llm_step
from wizard.steps import search as search_step
from wizard.writer import (
    build_minimal_config,
    read_env_file,
    write_config_yaml,
    write_env_file,
)


class TestProviders:
    def test_llm_providers_not_empty(self):
        assert len(LLM_PROVIDERS) >= 8

    def test_llm_providers_cover_config_example_families(self):
        providers = {provider.name: provider for provider in LLM_PROVIDERS}

        expected = {
            "byteplus_agentplan",
            "volcengine",
            "zai",
            "openai",
            "openai_responses",
            "ollama_qwen",
            "ollama_gemma",
            "anthropic",
            "google",
            "gemini_openai_gateway",
            "mimo",
            "deepseek",
            "kimi",
            "novita",
            "minimax",
            "minimax_cn",
            "openrouter",
            "nvidia",
            "vllm",
            "mindie",
            "codex",
            "claude_code",
        }
        assert expected.issubset(providers)

        assert providers["openai_responses"].extra_config["use_responses_api"] is True
        assert providers["gemini_openai_gateway"].use == "deerflow.models.patched_openai:PatchedChatOpenAI"
        assert providers["mimo"].use == "deerflow.models.patched_mimo:PatchedChatMiMo"
        assert providers["deepseek"].use == "deerflow.models.patched_deepseek:PatchedChatDeepSeek"
        assert providers["minimax"].use == "deerflow.models.patched_minimax:PatchedChatMiniMax"
        assert providers["minimax_cn"].use == "deerflow.models.patched_minimax:PatchedChatMiniMax"
        assert providers["volcengine"].extra_config["api_base"] == "https://ark.cn-beijing.volces.com/api/v3"
        assert providers["byteplus_agentplan"].extra_config["api_base"] == "https://ark.ap-southeast.bytepluses.com/api/plan/v3"
        assert providers["byteplus_agentplan"].sandbox_env_vars == ("BYTEPLUS_AGENTPLAN_API_KEY",)

    def test_byteplus_agentplan_vision_and_sandbox_env_wiring(self):
        provider = next(p for p in LLM_PROVIDERS if p.name == "byteplus_agentplan")
        assert provider.default_model == "dola-seed-2.1-turbo"
        assert provider.extra_config_for("dola-seed-2.1-turbo")["supports_vision"] is True
        assert provider.extra_config_for("deepseek-v4.1-flash")["supports_vision"] is True
        assert provider.extra_config_for("deepseek-v4-pro")["supports_vision"] is False
        assert provider.extra_config_for("deepseek-v4.1-flash-economy")["supports_vision"] is False

        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=f"{provider.display_name} / {provider.default_model}",
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config_for(provider.default_model),
            sandbox_env_vars=provider.sandbox_env_vars,
        )
        data = yaml.safe_load(content)
        model = data["models"][0]
        assert model["api_base"] == "https://ark.ap-southeast.bytepluses.com/api/plan/v3"
        assert model["api_key"] == "$BYTEPLUS_AGENTPLAN_API_KEY"
        assert data["sandbox"]["environment"]["BYTEPLUS_AGENTPLAN_API_KEY"] == "$BYTEPLUS_AGENTPLAN_API_KEY"

    def test_nvidia_nim_defaults_and_self_hosted_base_url(self):
        provider = next(p for p in LLM_PROVIDERS if p.name == "nvidia")

        assert provider.use == "langchain_openai:ChatOpenAI"
        assert provider.env_var == "NVIDIA_API_KEY"
        assert provider.default_model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
        assert provider.extra_config["base_url"] == "https://integrate.api.nvidia.com/v1"
        assert provider.extra_config_for(provider.default_model)["supports_vision"] is True
        assert provider.extra_config_for("meta/llama-3.1-8b-instruct")["supports_vision"] is False
        assert provider.base_url_prompt == "NVIDIA NIM base URL"
        assert provider.model_prompt == "Exact model ID served by your NIM endpoint"

    def test_zai_glm_flash_declares_the_reasoning_contract(self):
        """GLM-5.3-Flash cannot disable thinking and only accepts low/high/max (issue #5073).

        The profile opts into the declarative contract instead of the former
        base-``extra_body`` workaround, which restores its effort control.
        """
        provider = next(p for p in LLM_PROVIDERS if p.name == "zai")
        config = provider.extra_config_for("glm-5.3-flash")

        assert provider.use == "deerflow.models.patched_deepseek:PatchedChatDeepSeek"
        assert provider.env_var == "ZAI_API_KEY"
        assert config["api_base"] == "https://api.z.ai/api/paas/v4"
        assert config["reasoning"] == {
            "thinking": "required",
            "dialect": "openai_extra_body",
            "history": "clear",
            "effort": {
                "values": ["low", "high", "max"],
                # Background callers (summarization, title, subagents) never
                # choose an effort, so the default must not be the provider's
                # deepest and most expensive level; `max` stays selectable.
                "default": "high",
                "aliases": {"minimal": "low", "medium": "high"},
            },
        }
        assert "supports_thinking" not in config
        assert "supports_reasoning_effort" not in config
        assert "when_thinking_enabled" not in config
        assert "when_thinking_disabled" not in config
        assert config["extra_body"] == {"tool_stream": True}

    def test_zai_glm_flash_contract_is_preserved_in_generated_config(self):
        provider = next(p for p in LLM_PROVIDERS if p.name == "zai")
        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config,
        )

        model = yaml.safe_load(content)["models"][0]
        assert model["model"] == "glm-5.3-flash"
        assert model["api_key"] == "$ZAI_API_KEY"
        assert model["reasoning"]["thinking"] == "required"
        assert model["reasoning"]["effort"]["values"] == ["low", "high", "max"]
        assert model["extra_body"] == {"tool_stream": True}

    def test_zai_glm_flash_generated_config_loads_as_a_required_thinking_model(self):
        from deerflow.config.model_config import ModelConfig
        from deerflow.models.reasoning import resolve_reasoning_contract, resolve_reasoning_request

        provider = next(p for p in LLM_PROVIDERS if p.name == "zai")
        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config,
        )
        model = ModelConfig(**yaml.safe_load(content)["models"][0])
        contract = resolve_reasoning_contract(model)

        assert model.supports_thinking is True
        assert model.supports_reasoning_effort is True
        resolved = resolve_reasoning_request(contract, thinking_enabled=False, reasoning_effort="minimal")
        assert resolved.thinking_enabled is True
        assert resolved.reasoning_effort == "low"
        background = resolve_reasoning_request(contract, thinking_enabled=False, reasoning_effort=None)
        assert background.reasoning_effort == "high"

    def test_minimax_vision_is_per_model(self):
        """M3 supports vision; M2.7 variants are text-only.

        The provider-level extra_config carries the default (M3) capability, but
        extra_config_for() must drop vision when an M2.7 model is selected.
        """
        providers = {provider.name: provider for provider in LLM_PROVIDERS}

        for name in ("minimax", "minimax_cn"):
            provider = providers[name]
            assert provider.extra_config["supports_vision"] is True
            assert provider.extra_config_for("MiniMax-M3")["supports_vision"] is True
            assert "MiniMax-M3.1-Flash" in provider.models
            assert provider.extra_config_for("MiniMax-M3.1-Flash")["supports_vision"] is True
            assert "when_thinking_disabled" not in provider.extra_config_for("MiniMax-M3.1-Flash")
            assert provider.extra_config_for("MiniMax-M2.7")["supports_vision"] is False
            assert provider.extra_config_for("MiniMax-M2.7-highspeed")["supports_vision"] is False
            # Override must not mutate the shared provider-level config.
            assert provider.extra_config["supports_vision"] is True

    @pytest.mark.parametrize(
        ("provider_name", "expected_host"),
        [
            ("minimax", "api.minimax.io"),
            ("minimax_cn", "api.minimaxi.com"),
        ],
    )
    def test_minimax_wizard_generated_config_uses_patched_minimax_wire_contract(
        self,
        provider_name: str,
        expected_host: str,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Wizard-generated MiniMax configs must route through PatchedChatMiniMax via AppConfig and create_chat_model."""
        import json

        import httpx
        import langsmith
        from langchain_core.messages import HumanMessage, ToolMessage

        from deerflow.config.app_config import AppConfig
        from deerflow.models.factory import create_chat_model
        from deerflow.models.patched_minimax import PatchedChatMiniMax

        monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
        monkeypatch.delenv("OPENAI_PROXY", raising=False)

        provider = next(p for p in LLM_PROVIDERS if p.name == provider_name)
        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config_for(provider.default_model),
        )
        config_path = tmp_path / "config.yaml"
        config_path.write_text(content, encoding="utf-8")
        model_cfg = yaml.safe_load(content)["models"][0]
        assert model_cfg["use"] == "deerflow.models.patched_minimax:PatchedChatMiniMax"

        captured: list[tuple[httpx.Request, dict]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append((request, json.loads(request.content.decode("utf-8"))))
            if len(captured) == 1:
                message = {
                    "role": "assistant",
                    "content": None,
                    "reasoning_details": [{"text": "step 1"}],
                    "tool_calls": [
                        {
                            "id": "call_weather_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "Tokyo"}',
                            },
                        }
                    ],
                }
                finish_reason = "tool_calls"
            else:
                message = {
                    "role": "assistant",
                    "content": "    example()\n",
                }
                finish_reason = "stop"
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl-minimax-test-{len(captured)}",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": model_cfg["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": finish_reason,
                        }
                    ],
                },
            )

        app_config = AppConfig.from_file(str(config_path))
        http_client = httpx.Client(transport=httpx.MockTransport(_handler))
        try:
            chat_model = create_chat_model(
                app_config=app_config,
                attach_tracing=False,
                http_client=http_client,
            )
            assert isinstance(chat_model, PatchedChatMiniMax)
            history = [
                HumanMessage(content="hello", name="user-input"),
                HumanMessage(content="summary", name="summary"),
            ]
            with langsmith.tracing_context(enabled=False):
                first_result = chat_model.invoke(history)
                second_result = chat_model.invoke(
                    [
                        *history,
                        first_result,
                        ToolMessage(content="Sunny 22C", tool_call_id="call_weather_1"),
                    ]
                )
        finally:
            http_client.close()

        assert len(captured) == 2
        request, wire = captured[0]
        assert request.url.host == expected_host
        assert request.headers.get("authorization") == "Bearer test-minimax-key"
        assert all("name" not in msg for msg in wire["messages"] if msg.get("role") == "user")
        assert wire.get("max_tokens") == 4096
        assert "max_completion_tokens" not in wire
        assert wire.get("reasoning_split") is True
        assert first_result.additional_kwargs.get("reasoning_content") == "step 1"
        assert [tc["id"] for tc in first_result.tool_calls] == ["call_weather_1"]

        second_request, second_wire = captured[1]
        assert second_request.url.host == expected_host
        assistant_messages = [msg for msg in second_wire["messages"] if msg.get("role") == "assistant"]
        assert len(assistant_messages) == 1
        assert assistant_messages[0].get("reasoning_content") == "step 1"
        assert [tc["id"] for tc in assistant_messages[0].get("tool_calls", [])] == ["call_weather_1"]
        assert second_result.content == "    example()\n"

    def test_anthropic_preset_excludes_retired_sonnet_4_5(self):
        anthropic = next(provider for provider in LLM_PROVIDERS if provider.name == "anthropic")

        assert "claude-sonnet-4-5" not in anthropic.models
        assert anthropic.default_model == "claude-sonnet-5-5"
        assert anthropic.default_model in anthropic.models
        assert "claude-opus-4-5" in anthropic.models

    def test_anthropic_preset_does_not_stack_adapter_retries_on_the_sdk(self):
        anthropic = next(provider for provider in LLM_PROVIDERS if provider.name == "anthropic")

        assert anthropic.extra_config["max_retries"] == 2
        assert anthropic.extra_config["retry_max_attempts"] == 1

    def test_anthropic_sonnet_5_5_omits_rejected_thinking_templates(self):
        """Sonnet 5.5 rejects budget_tokens and thinking disabled; other Claude models keep them."""
        providers = {provider.name: provider for provider in LLM_PROVIDERS}
        anthropic = providers["anthropic"]

        config = anthropic.extra_config_for("claude-sonnet-5-5")
        assert "when_thinking_enabled" not in config
        assert "when_thinking_disabled" not in config

        assert anthropic.extra_config_for("claude-opus-4-5")["when_thinking_enabled"]["thinking"]["budget_tokens"] == 4096
        # Omission must not mutate the shared provider-level config.
        assert "when_thinking_enabled" in anthropic.extra_config

    def test_anthropic_preset_uses_claude_chat_model(self):
        """API-key Anthropic setup has to reach the class that writes cache marks."""
        anthropic = next(provider for provider in LLM_PROVIDERS if provider.name == "anthropic")

        assert anthropic.use == "deerflow.models.claude_provider:ClaudeChatModel"

    def test_config_example_anthropic_preset_uses_claude_chat_model(self):
        example = (Path(__file__).resolve().parents[2] / "config.example.yaml").read_text(encoding="utf-8")
        block = example.split("# Example: Anthropic Claude model", 1)[1].split("# Example: Google Gemini model", 1)[0]

        assert "use: deerflow.models.claude_provider:ClaudeChatModel" in block
        assert "langchain_anthropic" not in block

    def test_extra_config_for_returns_provider_config_without_override(self):
        """Providers without per-model overrides return their config unchanged."""
        providers = {provider.name: provider for provider in LLM_PROVIDERS}
        openai = providers["openai"]
        assert openai.extra_config_for("gpt-5") == openai.extra_config

    def test_llm_providers_have_required_fields(self):
        for p in LLM_PROVIDERS:
            assert p.name
            assert p.display_name
            assert p.use
            assert ":" in p.use, f"Provider '{p.name}' use path must contain ':'"
            assert p.models
            assert p.default_model in p.models

    def test_search_providers_have_required_fields(self):
        for sp in SEARCH_PROVIDERS:
            assert sp.name
            assert sp.display_name
            assert sp.use
            assert ":" in sp.use

    def test_search_and_fetch_include_firecrawl(self):
        assert any(provider.name == "firecrawl" for provider in SEARCH_PROVIDERS)
        assert any(provider.name == "firecrawl" for provider in WEB_FETCH_PROVIDERS)

    def test_web_fetch_providers_have_required_fields(self):
        for provider in WEB_FETCH_PROVIDERS:
            assert provider.name
            assert provider.display_name
            assert provider.use
            assert ":" in provider.use
            assert provider.tool_name == "web_fetch"

    def test_at_least_one_free_search_provider(self):
        """At least one search provider needs no API key."""
        free = [sp for sp in SEARCH_PROVIDERS if sp.env_var is None]
        assert free, "Expected at least one free (no-key) search provider"

    def test_at_least_one_free_web_fetch_provider(self):
        free = [provider for provider in WEB_FETCH_PROVIDERS if provider.env_var is None]
        assert free, "Expected at least one free (no-key) web fetch provider"


class TestBuildMinimalConfig:
    def test_produces_valid_yaml(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI / gpt-4o",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        data = yaml.safe_load(content)
        assert data is not None
        assert "models" in data
        assert len(data["models"]) == 1
        model = data["models"][0]
        assert model["name"] == "gpt-4o"
        assert model["use"] == "langchain_openai:ChatOpenAI"
        assert model["model"] == "gpt-4o"
        assert model["api_key"] == "$OPENAI_API_KEY"

    def test_search_tool_included(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            search_use="deerflow.community.tavily.tools:web_search_tool",
            search_extra_config={"max_results": 5},
        )
        data = yaml.safe_load(content)
        search_tool = next(t for t in data.get("tools", []) if t["name"] == "web_search")
        assert search_tool["max_results"] == 5

    def test_anysearch_wizard_options_bind_the_runtime_tools_without_a_key(self):
        from deerflow_extension_api import ExtensionData

        from deerflow.config.app_config import AppConfig
        from deerflow.extensions.registry import LoadedExtensions
        from deerflow.tools.tools import get_available_tools

        search = next(p for p in SEARCH_PROVIDERS if p.name == "anysearch")
        fetch = next(p for p in WEB_FETCH_PROVIDERS if p.name == "anysearch")
        assert search.env_var is fetch.env_var is None
        doc = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            search_use=search.use,
            search_extra_config=search.extra_config,
            web_fetch_use=fetch.use,
            web_fetch_extra_config=fetch.extra_config,
        )
        config_data = yaml.safe_load(doc)
        generated = [entry for entry in config_data["tools"] if entry["name"] in {"web_search", "web_fetch"}]
        assert {entry["name"] for entry in generated} == {"web_search", "web_fetch"}
        assert all("api_key" not in entry for entry in generated)
        config = AppConfig.model_validate({"tools": generated, "sandbox": config_data["sandbox"]})
        tools = get_available_tools(groups=["web"], include_mcp=False, app_config=config, extensions=LoadedExtensions(ExtensionData("test")))
        assert {"web_search", "web_fetch"} <= {tool.name for tool in tools}

    def test_anysearch_optional_tools_bind_via_native_config(self):
        from deerflow_extension_api import ExtensionData

        from deerflow.config.app_config import AppConfig
        from deerflow.extensions.registry import LoadedExtensions
        from deerflow.tools.tools import get_available_tools

        names = ("anysearch_capabilities", "anysearch_batch_search")
        config = AppConfig.model_validate(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "tools": [{"name": name, "group": "web", "use": f"deerflow.community.anysearch.advanced:{name}_tool"} for name in names],
            }
        )
        extensions = LoadedExtensions(ExtensionData("test"))
        tools = get_available_tools(groups=["web"], include_mcp=False, app_config=config, extensions=extensions)
        schemas = {tool.name: tool.get_input_schema().model_json_schema()["properties"] for tool in tools if tool.name in names}
        assert "domains" in schemas["anysearch_capabilities"]
        assert "queries" in schemas["anysearch_batch_search"]
        filtered = get_available_tools(groups=["not_web"], include_mcp=False, app_config=config, extensions=extensions)
        assert not set(names).intersection(tool.name for tool in filtered)

    def test_openrouter_defaults_are_preserved(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="google/gemini-2.5-flash-preview",
            display_name="OpenRouter",
            api_key_field="api_key",
            env_var="OPENROUTER_API_KEY",
            extra_model_config={
                "base_url": "https://openrouter.ai/api/v1",
                "request_timeout": 600.0,
                "max_retries": 2,
                "max_tokens": 8192,
                "temperature": 0.7,
            },
        )
        data = yaml.safe_load(content)
        model = data["models"][0]
        assert model["base_url"] == "https://openrouter.ai/api/v1"
        assert model["request_timeout"] == 600.0
        assert model["max_retries"] == 2
        assert model["max_tokens"] == 8192
        assert model["temperature"] == 0.7

    def test_web_fetch_tool_included(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            web_fetch_use="deerflow.community.jina_ai.tools:web_fetch_tool",
            web_fetch_extra_config={"timeout": 10},
        )
        data = yaml.safe_load(content)
        fetch_tool = next(t for t in data.get("tools", []) if t["name"] == "web_fetch")
        assert fetch_tool["timeout"] == 10

    def test_no_search_tool_when_not_configured(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        data = yaml.safe_load(content)
        tool_names = [t["name"] for t in data.get("tools", [])]
        assert "web_search" not in tool_names
        assert "web_fetch" not in tool_names

    def test_sandbox_included(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        data = yaml.safe_load(content)
        assert "sandbox" in data
        assert "use" in data["sandbox"]
        assert data["sandbox"]["use"] == "deerflow.sandbox.local:LocalSandboxProvider"
        assert "allow_host_bash" not in data["sandbox"]

    @pytest.mark.parametrize("include_bash_tool", [False, True])
    def test_local_config_omits_bash_tool(self, include_bash_tool):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            include_bash_tool=include_bash_tool,
        )
        data = yaml.safe_load(content)
        tool_names = [t["name"] for t in data.get("tools", [])]
        assert "bash" not in tool_names

    def test_can_enable_container_sandbox_and_bash(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            sandbox_use="deerflow.community.aio_sandbox:AioSandboxProvider",
            include_bash_tool=True,
        )
        data = yaml.safe_load(content)
        assert data["sandbox"]["use"] == "deerflow.community.aio_sandbox:AioSandboxProvider"
        assert "allow_host_bash" not in data["sandbox"]
        tool_names = [t["name"] for t in data.get("tools", [])]
        assert "bash" in tool_names

    def test_can_disable_write_tools(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            include_write_tools=False,
        )
        data = yaml.safe_load(content)
        tool_names = [t["name"] for t in data.get("tools", [])]
        assert "write_file" not in tool_names
        assert "str_replace" not in tool_names

    def test_config_version_present(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            config_version=5,
        )
        data = yaml.safe_load(content)
        assert data["config_version"] == 5

    def test_cli_provider_does_not_emit_fake_api_key(self):
        content = build_minimal_config(
            provider_use="deerflow.models.openai_codex_provider:CodexChatModel",
            model_name="gpt-5.4",
            display_name="Codex CLI",
            api_key_field="api_key",
            env_var=None,
        )
        data = yaml.safe_load(content)
        model = data["models"][0]
        assert "api_key" not in model

    def test_responses_api_provider_defaults_are_preserved(self):
        provider = next(p for p in LLM_PROVIDERS if p.name == "openai_responses")
        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config,
        )
        data = yaml.safe_load(content)
        model = data["models"][0]
        assert model["use_responses_api"] is True
        assert model["output_version"] == "responses/v1"
        assert model["supports_vision"] is True

    def test_patched_thinking_provider_defaults_are_preserved(self):
        provider = next(p for p in LLM_PROVIDERS if p.name == "mimo")
        content = build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config,
        )
        data = yaml.safe_load(content)
        model = data["models"][0]
        assert model["use"] == "deerflow.models.patched_mimo:PatchedChatMiMo"
        assert model["base_url"] == "https://api.xiaomimimo.com/v1"
        assert model["api_key"] == "$MIMO_API_KEY"
        assert model["supports_thinking"] is True
        assert model["when_thinking_enabled"]["extra_body"]["thinking"]["type"] == "enabled"
        assert model["when_thinking_disabled"]["extra_body"]["thinking"]["type"] == "disabled"

    def test_can_enable_selected_channel_connections(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            channel_connection_providers=["feishu", "slack"],
        )

        data = yaml.safe_load(content)
        channel_connections = data["channel_connections"]

        assert channel_connections["enabled"] is True
        assert channel_connections["feishu"]["enabled"] is True
        assert channel_connections["slack"]["enabled"] is True
        assert channel_connections["telegram"]["enabled"] is False
        assert channel_connections["discord"]["enabled"] is False
        assert channel_connections["dingtalk"]["enabled"] is False
        assert channel_connections["wechat"]["enabled"] is False
        assert channel_connections["wecom"]["enabled"] is False

    def test_channel_connections_disabled_when_no_channels_selected(self):
        content = build_minimal_config(
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
            channel_connection_providers=[],
        )

        data = yaml.safe_load(content)
        channel_connections = data["channel_connections"]

        assert channel_connections["enabled"] is False
        assert all(not config["enabled"] for provider, config in channel_connections.items() if provider != "enabled")


class TestThinkingSupport:
    def test_other_provider_requests_thinking_prompt(self):
        other = next(p for p in LLM_PROVIDERS if p.name == "other")
        assert other.ask_thinking_support is True

    def test_with_thinking_support_enabled_wires_toggles(self):
        other = next(p for p in LLM_PROVIDERS if p.name == "other")
        original = dict(other.extra_config)

        updated = with_thinking_support(other, True)

        assert updated.extra_config["supports_thinking"] is True
        assert updated.extra_config["when_thinking_enabled"]["extra_body"]["thinking"]["type"] == "enabled"
        assert updated.extra_config["when_thinking_disabled"]["extra_body"]["thinking"]["type"] == "disabled"
        # The shared provider singleton must not be mutated.
        assert other.extra_config == original

    def test_with_thinking_support_disabled_marks_unsupported(self):
        other = next(p for p in LLM_PROVIDERS if p.name == "other")

        updated = with_thinking_support(other, False)

        assert updated.extra_config["supports_thinking"] is False
        assert "when_thinking_enabled" not in updated.extra_config


class TestLLMStep:
    @pytest.mark.parametrize("override", [False, True])
    def test_nvidia_nim_self_hosted_config(self, monkeypatch, tmp_path, override):
        provider_index = next(i for i, p in enumerate(LLM_PROVIDERS) if p.name == "nvidia")
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: provider_index)
        prompts = []

        def ask_text(prompt, default="", **_kwargs):
            prompts.append((prompt, default))
            if override:
                return "http://localhost:8000/v1" if len(prompts) == 1 else "my-nim-model"
            return default

        monkeypatch.setattr(llm_step, "ask_text", ask_text)
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "key")
        result = llm_step.run_llm_step()

        assert prompts == [
            ("NVIDIA NIM base URL", "https://integrate.api.nvidia.com/v1"),
            (
                "Exact model ID served by your NIM endpoint",
                "nvidia/nemotron-3.5-super-vl-120b-a12b",
            ),
        ]
        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use=result.provider.use,
            model_name=result.model_name,
            display_name=result.provider.display_name,
            api_key_field=result.provider.api_key_field,
            env_var=result.provider.env_var,
            extra_model_config=result.provider.extra_config_for(result.model_name),
            base_url=result.base_url,
        )
        model = yaml.safe_load(config_path.read_text())["models"][0]
        assert model["base_url"] == ("http://localhost:8000/v1" if override else "https://integrate.api.nvidia.com/v1")
        assert model["model"] == ("my-nim-model" if override else "nvidia/nemotron-3.5-super-vl-120b-a12b")
        assert model["supports_vision"] is (not override)

    @pytest.mark.parametrize("override", [False, True])
    def test_rapid_mlx_keyless_config(self, monkeypatch, tmp_path, override):
        provider_index = next(i for i, p in enumerate(LLM_PROVIDERS) if p.name == "rapid_mlx")
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: provider_index)
        prompts = []

        def ask_text(prompt, default="", **_kwargs):
            prompts.append((prompt, default))
            if override:
                return "http://host.docker.internal:8000/v1" if len(prompts) == 1 else "my-exact-model-id"
            return default

        monkeypatch.setattr(llm_step, "ask_text", ask_text)
        monkeypatch.setattr(
            llm_step,
            "ask_secret",
            lambda *_args: pytest.fail("keyless provider requested a secret"),
        )
        monkeypatch.setattr(
            llm_step,
            "ask_yes_no",
            lambda *_args, **_kwargs: pytest.fail("unexpected capability prompt"),
        )
        result = llm_step.run_llm_step()
        assert prompts == [
            ("Rapid-MLX base URL", "http://127.0.0.1:8000/v1"),
            ("Exact model ID from GET /v1/models", "qwen3.5-4b-4bit"),
        ]
        assert result.api_key is None
        assert result.provider.env_var is None
        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use=result.provider.use,
            model_name=result.model_name,
            display_name=result.provider.display_name,
            api_key_field=result.provider.api_key_field,
            env_var=result.provider.env_var,
            extra_model_config=result.provider.extra_config_for(result.model_name),
            base_url=result.base_url,
        )
        model = yaml.safe_load(config_path.read_text())["models"][0]
        assert model["use"] == "langchain_openai:ChatOpenAI"
        assert model["api_key"] == "not-required"
        assert model["base_url"] == ("http://host.docker.internal:8000/v1" if override else "http://127.0.0.1:8000/v1")
        assert model["model"] == ("my-exact-model-id" if override else "qwen3.5-4b-4bit")
        assert not any(key in model for key in ("supports_thinking", "supports_vision", "reasoning"))
        assert LLM_PROVIDERS[provider_index].extra_config["base_url"] == "http://127.0.0.1:8000/v1"

    def test_model_selection_defaults_to_provider_default_model(self, monkeypatch):
        provider = LLMProvider(
            name="test",
            display_name="Test",
            description="provider",
            use="langchain_openai:ChatOpenAI",
            models=["first-model", "default-model"],
            default_model="default-model",
            env_var="TEST_API_KEY",
            package="langchain-openai",
        )
        prompts: list[tuple[str, int | None]] = []

        def fake_choice(prompt, options, default=None):
            prompts.append((prompt, default))
            return default if default is not None else 0

        monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
        monkeypatch.setattr(llm_step, "ask_choice", fake_choice)
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "key")
        monkeypatch.setattr(llm_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_success", lambda *_args, **_kwargs: None)

        result = llm_step.run_llm_step()

        assert result.model_name == "default-model"
        assert prompts == [("Enter choice", None), ("Select model", 1)]

    def test_base_url_prompt_is_used_for_custom_gateway(self, monkeypatch):
        provider = LLMProvider(
            name="gateway",
            display_name="Gateway",
            description="provider",
            use="langchain_openai:ChatOpenAI",
            models=["gateway/model"],
            default_model="gateway/model",
            env_var="GATEWAY_API_KEY",
            package="langchain-openai",
            base_url_prompt="Gateway URL",
        )

        monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(llm_step, "ask_text", lambda *_args, **_kwargs: "https://gateway.example/v1")
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "key")
        monkeypatch.setattr(llm_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_success", lambda *_args, **_kwargs: None)

        result = llm_step.run_llm_step()

        assert result.base_url == "https://gateway.example/v1"

    def test_other_gateway_prompts_and_enables_thinking(self, monkeypatch):
        provider = LLMProvider(
            name="other",
            display_name="Other OpenAI-compatible",
            description="Custom gateway",
            use="langchain_openai:ChatOpenAI",
            models=["gpt-4o"],
            default_model="gpt-4o",
            env_var="OPENAI_API_KEY",
            package="langchain-openai",
            base_url_prompt="Base URL",
            model_prompt="Model name",
            ask_thinking_support=True,
        )

        monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(llm_step, "ask_text", lambda *_args, **_kwargs: "custom-thinking-model")
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "key")
        monkeypatch.setattr(llm_step, "ask_yes_no", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(llm_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_success", lambda *_args, **_kwargs: None)

        result = llm_step.run_llm_step()

        assert result.model_name == "custom-thinking-model"
        assert result.provider.extra_config["supports_thinking"] is True
        assert result.provider.extra_config["when_thinking_enabled"]["extra_body"]["thinking"]["type"] == "enabled"

    def test_other_gateway_declined_thinking_marks_unsupported(self, monkeypatch):
        provider = LLMProvider(
            name="other",
            display_name="Other OpenAI-compatible",
            description="Custom gateway",
            use="langchain_openai:ChatOpenAI",
            models=["gpt-4o"],
            default_model="gpt-4o",
            env_var="OPENAI_API_KEY",
            package="langchain-openai",
            base_url_prompt="Base URL",
            model_prompt="Model name",
            ask_thinking_support=True,
        )

        monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(llm_step, "ask_text", lambda *_args, **_kwargs: "plain-model")
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "key")
        monkeypatch.setattr(llm_step, "ask_yes_no", lambda *_args, **_kwargs: False)
        monkeypatch.setattr(llm_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_success", lambda *_args, **_kwargs: None)

        result = llm_step.run_llm_step()

        assert result.provider.extra_config["supports_thinking"] is False
        assert "when_thinking_enabled" not in result.provider.extra_config

    def test_byteplus_agentplan_sandbox_sharing_is_opt_in(self, monkeypatch):
        provider = next(p for p in LLM_PROVIDERS if p.name == "byteplus_agentplan")
        asked: list[tuple[str, bool]] = []

        monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
        monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
        monkeypatch.setattr(llm_step, "ask_secret", lambda _prompt: "bp-secret")
        monkeypatch.setattr(llm_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(llm_step, "print_success", lambda *_args, **_kwargs: None)

        def decline(prompt, default=True):
            asked.append((prompt, default))
            return False

        monkeypatch.setattr(llm_step, "ask_yes_no", decline)
        declined = llm_step.run_llm_step()

        assert asked == [("Share BYTEPLUS_AGENTPLAN_API_KEY with sandboxes?", False)]
        assert declined.sandbox_env_vars == ()
        declined_cfg = yaml.safe_load(
            build_minimal_config(
                provider_use=declined.provider.use,
                model_name=declined.model_name,
                display_name=declined.provider.display_name,
                api_key_field=declined.provider.api_key_field,
                env_var=declined.provider.env_var,
                extra_model_config=declined.provider.extra_config_for(declined.model_name),
                sandbox_env_vars=declined.sandbox_env_vars or None,
            )
        )
        assert "environment" not in declined_cfg["sandbox"]

        monkeypatch.setattr(llm_step, "ask_yes_no", lambda *_args, **_kwargs: True)
        accepted = llm_step.run_llm_step()
        assert accepted.sandbox_env_vars == ("BYTEPLUS_AGENTPLAN_API_KEY",)
        accepted_cfg = yaml.safe_load(
            build_minimal_config(
                provider_use=accepted.provider.use,
                model_name=accepted.model_name,
                display_name=accepted.provider.display_name,
                api_key_field=accepted.provider.api_key_field,
                env_var=accepted.provider.env_var,
                extra_model_config=accepted.provider.extra_config_for(accepted.model_name),
                sandbox_env_vars=accepted.sandbox_env_vars or None,
            )
        )
        assert accepted_cfg["sandbox"]["environment"]["BYTEPLUS_AGENTPLAN_API_KEY"] == "$BYTEPLUS_AGENTPLAN_API_KEY"


class TestChannelsStep:
    def test_returns_selected_channel_keys(self, monkeypatch):
        monkeypatch.setattr(channels_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "print_success", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "ask_multi_choice", lambda *_args, **_kwargs: [0, 3, 6])

        result = channels_step.run_channels_step()

        assert result.enabled_providers == ["telegram", "feishu", "wecom"]

    def test_empty_selection_disables_channel_connections(self, monkeypatch):
        monkeypatch.setattr(channels_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "print_info", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "print_success", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(channels_step, "ask_multi_choice", lambda *_args, **_kwargs: [])

        result = channels_step.run_channels_step()

        assert result.enabled_providers == []


class TestWizardUi:
    def test_multi_choice_blank_requires_input_without_default(self, monkeypatch):
        answers = iter(["", "2"])
        monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

        assert wizard_ui.ask_multi_choice("Pick", ["First", "Second"], default=None) == [1]

    def test_multi_choice_blank_accepts_empty_default(self, monkeypatch):
        monkeypatch.setattr("builtins.input", lambda _prompt: "")

        assert wizard_ui.ask_multi_choice("Pick", ["First", "Second"], default=[]) == []


# ---------------------------------------------------------------------------
# writer.py — env file helpers
# ---------------------------------------------------------------------------


class TestEnvFileHelpers:
    def test_write_and_read_new_file(self, tmp_path):
        env_file = tmp_path / ".env"
        write_env_file(env_file, {"OPENAI_API_KEY": "sk-test123"})
        pairs = read_env_file(env_file)
        assert pairs["OPENAI_API_KEY"] == "sk-test123"

    def test_update_existing_key(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("OPENAI_API_KEY=old-key\n")
        write_env_file(env_file, {"OPENAI_API_KEY": "new-key"})
        pairs = read_env_file(env_file)
        assert pairs["OPENAI_API_KEY"] == "new-key"
        # Should not duplicate
        content = env_file.read_text()
        assert content.count("OPENAI_API_KEY") == 1

    def test_preserve_existing_keys(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("TAVILY_API_KEY=tavily-val\n")
        write_env_file(env_file, {"OPENAI_API_KEY": "sk-new"})
        pairs = read_env_file(env_file)
        assert pairs["TAVILY_API_KEY"] == "tavily-val"
        assert pairs["OPENAI_API_KEY"] == "sk-new"

    def test_preserve_comments(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("# My .env file\nOPENAI_API_KEY=old\n")
        write_env_file(env_file, {"OPENAI_API_KEY": "new"})
        content = env_file.read_text()
        assert "# My .env file" in content

    def test_read_ignores_comments(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("# comment\nKEY=value\n")
        pairs = read_env_file(env_file)
        assert "# comment" not in pairs
        assert pairs["KEY"] == "value"


# ---------------------------------------------------------------------------
# writer.py — write_config_yaml
# ---------------------------------------------------------------------------


class TestWriteConfigYaml:
    def test_generated_config_loadable_by_appconfig(self, tmp_path):
        """The generated config.yaml must be parseable (basic YAML validity)."""

        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI / gpt-4o",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        assert config_path.exists()
        with open(config_path) as f:
            data = yaml.safe_load(f)
        assert isinstance(data, dict)
        assert "models" in data

    def test_copies_example_defaults_for_unconfigured_sections(self, tmp_path):
        example_path = tmp_path / "config.example.yaml"
        example_path.write_text(
            yaml.safe_dump(
                {
                    "config_version": 5,
                    "log_level": "info",
                    "token_usage": {"enabled": True},
                    "tool_groups": [{"name": "web"}, {"name": "file:read"}, {"name": "file:write"}, {"name": "bash"}],
                    "tools": [
                        {
                            "name": "web_search",
                            "group": "web",
                            "use": "deerflow.community.ddg_search.tools:web_search_tool",
                            "max_results": 5,
                        },
                        {
                            "name": "web_fetch",
                            "group": "web",
                            "use": "deerflow.community.jina_ai.tools:web_fetch_tool",
                            "timeout": 10,
                        },
                        {
                            "name": "image_search",
                            "group": "web",
                            "use": "deerflow.community.image_search.tools:image_search_tool",
                            "max_results": 5,
                        },
                        {"name": "ls", "group": "file:read", "use": "deerflow.sandbox.tools:ls_tool"},
                        {"name": "write_file", "group": "file:write", "use": "deerflow.sandbox.tools:write_file_tool"},
                        {"name": "bash", "group": "bash", "use": "deerflow.sandbox.tools:bash_tool"},
                    ],
                    "sandbox": {
                        "use": "deerflow.sandbox.local:LocalSandboxProvider",
                        "allow_host_bash": False,
                    },
                    "summarization": {"max_tokens": 2048},
                },
                sort_keys=False,
            )
        )

        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI / gpt-4o",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        with open(config_path) as f:
            data = yaml.safe_load(f)

        assert data["log_level"] == "info"
        assert data["token_usage"]["enabled"] is True
        assert data["tool_groups"][0]["name"] == "web"
        assert data["summarization"]["max_tokens"] == 2048
        assert any(tool["name"] == "image_search" and tool["max_results"] == 5 for tool in data["tools"])

    def test_config_version_read_from_example(self, tmp_path):
        """write_config_yaml should read config_version from config.example.yaml if present."""

        example_path = tmp_path / "config.example.yaml"
        example_path.write_text("config_version: 99\n")

        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use="langchain_openai:ChatOpenAI",
            model_name="gpt-4o",
            display_name="OpenAI",
            api_key_field="api_key",
            env_var="OPENAI_API_KEY",
        )
        with open(config_path) as f:
            data = yaml.safe_load(f)
        assert data["config_version"] == 99

    def test_model_base_url_from_extra_config(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        write_config_yaml(
            config_path,
            provider_use="langchain_openai:ChatOpenAI",
            model_name="google/gemini-2.5-flash-preview",
            display_name="OpenRouter",
            api_key_field="api_key",
            env_var="OPENROUTER_API_KEY",
            extra_model_config={"base_url": "https://openrouter.ai/api/v1"},
        )
        with open(config_path) as f:
            data = yaml.safe_load(f)
        assert data["models"][0]["base_url"] == "https://openrouter.ai/api/v1"


class TestSearchStep:
    @pytest.mark.parametrize("fetch_name", ["jina_ai", None])
    def test_anysearch_advanced_tools_do_not_require_anysearch_fetch(self, monkeypatch, fetch_name):
        search_index = next(i for i, provider in enumerate(SEARCH_PROVIDERS) if provider.name == "anysearch")
        fetch_index = len(WEB_FETCH_PROVIDERS) if fetch_name is None else next(i for i, provider in enumerate(WEB_FETCH_PROVIDERS) if provider.name == fetch_name)
        choices = iter([search_index, fetch_index])
        prompts = []
        monkeypatch.setattr(search_step, "ask_choice", lambda *_args, **_kwargs: next(choices))

        def enable_advanced(prompt, *, default):
            prompts.append(default)
            return True

        monkeypatch.setattr(search_step, "ask_yes_no", enable_advanced)
        result = search_step.run_search_step()

        assert result.include_anysearch_advanced is True
        assert prompts == [False]
        assert result.search_provider.name == "anysearch"
        assert (result.fetch_provider.name if result.fetch_provider else None) == fetch_name

    def test_reuses_api_key_for_same_provider(self, monkeypatch):
        monkeypatch.setattr(search_step, "print_header", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(search_step, "print_success", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(search_step, "print_info", lambda *_args, **_kwargs: None)

        choices = iter([3, 1])
        prompts: list[str] = []

        def fake_choice(_prompt, _options, default=0):
            return next(choices)

        def fake_secret(prompt):
            prompts.append(prompt)
            return "shared-api-key"

        monkeypatch.setattr(search_step, "ask_choice", fake_choice)
        monkeypatch.setattr(search_step, "ask_secret", fake_secret)

        result = search_step.run_search_step()

        assert result.search_provider is not None
        assert result.fetch_provider is not None
        assert result.search_provider.name == "exa"
        assert result.fetch_provider.name == "exa"
        assert result.search_api_key == "shared-api-key"
        assert result.fetch_api_key == "shared-api-key"
        assert prompts == ["EXA_API_KEY"]

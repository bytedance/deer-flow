"""WorldRouter setup uses the existing OpenAI-compatible wizard path."""

import yaml
from wizard.providers import LLM_PROVIDERS
from wizard.steps import llm as llm_step
from wizard.writer import build_minimal_config


def worldrouter_provider():
    provider = next((p for p in LLM_PROVIDERS if p.name == "worldrouter"), None)
    assert provider is not None
    return provider


def test_worldrouter_uses_versioned_chat_endpoint_and_bare_model_id():
    provider = worldrouter_provider()
    assert provider.use == "langchain_openai:ChatOpenAI"
    assert provider.package == "langchain-openai"
    assert provider.env_var == "WORLDROUTER_API_KEY"
    assert provider.models == ["claude-opus-5-5:value-lite", "claude-sonnet-4-6:value-lite", "deepseek-v4-pro", "deepseek-v4-flash"]
    assert provider.default_model == "claude-opus-5-5:value-lite"
    assert provider.extra_config["base_url"] == "https://inference-api.worldrouter.ai/v1"


def test_worldrouter_generated_config_preserves_key_reference_and_model():
    provider = worldrouter_provider()
    config = yaml.safe_load(
        build_minimal_config(
            provider_use=provider.use,
            model_name=provider.default_model,
            display_name=provider.display_name,
            api_key_field=provider.api_key_field,
            env_var=provider.env_var,
            extra_model_config=provider.extra_config_for(provider.default_model),
        )
    )
    model = config["models"][0]
    assert model["model"] == "claude-opus-5-5:value-lite"
    assert model["api_key"] == "$WORLDROUTER_API_KEY"
    assert model["base_url"] == "https://inference-api.worldrouter.ai/v1"
    assert model["use"] == "langchain_openai:ChatOpenAI"
    assert model["temperature"] == 0.7
    assert "use_responses_api" not in model
    assert not model.get("supports_vision", False)
    assert not model.get("supports_thinking", False)


def test_worldrouter_wizard_selects_preset_and_collects_key(monkeypatch):
    provider = worldrouter_provider()
    monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
    monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(llm_step, "ask_secret", lambda prompt: "test-worldrouter-key" if prompt == "WORLDROUTER_API_KEY" else None)
    result = llm_step.run_llm_step()
    assert result.model_name == "claude-opus-5-5:value-lite"
    assert result.provider.extra_config["base_url"] == "https://inference-api.worldrouter.ai/v1"
    assert result.provider.env_var == "WORLDROUTER_API_KEY"
    assert result.api_key == "test-worldrouter-key"

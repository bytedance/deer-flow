"""Nodecode setup uses the existing OpenAI-compatible wizard path."""

import yaml
from wizard.providers import LLM_PROVIDERS
from wizard.steps import llm as llm_step
from wizard.writer import build_minimal_config


def nodecode_provider():
    provider = next((p for p in LLM_PROVIDERS if p.name == "nodecode"), None)
    assert provider is not None
    return provider


def test_nodecode_uses_versioned_chat_endpoint_and_bare_model_id():
    provider = nodecode_provider()
    assert provider.use == "langchain_openai:ChatOpenAI"
    assert provider.package == "langchain-openai"
    assert provider.env_var == "NODECODE_API_KEY"
    assert provider.models == ["nodecode-cyber-v1"]
    assert provider.default_model == "nodecode-cyber-v1"
    assert provider.extra_config["base_url"] == "https://api.nodecode.ai/v1"


def test_nodecode_generated_config_preserves_key_reference_and_model():
    provider = nodecode_provider()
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
    assert model["model"] == "nodecode-cyber-v1"
    assert model["api_key"] == "$NODECODE_API_KEY"
    assert model["base_url"] == "https://api.nodecode.ai/v1"
    assert model["use"] == "langchain_openai:ChatOpenAI"
    assert model["temperature"] == 0.7
    assert "use_responses_api" not in model
    assert model.get("supports_vision") is True
    assert not model.get("supports_thinking", False)


def test_nodecode_wizard_selects_preset_and_collects_key(monkeypatch):
    provider = nodecode_provider()
    monkeypatch.setattr(llm_step, "LLM_PROVIDERS", [provider])
    monkeypatch.setattr(llm_step, "ask_choice", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(llm_step, "ask_secret", lambda prompt: "test-nodecode-key" if prompt == "NODECODE_API_KEY" else None)
    result = llm_step.run_llm_step()
    assert result.model_name == "nodecode-cyber-v1"
    assert result.provider.extra_config["base_url"] == "https://api.nodecode.ai/v1"
    assert result.provider.env_var == "NODECODE_API_KEY"
    assert result.api_key == "test-nodecode-key"

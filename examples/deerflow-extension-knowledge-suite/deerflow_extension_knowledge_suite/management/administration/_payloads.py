"""Validate action-specific request DTOs, including approved model origins."""

import json
import math
import os
import re
from copy import deepcopy
from urllib.parse import urlsplit

from ._routes import _MODELS, checked_id, exact_object, id_list, integer, plain_text

MAX_BODY = 4 * 1024 * 1024
MANUAL_TEXT = 256 * 1024
CHUNK = """chunk_size chunk_overlap separators enable_parent_child parent_chunk_size child_chunk_size
    strategy token_limit languages table_metadata_instructions parser_engine_rules"""
SPLITTING = """chunkSize chunkOverlap separators enableParentChild parentChunkSize childChunkSize
    strategy tokenLimit languages tableMetadataInstructions parserEngineRules"""
INDEX = "vector_enabled keyword_enabled wiki_enabled graph_enabled"
LIBRARY_CONFIG = {
    "chunking_config": CHUNK,
    "indexing_strategy": INDEX,
    "wiki_config": "synthesis_model_id max_pages_per_ingest extraction_granularity content_instructions extraction_instructions",
    "image_processing_config": "model_id image_attrs_enabled image_actions image_vector_enabled",
    "extract_config": "enabled text tags nodes relations custom_instructions",
    "question_generation_config": "enabled question_count custom_instructions",
    "storage_provider_config": "provider",
    "auto_tag_config": "enabled model_id max_tags skip_if_tagged",
    "profile_config": "enabled model_id custom_instructions",
    "faq_config": "index_mode question_index_mode",
    "vlm_config": "enabled model_id description_language custom_instructions",
    "asr_config": "enabled model_id language",
}
MODEL_PARAMS = """base_url provider embedding_parameters interface_type parameter_size supports_vision context_window
    max_output_tokens max_concurrency app_id spec"""
MODEL_KEYS = "name display_name description source type parameters"
MODEL_SPEC = "api reasoning input context_window max_output_tokens thinking_levels"
# v0.8.3 scalar protocol settings only. Never expose dynamic URLs, headers,
# credentials, arbitrary request fields, or dimension-routing fields here.
_MODEL_COMPAT = {
    "KnowledgeQA": {"max_tokens_field", "supports_temperature", "supports_reasoning_effort"},
    "Embedding": {"send_encoding_format", "accepts_truncate_prompt_tokens"},
    "Rerank": {"send_top_n", "accepts_truncate_prompt_tokens"},
}
_ALL_COMPAT = set().union(*_MODEL_COMPAT.values())
_PROBE_MODEL_TYPE = {
    "model_test_text": "KnowledgeQA",
    "model_test_embedding": "Embedding",
    "model_test_rerank": "Rerank",
}
MODEL_EMBEDDING = "dimension truncate_prompt_tokens supports_dimension_override"
_MANUAL = "title content status"
_ACTION_BODY = {
    "library_create": "name description type summary_model_id embedding_model_id chunking_config indexing_strategy storage_backend_id",
    "library_update": "name description config",
    "settings_update": "llmModelId embeddingModelId vlm_config asr_config documentSplitting multimodal storageProvider storageBackendId nodeExtract questionGeneration",
    "document_update": "title description custom_metadata",
    "document_update_manual": _MANUAL,
    "tag_create": "name color sort_order",
    "tag_update": "name color sort_order",
    "document_tags_update": "kb_id updates",
    "model_create": MODEL_KEYS,
    "model_update": MODEL_KEYS,
    "model_catalog_resolve": "provider model model_name base_url model_type spec",
    "model_test_text": "modelName baseUrl apiKey provider appSecret interfaceType spec",
    "model_test_embedding": "source modelName baseUrl apiKey provider appSecret interfaceType spec dimension supportsDimensionOverride",
    "model_test_rerank": "modelName baseUrl apiKey provider appSecret interfaceType spec",
    "model_credentials_set": "api_key app_secret",
}


def _bound_json(value, depth=0):
    if depth > 10:
        raise ValueError("Invalid operation structure")
    if value is None or type(value) in (bool, int):
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, str):
        plain_text(value, MANUAL_TEXT)
        return
    if isinstance(value, list) and len(value) <= 200:
        for child in value:
            _bound_json(child, depth + 1)
        return
    if isinstance(value, dict) and len(value) <= 100:
        for key, child in value.items():
            plain_text(key, 128, required=True)
            _bound_json(child, depth + 1)
        return
    raise ValueError("Invalid operation structure")


def origin(value, *, bare=False):
    if not isinstance(value, str) or not value or len(value) > 2048 or not value.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("Invalid provider endpoint")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("Invalid provider endpoint") from None
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or "%" in (parts.netloc or "")
        or parts.username is not None
        or parts.password is not None
        or "?" in value
        or "#" in value
        or not re.fullmatch(r"[a-z0-9.:-]+", host)
        or port == 0
        or (bare and parts.path not in {"", "/"})
    ):
        raise ValueError("Invalid provider endpoint")
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80)


def reject_managed_provider(provider):
    if isinstance(provider, str) and provider.strip().casefold() == "weknoracloud":
        raise ValueError("The WeKnora-managed provider is outside this integration")


def model_endpoint_origin(value):
    selected = origin(value)
    # The upstream resolver can infer this vendor from the URL and its native
    # test routes may resolve workspace cloud signing credentials internally.
    if "weknora.weixin.qq.com" in value.casefold():
        raise ValueError("The WeKnora-managed provider is outside this integration")
    return selected


def approved_model_origin(value):
    selected = model_endpoint_origin(value)
    configured = os.getenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "").split(",")
    allowed = {origin(entry.strip(), bare=True) for entry in configured if entry.strip()}
    if selected not in allowed:
        raise ValueError("Model endpoint origin is not approved")
    return selected


def validate_model_spec(spec, model_type=None):
    exact_object(spec, MODEL_SPEC + " compat")
    if "compat" not in spec:
        return
    # A partial edit can omit the type; the adapter checks the real model
    # type on readback, before sending the native PUT.
    if model_type is not None and not isinstance(model_type, str):
        raise ValueError("Invalid model type")
    allowed = _ALL_COMPAT if model_type is None else _MODEL_COMPAT.get(model_type, set())
    compat = exact_object(spec["compat"], " ".join(allowed))
    for key, value in compat.items():
        if key == "max_tokens_field":
            if value not in ("max_tokens", "max_completion_tokens"):
                raise ValueError("Unsupported token-limit parameter")
        elif type(value) is not bool:
            raise ValueError("Compatibility flags must be booleans")


def _model_body(action, data, *, registered_endpoint=None):
    for key, choices in {"source": {"remote", "local"}, "type": _MODELS}.items():
        if key in data and (not isinstance(data[key], str) or data[key] not in choices):
            raise ValueError("Invalid model configuration")
    if "name" in data:
        plain_text(data["name"], 256, required=True)
    if "parameters" in data:
        fields = MODEL_PARAMS + (" api_key app_secret" if action == "model_create" else "")
        parameters = exact_object(data["parameters"], fields)
        reject_managed_provider(parameters.get("provider"))
        if registered_endpoint is not None:
            if action != "model_create" or parameters.get("base_url") != registered_endpoint:
                raise ValueError("Model endpoint does not match the saved connection")
            model_endpoint_origin(registered_endpoint)
        elif "base_url" in parameters and parameters["base_url"]:
            approved_model_origin(parameters["base_url"])
        if "spec" in parameters:
            validate_model_spec(parameters["spec"], data.get("type"))
        if "embedding_parameters" in parameters:
            exact_object(parameters["embedding_parameters"], MODEL_EMBEDDING)
        for secret in ("api_key", "app_secret"):
            if secret in parameters:
                plain_text(parameters[secret], 4096, required=True)
    if action == "model_create" and (data.get("source") != "remote" or not data.get("name") or not data.get("type") or not data.get("parameters", {}).get("base_url")):
        # Upstream local model creation downloads an Ollama model. That is
        # deliberately outside the model management contract, including when a model already exists.
        raise ValueError("Only an approved remote model endpoint can be created")


def _library_body(action, data):
    plain_text(data.get("name"), 256, required=True)
    if "description" in data:
        plain_text(data["description"], 8192)
    if action == "library_create":
        if data.get("type", "document") != "document":
            raise ValueError("Only document libraries can be created")
        data["type"] = "document"
        for key in ("summary_model_id", "embedding_model_id", "storage_backend_id"):
            if data.get(key):
                checked_id("model", data[key])
        exact_object(data.get("chunking_config", {}), CHUNK)
        exact_object(data.get("indexing_strategy", {}), INDEX)
    else:
        if "description" not in data:
            raise ValueError("Preserve the current library description")
        if "config" in data:
            config = exact_object(data["config"], "chunking_config indexing_strategy wiki_config image_processing_config auto_tag_config profile_config faq_config")
            if not isinstance(config.get("chunking_config"), dict) or not config["chunking_config"]:
                raise ValueError("Preserve the current chunking configuration")
            for key, value in config.items():
                exact_object(value, LIBRARY_CONFIG[key])


def _settings_body(data):
    checked_id("model", data.get("llmModelId"))
    if data.get("embeddingModelId"):
        checked_id("model", data["embeddingModelId"])
    for key, allowed in {
        "documentSplitting": SPLITTING,
        "vlm_config": LIBRARY_CONFIG["vlm_config"],
        "asr_config": LIBRARY_CONFIG["asr_config"],
        "multimodal": "enabled",
        "nodeExtract": "enabled text tags nodes relations customInstructions",
        "questionGeneration": "enabled questionCount customInstructions",
    }.items():
        if key in data:
            exact_object(data[key], allowed)


def _document_body(action, data, ids):
    if action == "document_tags_update":
        if data.get("kb_id", ids["kb"]) != ids["kb"] or not isinstance(data.get("updates"), dict) or set(data["updates"]) != {ids["doc"]}:
            raise ValueError("Tag updates require exactly the selected document and library")
        return {"kb_id": ids["kb"], "updates": {ids["doc"]: id_list(data["updates"][ids["doc"]])}}
    if "title" in data:
        plain_text(data["title"], 512, required=True)
    if action == "document_update":
        if "description" in data:
            plain_text(data["description"], 8192)
        if "custom_metadata" in data:
            values = data["custom_metadata"]
            if not isinstance(values, dict) or len(values) > 20:
                raise ValueError("Invalid document metadata")
            for key, value in values.items():
                plain_text(key, 64, required=True)
                if isinstance(value, str):
                    plain_text(value, 1000)
                elif value is not None and type(value) not in (bool, int, float):
                    raise ValueError("Invalid document metadata")
    else:
        if "content" in data:
            plain_text(data["content"], MANUAL_TEXT)
        if "status" in data and data["status"] not in ("draft", "publish"):
            raise ValueError("Invalid manual document status")
    return data


def _provider_body(action, data, *, registered_endpoint=None):
    reject_managed_provider(data.get("provider"))
    if action.startswith("model_test_"):
        plain_text(data.get("modelName"), 256, required=True)
        if data.get("source", "remote") != "remote":
            raise ValueError("Only an approved remote model endpoint can be tested")
        if registered_endpoint is None:
            approved_model_origin(data.get("baseUrl"))
        else:
            # Only the internal WeKnora catalog lookup can provide this binding.
            if data.get("baseUrl") != registered_endpoint:
                raise ValueError("Model test endpoint does not match the saved connection")
            model_endpoint_origin(registered_endpoint)
        if "dimension" in data:
            integer(data["dimension"], 1, 100000)
        for field in ("apiKey", "appSecret"):
            if field in data:
                plain_text(data[field], 4096, required=True)
    else:
        plain_text(data.get("provider"), 100, required=True)
        if "model_name" in data:
            if "model" in data:
                raise ValueError("Specify the model once")
            data["model"] = data.pop("model_name")
        if "model" in data:
            plain_text(data["model"], 256, required=True)
        if data.get("base_url"):
            approved_model_origin(data["base_url"])
    if "spec" in data:
        model_type = _PROBE_MODEL_TYPE.get(action) if action.startswith("model_test_") else data.get("model_type")
        if action == "model_catalog_resolve" and isinstance(data["spec"], dict) and "compat" in data["spec"]:
            if not isinstance(model_type, str) or model_type not in _MODEL_COMPAT:
                raise ValueError("Compatibility resolution requires a model type")
        validate_model_spec(data["spec"], model_type)


def build_body(action, data, ids, *, registered_endpoint=None):
    if action not in _ACTION_BODY:
        if data is not None:
            raise ValueError("Operation does not accept a body")
        return None
    exact_object(data, _ACTION_BODY[action])
    if not data:
        raise ValueError("Operation body is required")
    _bound_json(data)
    data = deepcopy(data)
    if action in {"library_update", "library_create"}:
        _library_body(action, data)
    elif action == "settings_update":
        _settings_body(data)
    elif action in {"tag_create", "tag_update"}:
        if action == "tag_create" or "name" in data:
            plain_text(data.get("name"), 100, required=True)
        if "color" in data:
            plain_text(data["color"], 32)
        if "sort_order" in data:
            integer(data["sort_order"], 0, 1000000)
    elif action.startswith("document_"):
        data = _document_body(action, data, ids)
    elif action in {"model_create", "model_update"}:
        _model_body(action, data, registered_endpoint=registered_endpoint)
    elif action.startswith("model_test_") or action == "model_catalog_resolve":
        _provider_body(action, data, registered_endpoint=registered_endpoint)
    elif action == "model_credentials_set":
        for value in data.values():
            plain_text(value, 4096, required=True)
    if len(json.dumps(data, ensure_ascii=False).encode()) > MAX_BODY // 2:
        raise ValueError("Operation body exceeds limit")
    return data

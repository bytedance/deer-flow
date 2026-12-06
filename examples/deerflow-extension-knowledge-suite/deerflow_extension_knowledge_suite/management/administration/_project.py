"""Return the minimum provider DTOs; raw traces, credentials and errors stay internal."""

from .._document_tags import project_document_tags
from ..weknora import resource_id
from ._payloads import LIBRARY_CONFIG, MANUAL_TEXT, MODEL_EMBEDDING, MODEL_KEYS, MODEL_PARAMS, MODEL_SPEC, SPLITTING, origin, validate_model_spec
from ._routes import _CREDENTIALS, _MODELS, ROUTES, select

_LIBRARY_FIELDS = """id tenant_id name description type is_temporary document_count updated_at created_at
    summary_model_id embedding_model_id storage_backend_id vector_store_id vector_store_name"""
_DOC_FIELDS = """id tenant_id knowledge_base_id title file_name file_type file_size type source description
    parse_status summary_status enable_status created_at updated_at last_activity_at custom_metadata"""
_TAG_FIELDS = "id seq_id tenant_id knowledge_base_id name color sort_order document_count knowledge_count chunk_count created_at updated_at"
_MODEL_FIELDS = "id tenant_id status is_default is_builtin created_at updated_at"
_CATALOG_FIELDS = """api vendor provider remote_model cataloged matched model_match source matched_by spec capabilities
    reasoning thinking_levels context_window max_output_tokens input supports_vision max_tokens_field is_embedding
    supports_custom_url protocol effective_api"""
_CREDENTIAL_KEYS = _CREDENTIALS | {"apiKey", "appSecret", "secret_key", "secret_id", "secretKey", "secretId", "authorization"}
_DROP_KEYS = _CREDENTIAL_KEYS | {"custom_headers", "customHeaders", "headers", "raw_response", "token", "password", "langfuse_trace_id"}


def _dict(value):
    if not isinstance(value, dict):
        raise RuntimeError("Invalid WeKnora response")
    return value


def _list(value):
    if not isinstance(value, list) or len(value) > 1000:
        raise RuntimeError("Invalid WeKnora response")
    return value


def _scope(data, ids, tenant, *, primary=None, require_parent=False):
    if "tenant_id" in data and str(data["tenant_id"]) != tenant:
        raise PermissionError("WeKnora response is outside the requested workspace")
    if primary and primary in ids and data.get("id") != ids[primary]:
        raise PermissionError("WeKnora response is outside the requested resource")
    if "kb" in ids and (require_parent or "knowledge_base_id" in data) and data.get("knowledge_base_id") != ids["kb"]:
        raise PermissionError("WeKnora response is outside the requested library")


def _project_config(target, data, specs):
    for key, fields in specs.items():
        if isinstance(data.get(key), dict):
            target[key] = select(data[key], fields)
    return target


def _credentials(data):
    return {key: {"configured": row["configured"]} for key, row in data.items() if key in _CREDENTIALS and isinstance(row, dict) and type(row.get("configured")) is bool}


def _model(data, ids, tenant):
    data = _dict(data)
    # Built-ins are catalog rows not owned by an individual workspace; they
    # can be displayed, but the caller must not use this to grant mutations.
    if data.get("is_builtin") is True and data.get("tenant_id") in (None, 0, "0"):
        _scope({k: v for k, v in data.items() if k != "tenant_id"}, ids, tenant, primary="model")
    else:
        _scope(data, ids, tenant, primary="model")
    result = select(data, _MODEL_FIELDS + " " + MODEL_KEYS)
    if "parameters" in result:
        params = select(_dict(result["parameters"]), MODEL_PARAMS)
        source_parameters = result["parameters"]
        original_spec = source_parameters.get("spec")
        # Never PUT a lossy replacement for upstream-only headers, vendor
        # extras or specs we cannot round-trip, and never expose those values.
        if source_parameters.get("custom_headers") or source_parameters.get("extra_config"):
            result["configuration_editable"] = False
        if original_spec is not None:
            try:
                validate_model_spec(original_spec, data.get("type"))
            except ValueError:
                result["configuration_editable"] = False
                if isinstance(original_spec, dict):
                    params["spec"] = select(original_spec, MODEL_SPEC)
                else:
                    params.pop("spec", None)
            else:
                params["spec"] = dict(original_spec)
        if isinstance(params.get("embedding_parameters"), dict):
            params["embedding_parameters"] = select(params["embedding_parameters"], MODEL_EMBEDDING)
        if params.get("base_url"):
            try:
                origin(params["base_url"])
            except ValueError:
                params.pop("base_url")
        result["parameters"] = params
    if isinstance(data.get("capabilities"), dict):
        result["capabilities"] = select(data["capabilities"], _CATALOG_FIELDS)
    if isinstance(data.get("credentials"), dict):
        result["credentials"] = _credentials(data["credentials"])
    return result


def _document(data, ids, tenant, *, editing=True):
    data = _dict(data)
    _scope(data, ids, tenant, primary="doc", require_parent=True)
    result = select(data, _DOC_FIELDS)
    result.update(project_document_tags(data, tenant_id=tenant, knowledge_base_id=ids["kb"]))
    if not editing:
        if str(data.get("tenant_id")) != tenant:
            raise PermissionError("WeKnora response is outside the requested workspace")
        result.pop("custom_metadata", None)
        result["title"] = data.get("title") or data.get("file_name") or ""
    elif data.get("type") == "manual" and isinstance(data.get("metadata"), dict):
        content = data["metadata"].get("content")
        if isinstance(content, str):
            if len(content) <= MANUAL_TEXT:
                result["metadata"] = {"content": content}
            else:
                result["metadata"] = {"content_editable": False, "content_preview": content[:32_000]}
        status = data["metadata"].get("status")
        if status in ("draft", "publish"):
            result.setdefault("metadata", {})["status"] = status
    return result


def _stage(data, depth=0):
    if depth > 4 or not isinstance(data, dict):
        return {}
    safe = select(data, "name stage status duration_ms started_at completed_at error_code")
    if isinstance(data.get("children"), list):
        safe["children"] = [_stage(row, depth + 1) for row in data["children"][:50]]
    return safe


def _provider(row):
    row = _dict(row)
    output = select(row, "value label labels description descriptions api auth requiresAuth modelTypes credentialLabels thinking order")
    if isinstance(row.get("extraFields"), list):
        output["extraFields"] = [select(field, "key label labels type required secret description descriptions options") for field in row["extraFields"][:50] if isinstance(field, dict)]
    if isinstance(row.get("models"), list):
        output["models"] = [select(model, "id name type api reasoning input context_window max_output_tokens dimension thinking_levels") for model in row["models"][:1000] if isinstance(model, dict)]
    # Do not return arbitrary HTML/SVG, internal URLs, or third-party defaults;
    # only the admitted connections from the trusted model list can be reused.
    return output


def _tag(data, ids, tenant, *, require_parent=False):
    data = _dict(data)
    _scope(data, ids, tenant, require_parent=require_parent)
    return select(data, _TAG_FIELDS)


def project(action, data, ids, tenant, params, envelope):
    if action == "tag_list":
        page = _dict(data)
        rows = _list(page.get("data"))
        if type(page.get("total")) is not int or page["total"] != len(rows) or page.get("page") != 1 or page.get("page_size") != 1000:
            raise RuntimeError("Tag collection exceeds limit or is incomplete")
        return [_tag(row, ids, tenant, require_parent=True) for row in rows]
    if action == "models_list":
        return [_model(row, {}, tenant) for row in _list(data) if isinstance(row, dict) and isinstance(row.get("type"), str) and row["type"] in _MODELS]
    if action == "model_providers":
        return [_provider(row) for row in _list(data) if _dict(row).get("value") != "weknoracloud"]
    if action == "documents_list":
        rows = _list(data)
        page, size, total = envelope.get("page"), envelope.get("page_size"), envelope.get("total")
        if type(total) is not int or total < 0 or type(page) is not int or type(size) is not int or page != params["page"] or size != params["page_size"] or len(rows) > size:
            raise RuntimeError("Invalid WeKnora pagination")
        items = []
        for row in rows:
            doc = _document(row, ids, tenant, editing=False)
            try:
                resource_id(doc.get("id"))
            except ValueError:
                raise RuntimeError("Invalid WeKnora document identity") from None
            doc["status"] = doc.get("parse_status", "unknown")
            items.append(doc)
        return {"page": page, "page_size": size, "total": total, "items": items}
    if data is None and ROUTES[action].method != "GET":
        return {}
    data = _dict(data)
    if action in {"library_get", "library_create", "library_update"}:
        _scope(data, ids, tenant, primary="kb")
        return _project_config(select(data, _LIBRARY_FIELDS), data, {**LIBRARY_CONFIG, "storage_config": "provider"})
    if action == "settings_get":
        return _project_config(
            select(data, "hasFiles"),
            data,
            {"documentSplitting": SPLITTING, "nodeExtract": "enabled text tags nodes relations customInstructions", "questionGeneration": "enabled questionCount customInstructions"},
        )
    if action in {"document_get", "document_update", "document_update_manual"}:
        return _document(data, ids, tenant)
    if action == "document_stages":
        if data.get("knowledge_id") != ids["doc"]:
            raise PermissionError("WeKnora response is outside the requested document")
        result = select(data, "knowledge_id attempt latest_attempt parse_status current_attempt current_stage last_activity_at stall_state")
        if isinstance(data.get("trace"), dict):
            result["trace"] = _stage(data["trace"])
        if isinstance(data.get("last_error"), dict):
            result["last_error"] = select(data["last_error"], "code stage attempt observed_at")
        return result
    if action in {"tag_create", "tag_update"}:
        return _tag(data, ids, tenant)
    if action in {"model_get", "model_create", "model_update"}:
        return _model(data, ids, tenant)
    if action == "model_catalog_resolve":
        result = select(data, _CATALOG_FIELDS)
        if isinstance(data.get("model"), dict):
            result["model"] = select(data["model"], "id name type api reasoning input context_window max_output_tokens dimension thinking_levels")
        return result
    if action.startswith("model_test_"):
        result = {}
        if type(data.get("available")) is bool:
            result["available"] = data["available"]
            result["message"] = "Connection available" if result["available"] else "Connection failed"
        if type(data.get("dimension")) is int and 0 <= data["dimension"] <= 100_000:
            result["dimension"] = data["dimension"]
        return result
    if action == "model_credentials_set":
        return {"fields": _credentials(_dict(data.get("fields", {})))}
    if action == "document_delete":
        return select(data, "task_id")
    return {}


def secret_values(value):
    if not isinstance(value, dict):
        return set()
    found = set()
    for key, child in value.items():
        if key in _CREDENTIAL_KEYS and isinstance(child, str) and child:
            found.add(child)
        elif isinstance(child, dict):
            found.update(secret_values(child))
    return found


def clean_output(value, secrets, depth=0):
    if depth > 12:
        return None
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            if len(key) > 128 or any(secret in key for secret in secrets):
                continue
            if key in _DROP_KEYS and child not in (True, False, {"configured": True}, {"configured": False}):
                continue
            result[key] = clean_output(child, secrets, depth + 1)
        return result
    if isinstance(value, list):
        return [clean_output(item, secrets, depth + 1) for item in value[:1000]]
    if isinstance(value, str):
        if any(secret in value for secret in secrets):
            return ""
        return value[: MANUAL_TEXT if depth <= 3 else 8192]
    return value


def model_usage(envelope):
    """Extract only the typed model-usage conflict; never return raw details."""
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if not isinstance(error, dict) or error.get("code") != 2300:
        return None
    details = error.get("details")
    if not isinstance(details, dict):
        return {}
    result = {}
    for category in ("knowledge_bases", "agents"):
        rows = details.get(category)
        result[category] = (
            [
                {"id": row["id"], "name": row["name"][:256], "bindings": _model_bindings(row.get("bindings"))}
                for row in rows[:50]
                if isinstance(row, dict) and isinstance(row.get("id"), str) and len(row["id"]) <= 256 and isinstance(row.get("name"), str)
            ]
            if isinstance(rows, list)
            else []
        )
    memory = details.get("long_term_memory")
    result["long_term_memory"] = {"bindings": _model_bindings(memory.get("bindings")) if isinstance(memory, dict) else []}
    for total_key in ("knowledge_base_total", "agent_total"):
        count = details.get(total_key)
        if type(count) is int and 0 <= count <= 1000000:
            result[total_key] = count
    return result


def _model_bindings(values):
    allowed = {
        "embedding_model",
        "summary_model",
        "image_processing_model",
        "vlm_model",
        "asr_model",
        "wiki_synthesis_model",
        "auto_tag_model",
        "chat_model",
        "rerank_model",
        "query_understand_model",
        "follow_up_model",
        "extract_model",
    }
    return [item for item in values[:25] if isinstance(item, str) and item in allowed] if isinstance(values, list) else []

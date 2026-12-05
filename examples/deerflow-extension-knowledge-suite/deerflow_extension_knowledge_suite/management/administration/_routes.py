"""Fixed administration route and query allowlist for WeKnora v0.8.3."""

from dataclasses import dataclass

from ..weknora import resource_id

_MODELS = {"KnowledgeQA", "Embedding", "Rerank"}
_CREDENTIALS = {"api_key", "app_secret"}
_RESERVED = {
    "kb": {"copy"},
    "doc": {"batch", "batch-delete", "batch-reparse", "folder", "manual", "move", "search", "tags"},
    "model": {"catalog", "providers", "weknoracloud"},
}


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    ids: str = ""
    key: str = "read"


ROUTES = {
    "library_get": Route("GET", "/knowledge-bases/{kb}", "kb"),
    "library_create": Route("POST", "/knowledge-bases", key="write"),
    "library_update": Route("PUT", "/knowledge-bases/{kb}", "kb", "write"),
    "library_delete": Route("DELETE", "/knowledge-bases/{kb}", "kb", "write"),
    "settings_get": Route("GET", "/initialization/config/{kb}", "kb"),
    "settings_update": Route("PUT", "/initialization/config/{kb}", "kb", "write"),
    "documents_list": Route("GET", "/knowledge-bases/{kb}/knowledge", "kb"),
    "document_get": Route("GET", "/knowledge/{doc}", "kb doc"),
    "document_delete": Route("DELETE", "/knowledge/{doc}", "kb doc", "write"),
    "document_stages": Route("GET", "/knowledge/{doc}/stages", "kb doc"),
    "document_update": Route("PUT", "/knowledge/{doc}", "kb doc", "write"),
    "document_update_manual": Route("PUT", "/knowledge/manual/{doc}", "kb doc", "write"),
    "tag_list": Route("GET", "/knowledge-bases/{kb}/tags", "kb"),
    "tag_create": Route("POST", "/knowledge-bases/{kb}/tags", "kb", "write"),
    "tag_update": Route("PUT", "/knowledge-bases/{kb}/tags/{tag}", "kb tag", "write"),
    "tag_delete": Route("DELETE", "/knowledge-bases/{kb}/tags/{tag}", "kb tag", "write"),
    "document_tags_update": Route("PUT", "/knowledge/tags", "kb doc", "write"),
    "models_list": Route("GET", "/models", key="write"),
    "model_get": Route("GET", "/models/{model}", "model", "write"),
    "model_create": Route("POST", "/models", key="write"),
    "model_update": Route("PUT", "/models/{model}", "model", "write"),
    "model_delete": Route("DELETE", "/models/{model}", "model", "write"),
    "model_providers": Route("GET", "/models/providers", key="write"),
    "model_catalog_resolve": Route("POST", "/models/catalog/resolve", key="write"),
    "model_test_text": Route("POST", "/initialization/remote/check", key="write"),
    "model_test_embedding": Route("POST", "/initialization/embedding/test", key="write"),
    "model_test_rerank": Route("POST", "/initialization/rerank/check", key="write"),
    "model_credentials_set": Route("PUT", "/models/{model}/credentials", "model", "write"),
    "model_credentials_clear": Route("DELETE", "/models/{model}/credentials/{field}", "model field", "write"),
}


def select(data, names):
    return {key: data[key] for key in names.split() if key in data}


def exact_object(data, names):
    if not isinstance(data, dict) or not data.keys() <= set(names.split()):
        raise ValueError("Invalid operation fields")
    return data


def plain_text(value, maximum, *, required=False):
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()) or any(ord(c) < 32 and c not in "\t\r\n" for c in value):
        raise ValueError("Invalid operation text")
    return value


def checked_id(name, value):
    if name == "field":
        if not isinstance(value, str) or value not in _CREDENTIALS:
            raise ValueError("Invalid credential field")
        return value
    if name == "tag" and type(value) is int and value > 0:
        value = str(value)
    identity = resource_id(value)
    if identity.lower() in _RESERVED.get(name, ()):
        raise ValueError("Invalid resource ID")
    return identity


def integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("Invalid operation number")
    return value


def id_list(value, *, maximum=50):
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError("Invalid identity list")
    return list(dict.fromkeys(resource_id(entry) for entry in value))


def build_query(action, params):
    if action == "document_stages":
        validated = exact_object(params, "attempt")
        return {"attempt": integer(validated["attempt"], 1, 1000000)} if "attempt" in validated else {}
    if action == "tag_list":
        exact_object(params, "")
        return {"page": 1, "page_size": 1000}
    if action == "model_providers":
        validated = exact_object(params, "model_type")
        if "model_type" in validated:
            value = validated["model_type"]
            if not isinstance(value, str) or value not in (_MODELS | {"chat", "embedding", "rerank"}):
                raise ValueError("Invalid model type")
        return validated
    if action == "documents_list":
        values = exact_object(params, "page page_size keyword file_type parse_status source tag_ids sort_by sort_order")
        result = {"page": integer(values.get("page", 1), 1, 100000), "page_size": integer(values.get("page_size", 20), 1, 100)}
        for key, allowed in {
            "sort_by": {"updated_at", "created_at", "file_name"},
            "sort_order": {"asc", "desc"},
            "parse_status": {"pending", "unprocessed", "processing", "parsing", "finalizing", "completed", "failed", "cancelled", "draft", "deleting"},
        }.items():
            if key in values:
                if not isinstance(values[key], str) or values[key] not in allowed:
                    raise ValueError("Invalid document list filter")
                result[key] = values[key]
        for key in ("keyword", "source", "file_type"):
            if key in values:
                result[key] = plain_text(values[key], 250)
        if "tag_ids" in values:
            raw = values["tag_ids"]
            tags = id_list(raw.split(",") if isinstance(raw, str) else raw)
            if tags:
                result["tag_ids"] = ",".join(tags)
        return result
    return exact_object(params, "")

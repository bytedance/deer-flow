"""Project only validated labels and identities from a scoped knowledge row."""

from .weknora import resource_id

_MAX_DOCUMENT_TAGS = 200


def _tag_id(value):
    if type(value) is int and 0 < value <= 2**63 - 1:
        value = str(value)
    try:
        return resource_id(value)
    except ValueError:
        return None


def project_document_tags(document, *, tenant_id, knowledge_base_id, secret=None):
    """Native v0.8.3 joins tags on reads; never forward full tag records."""
    rows = document.get("tags")
    result = {}
    if rows is not None:
        if not isinstance(rows, list) or len(rows) > _MAX_DOCUMENT_TAGS:
            raise RuntimeError("Invalid WeKnora document tags")
        visible = {}
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("Invalid WeKnora document tag")
            if str(row.get("tenant_id")) != tenant_id or row.get("knowledge_base_id") != knowledge_base_id:
                raise PermissionError("WeKnora tag is outside the requested library")
            identity = _tag_id(row.get("id"))
            if identity is None or secret and secret in identity:
                raise RuntimeError("Invalid WeKnora tag identity")
            name = row.get("name")
            label = name[:128] if isinstance(name, str) and (not secret or secret not in name) else ""
            visible[identity] = {"id": identity, "name": label}
        result["tags"] = list(visible.values())
        result["tag_ids"] = list(visible)
        return result

    # Older responses may only have ID fields. They belong to the already
    # checked document, not to a separately admitted tag action.
    if str(document.get("tenant_id")) != tenant_id or document.get("knowledge_base_id") != knowledge_base_id:
        return result
    if (single := _tag_id(document.get("tag_id"))) is not None and (not secret or secret not in single):
        result["tag_id"] = single
    raw_ids = document.get("tag_ids")
    if isinstance(raw_ids, list) and len(raw_ids) <= _MAX_DOCUMENT_TAGS:
        validated = [_tag_id(value) for value in raw_ids]
        if all(value is not None and (not secret or secret not in value) for value in validated):
            result["tag_ids"] = list(dict.fromkeys(validated))
    return result

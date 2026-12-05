"""Validation and redaction shared by WeKnora management operations."""

import re

from ..weknora import resource_id

_RESOURCE_REFERENCE = re.compile(r"(?i)(?:resource|file|local|minio|cos|s3|oss)://[^\s)\]>\"']+")
_CHUNK_ACTIONS = {"by-id", "revisions", "questions"}


def _numeric(value, kind, low, high):
    # Comparisons reject NaN, infinity and enormous JSON numbers without
    # conversion; booleans intentionally do not count as CSS/JSON numbers.
    types = (int,) if kind is int else (int, float)
    return type(value) in types and low <= value <= high


def _identity(value):
    value = resource_id(value)
    if value.casefold() in _CHUNK_ACTIONS:
        raise ValueError("Invalid resource identifier")
    return value


def _display_text(value, secrets, limit):
    if not isinstance(value, str):
        return ""
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[redacted]")
    value = _RESOURCE_REFERENCE.sub("[resource]", value)
    return "".join(c for c in value if (ord(c) >= 32 and not 127 <= ord(c) <= 159) or c in "\r\n\t")[:limit]
